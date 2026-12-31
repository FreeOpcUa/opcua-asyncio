"""
Callback-driven PubSub Actions (OPC 10000-14, 7.2.5.6) over MQTT.
"""

from __future__ import annotations

import asyncio
import logging
import math
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from ..ua.uaerrors import UaError
from ..ua.uaprotocol_auto import (
    BrokerDataSetWriterTransportDataType,
    DataSetFieldContentMask,
    JsonDataSetMessageContentMask,
    PubSubConnectionDataType,
    WriterGroupDataType,
)
from .json_message import (
    JsonActionMetaDataMsg,
    JsonActionNetworkMsg,
    JsonActionRequestMsg,
    JsonActionResponderMsg,
    JsonActionResponseMsg,
    decode_action_payload,
)
from .mqtt import (
    TYPE_ACTION_METADATA,
    MqttMessage,
    MqttSettings,
    action_request_topic,
    action_responder_topic,
    action_response_topic,
    build_topic,
    validate_topic_name,
)
from .mqtt_json import MqttJsonTransport

logger = logging.getLogger(__name__)

ActionRequestHandler = Callable[[JsonActionNetworkMsg, JsonActionRequestMsg], Awaitable[JsonActionResponseMsg]]


def _action_metadata_filter(
    settings: MqttSettings, responder_id: str, writer_group_name: str, group: WriterGroupDataType
) -> str:
    for writer in group.DataSetWriters:
        writer_transport = writer.TransportSettings
        if isinstance(writer_transport, BrokerDataSetWriterTransportDataType) and writer_transport.MetaDataQueueName:
            return validate_topic_name(writer_transport.MetaDataQueueName)
    return build_topic(settings, TYPE_ACTION_METADATA, responder_id, writer_group_name) + "/+"


class MqttActionResponder:
    """Executes the Action requests of one WriterGroup and announces the responder configuration"""

    def __init__(
        self,
        transport: MqttJsonTransport,
        responder_id: str,
        writer_group_name: str,
        metadata: JsonActionMetaDataMsg,
        handler: ActionRequestHandler,
        content_mask: JsonDataSetMessageContentMask,
        field_mask: DataSetFieldContentMask = DataSetFieldContentMask(0),
        responder_message: JsonActionResponderMsg | None = None,
        group_transport: object | None = None,
        writer_transport: object | None = None,
    ) -> None:
        if responder_id != str(transport.get_publisher_id()):
            raise UaError("Action responder id must equal the transport PublisherId")
        self._transport = transport
        self._responder_id = responder_id
        self._writer_group_name = writer_group_name
        self._metadata = metadata
        self._handler = handler
        self._content_mask = content_mask
        self._field_mask = field_mask
        self._responder_message = responder_message
        self._group_transport = group_transport
        self._writer_transport = writer_transport
        self._topic_filter = action_request_topic(transport.settings, responder_id, writer_group_name, group_transport)
        self._started = False
        self._request_tasks: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        """Subscribes the action-request topic and publishes the retained ActionMetaData"""
        if self._started:
            return

        async def receive(message: MqttMessage) -> None:
            decoded = self._transport.decode(message)
            if not isinstance(decoded, JsonActionNetworkMsg):
                return
            if decoded.Messages and isinstance(decoded.Messages[0], JsonActionResponseMsg):
                logger.warning("Ignoring Action response received on request topic %s", message.topic)
                return
            timeout_hint = decoded.TimeoutHint
            if decoded.PublisherId != self._responder_id:
                logger.warning("Ignoring Action request NetworkMessage that does not identify this responder")
                return
            if timeout_hint is None or not math.isfinite(timeout_hint) or timeout_hint <= 0:
                logger.warning("Ignoring Action request with invalid TimeoutHint %s", timeout_hint)
                return
            timeout = max(timeout_hint / 1000, 0.001)
            for request in decoded.Messages:
                self._spawn_request(decoded, request, timeout)

        qos = self._transport.settings.qos
        granted_qos = await self._transport.subscribe(self._topic_filter, qos, receive)
        if granted_qos < qos:
            await self._transport.unsubscribe(self._topic_filter)
            raise UaError(f"MQTT broker granted QoS {granted_qos} for Action request subscription")
        try:
            await self._transport.send_json_action_metadata(
                self._metadata, self._writer_group_name, self._writer_transport
            )
            if self._responder_message is not None:
                await self._transport.send_json_action_responder(self._responder_message)
        except BaseException:
            await self._transport.unsubscribe(self._topic_filter)
            raise
        self._started = True

    def _spawn_request(
        self,
        decoded: JsonActionNetworkMsg,
        request: JsonActionRequestMsg | JsonActionResponseMsg,
        timeout: float,
    ) -> None:
        task = asyncio.create_task(self._handle_request(decoded, request, timeout))
        self._request_tasks.add(task)
        task.add_done_callback(self._request_tasks.discard)

    async def _handle_request(
        self,
        decoded: JsonActionNetworkMsg,
        request: JsonActionRequestMsg | JsonActionResponseMsg,
        timeout: float,
    ) -> None:
        try:
            if isinstance(request, JsonActionResponseMsg):
                logger.warning("Ignoring Action response message on the Action request topic")
                return
            target_ids = {target.ActionTargetId for target in self._metadata.ActionTargets}
            if request.ActionTargetId not in target_ids:
                logger.warning("Ignoring Action request with unknown ActionTargetId %s", request.ActionTargetId)
                return
            if (
                request.MetaDataVersion is not None
                and request.MetaDataVersion != self._metadata.Request.ConfigurationVersion
            ):
                logger.warning("Ignoring Action request whose metadata version does not match the ActionMetaData")
                return
            fields = {str(field.Name): field for field in self._metadata.Request.Fields if field.Name is not None}
            request.fields = fields
            request.Payload = decode_action_payload(
                request.Payload, fields, self._content_mask, tuple(self._metadata.Request.Namespaces)
            )
            try:
                response = await asyncio.wait_for(self._handler(decoded, request), timeout=timeout)
            except TimeoutError:
                logger.warning("Action request %s timed out", request.RequestId)
                return
            if response.RequestId != request.RequestId or response.ActionTargetId != request.ActionTargetId:
                logger.warning("Dropping Action response that does not match its request")
                return
            response.fields = {
                str(field.Name): field for field in self._metadata.Response.Fields if field.Name is not None
            }
            response.DataSetWriterName = self._metadata.DataSetWriterName
            response.WriterGroupName = self._writer_group_name
            if JsonDataSetMessageContentMask.MetaDataVersion in self._content_mask:
                response.MetaDataVersion = self._metadata.Response.ConfigurationVersion
            elif JsonDataSetMessageContentMask.MinorVersion in self._content_mask:
                response.MinorVersion = self._metadata.Response.ConfigurationVersion.MinorVersion
            if JsonDataSetMessageContentMask.Timestamp in self._content_mask:
                response.Timestamp = datetime.now(UTC)
            response_message = JsonActionNetworkMsg(
                PublisherId=self._responder_id,
                RequestorId=decoded.RequestorId,
                CorrelationData=decoded.CorrelationData,
                Messages=[response],
            )
            await self._transport.send_json_action_response(
                response_message,
                self._responder_id,
                self._writer_group_name,
                decoded.ResponseAddress,
                self._content_mask,
                self._field_mask,
            )
        except Exception:
            logger.exception("Cannot handle Action request %s", request.RequestId)

    async def stop(self) -> None:
        """Unsubscribes the action-request topic and cancels the running request handlers"""
        if not self._started:
            return
        try:
            await self._transport.unsubscribe(self._topic_filter)
        finally:
            tasks = list(self._request_tasks)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self._request_tasks.clear()
            self._started = False


class MqttActionRequestor:
    """Sends Action requests and resolves responder topics from retained announcements"""

    def __init__(
        self,
        transport: MqttJsonTransport,
        requestor_id: str,
        metadata: JsonActionMetaDataMsg | None = None,
        content_mask: JsonDataSetMessageContentMask = JsonDataSetMessageContentMask(0),
        field_mask: DataSetFieldContentMask = DataSetFieldContentMask(0),
    ) -> None:
        self._transport = transport
        self._requestor_id = requestor_id
        self._metadata = metadata
        self._content_mask = content_mask
        self._field_mask = field_mask
        self._next_request_id = 1
        self._request_lock = asyncio.Lock()
        self._responder_connections: dict[str, PubSubConnectionDataType] = {}
        self._discovered_metadata: dict[tuple[str, str], JsonActionMetaDataMsg] = {}

    async def discover(self, responder_id: str, timeout: float) -> PubSubConnectionDataType:
        """Waits for the retained ActionResponder message and caches the announced connection"""
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Action discovery timeout must be positive and finite")
        topic = action_responder_topic(self._transport.settings, responder_id)
        connection_event = asyncio.Event()
        connections: list[PubSubConnectionDataType] = []

        async def receive(message: MqttMessage) -> None:
            decoded = self._transport.decode(message)
            if not isinstance(decoded, JsonActionResponderMsg) or decoded.PublisherId != responder_id:
                return
            connections.append(decoded.Connection)
            connection_event.set()

        qos = self._transport.settings.qos
        granted_qos = await self._transport.subscribe(topic, qos, receive)
        if granted_qos < qos:
            await self._transport.unsubscribe(topic)
            raise UaError(f"MQTT broker granted QoS {granted_qos} for Action responder subscription")
        try:
            await asyncio.wait_for(connection_event.wait(), timeout=timeout)
        finally:
            await self._transport.unsubscribe(topic)
        connection = connections[0]
        self._responder_connections[responder_id] = connection
        return connection

    async def discover_metadata(
        self, responder_id: str, writer_group_name: str, timeout: float
    ) -> JsonActionMetaDataMsg:
        """Waits for the retained ActionMetaData of a discovered responder and caches it"""
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Action discovery timeout must be positive and finite")
        connection = self._responder_connections.get(responder_id)
        if connection is None:
            raise UaError(f"Responder {responder_id} was not discovered")
        group = next((group for group in connection.WriterGroups if group.Name == writer_group_name), None)
        if group is None:
            raise UaError(f"WriterGroup {writer_group_name} was not announced by responder {responder_id}")
        topic_filter = _action_metadata_filter(self._transport.settings, responder_id, writer_group_name, group)
        metadata_event = asyncio.Event()
        metadata_holder: list[JsonActionMetaDataMsg] = []

        async def receive(message: MqttMessage) -> None:
            decoded = self._transport.decode(message)
            if not isinstance(decoded, JsonActionMetaDataMsg) or decoded.PublisherId != responder_id:
                return
            metadata_holder.append(decoded)
            metadata_event.set()

        qos = self._transport.settings.qos
        granted_qos = await self._transport.subscribe(topic_filter, qos, receive)
        if granted_qos < qos:
            await self._transport.unsubscribe(topic_filter)
            raise UaError(f"MQTT broker granted QoS {granted_qos} for ActionMetaData subscription")
        try:
            await asyncio.wait_for(metadata_event.wait(), timeout=timeout)
        finally:
            await self._transport.unsubscribe(topic_filter)
        metadata = metadata_holder[0]
        self._discovered_metadata[(responder_id, writer_group_name)] = metadata
        return metadata

    async def request(
        self,
        responder_id: str,
        writer_group_name: str,
        request: JsonActionRequestMsg,
        timeout: float,
        response_address: str | None = None,
    ) -> JsonActionResponseMsg:
        """Sends one Action request and waits for its response"""
        async with self._request_lock:
            return await self._send_request(responder_id, writer_group_name, request, timeout, response_address)

    def _group_transport(self, responder_id: str, writer_group_name: str) -> object | None:
        connection = self._responder_connections.get(responder_id)
        if connection is None:
            return None
        group = next((group for group in connection.WriterGroups if group.Name == writer_group_name), None)
        return group.TransportSettings if group is not None else None

    async def _send_request(
        self,
        responder_id: str,
        writer_group_name: str,
        request: JsonActionRequestMsg,
        timeout: float,
        response_address: str | None = None,
    ) -> JsonActionResponseMsg:
        if not math.isfinite(timeout) or timeout <= 0 or not math.isfinite(timeout * 1000):
            raise ValueError("Action timeout must be positive and finite")
        metadata = self._metadata
        if metadata is None:
            metadata = self._discovered_metadata.get((responder_id, writer_group_name))
        if metadata is None:
            raise UaError("Action metadata is required, configure it or call discover_metadata")
        request.fields = {str(field.Name): field for field in metadata.Request.Fields if field.Name is not None}
        request.DataSetWriterId = metadata.DataSetWriterId
        request.DataSetWriterName = metadata.DataSetWriterName
        request.WriterGroupName = writer_group_name
        if JsonDataSetMessageContentMask.MetaDataVersion in self._content_mask:
            request.MetaDataVersion = metadata.Request.ConfigurationVersion
        elif JsonDataSetMessageContentMask.MinorVersion in self._content_mask:
            request.MinorVersion = metadata.Request.ConfigurationVersion.MinorVersion
        if JsonDataSetMessageContentMask.Timestamp in self._content_mask:
            request.Timestamp = datetime.now(UTC)
        request.RequestId = self._next_request_id
        self._next_request_id = (self._next_request_id % 0xFFFF) + 1
        correlation = secrets.token_bytes(16)
        topic = response_address or action_response_topic(self._transport.settings, responder_id, writer_group_name)
        response_event = asyncio.Event()
        response_holder: list[JsonActionResponseMsg] = []

        async def receive(message: MqttMessage) -> None:
            try:
                decoded = self._transport.decode(message)
                if not isinstance(decoded, JsonActionNetworkMsg):
                    return
                if (
                    decoded.PublisherId != responder_id
                    or decoded.CorrelationData != correlation
                    or decoded.RequestorId != self._requestor_id
                ):
                    return
                for response in decoded.Messages:
                    if (
                        isinstance(response, JsonActionResponseMsg)
                        and response.RequestId == request.RequestId
                        and response.ActionTargetId == request.ActionTargetId
                    ):
                        response.fields = {
                            str(field.Name): field for field in metadata.Response.Fields if field.Name is not None
                        }
                        response.Payload = decode_action_payload(
                            response.Payload,
                            response.fields,
                            self._content_mask,
                            tuple(metadata.Response.Namespaces),
                        )
                        response_holder.append(response)
                        response_event.set()
                        return
            except Exception:
                logger.exception("Cannot handle Action response on topic %s", message.topic)

        requested_qos = self._transport.settings.qos
        granted_qos = await self._transport.subscribe(topic, requested_qos, receive)
        if granted_qos < requested_qos:
            await self._transport.unsubscribe(topic)
            raise UaError(f"MQTT broker granted QoS {granted_qos} for Action response subscription")
        network_message = JsonActionNetworkMsg(
            PublisherId=responder_id,
            RequestorId=self._requestor_id,
            TimeoutHint=timeout * 1000,
            ResponseAddress=topic,
            CorrelationData=correlation,
            Messages=[request],
        )
        try:
            await self._transport.send_json_action_request(
                network_message,
                responder_id,
                writer_group_name,
                self._content_mask,
                self._field_mask,
                self._group_transport(responder_id, writer_group_name),
            )
            await asyncio.wait_for(response_event.wait(), timeout=timeout)
            return response_holder[0]
        finally:
            await self._transport.unsubscribe(topic)
