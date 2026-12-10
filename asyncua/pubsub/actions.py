"""Callback-driven MQTT Action request and response support."""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from ..ua.uaerrors import UaError
from ..ua.uaprotocol_auto import DataSetFieldContentMask, JsonDataSetMessageContentMask
from .json_message import (
    JsonActionMetaDataMsg,
    JsonActionNetworkMsg,
    JsonActionRequestMsg,
    JsonActionResponderMsg,
    JsonActionResponseMsg,
    decode_action_payload,
)
from .mqtt import MqttMessage, action_request_topic, action_response_topic
from .mqtt_json import MqttJsonTransport

logger = logging.getLogger(__name__)

ActionRequestHandler = Callable[[JsonActionNetworkMsg, JsonActionRequestMsg], Awaitable[JsonActionResponseMsg]]


class MqttActionResponder:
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
    ) -> None:
        self._transport = transport
        self._responder_id = responder_id
        self._writer_group_name = writer_group_name
        self._metadata = metadata
        self._handler = handler
        self._content_mask = content_mask
        self._field_mask = field_mask
        self._responder_message = responder_message
        self._topic_filter = action_request_topic(transport._settings, responder_id, writer_group_name)
        self._started = False

    async def start(self) -> None:
        if self._started:
            return

        async def receive(message: MqttMessage) -> None:
            decoded = self._transport.decode(message)
            if not isinstance(decoded, JsonActionNetworkMsg):
                return
            if decoded.Messages and isinstance(decoded.Messages[0], JsonActionResponseMsg):
                logger.warning("Ignoring Action response received on request topic %s", message.topic)
                return
            if decoded.PublisherId != self._responder_id or decoded.TimeoutHint is None:
                raise UaError("Action request NetworkMessage does not identify this responder or timeout")
            target_ids = {target.ActionTargetId for target in self._metadata.ActionTargets}
            fields = {str(field.Name): field for field in self._metadata.Request.Fields if field.Name is not None}
            for request in decoded.Messages:
                if not isinstance(request, JsonActionRequestMsg):
                    raise UaError("Action request topic contained a response message")
                if request.ActionTargetId not in target_ids:
                    raise UaError(f"Unknown ActionTargetId {request.ActionTargetId}")
                if (
                    request.MetaDataVersion is not None
                    and request.MetaDataVersion != self._metadata.Request.ConfigurationVersion
                ):
                    raise UaError("Action request metadata version does not match ActionMetaData")
                request.fields = fields
                request.Payload = decode_action_payload(
                    request.Payload, fields, self._content_mask, tuple(self._metadata.Request.Namespaces)
                )
                try:
                    response = await asyncio.wait_for(
                        self._handler(decoded, request), timeout=max(decoded.TimeoutHint / 1000, 0.001)
                    )
                except TimeoutError:
                    logger.warning("Action request %s timed out", request.RequestId)
                    continue
                if response.RequestId != request.RequestId or response.ActionTargetId != request.ActionTargetId:
                    raise UaError("Action response RequestId and ActionTargetId must match the request")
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

        qos = self._transport._settings.qos
        granted_qos = await self._transport.subscribe(self._topic_filter, qos, receive)
        if granted_qos < qos:
            await self._transport.unsubscribe(self._topic_filter)
            raise UaError(f"MQTT broker granted QoS {granted_qos} for Action request subscription")
        try:
            await self._transport.send_json_action_metadata(self._metadata, self._writer_group_name)
            if self._responder_message is not None:
                await self._transport.send_json_action_responder(self._responder_message)
        except BaseException:
            await self._transport.unsubscribe(self._topic_filter)
            raise
        self._started = True

    async def stop(self) -> None:
        if not self._started:
            return
        await self._transport.unsubscribe(self._topic_filter)
        self._started = False


class MqttActionRequestor:
    def __init__(
        self,
        transport: MqttJsonTransport,
        requestor_id: str,
        metadata: JsonActionMetaDataMsg,
        content_mask: JsonDataSetMessageContentMask,
        field_mask: DataSetFieldContentMask = DataSetFieldContentMask(0),
    ) -> None:
        self._transport = transport
        self._requestor_id = requestor_id
        self._metadata = metadata
        self._content_mask = content_mask
        self._field_mask = field_mask
        self._next_request_id = 1
        self._request_lock = asyncio.Lock()

    async def request(
        self,
        responder_id: str,
        writer_group_name: str,
        request: JsonActionRequestMsg,
        timeout: float,
        response_address: str | None = None,
    ) -> JsonActionResponseMsg:
        async with self._request_lock:
            return await self._send_request(responder_id, writer_group_name, request, timeout, response_address)

    async def _send_request(
        self,
        responder_id: str,
        writer_group_name: str,
        request: JsonActionRequestMsg,
        timeout: float,
        response_address: str | None = None,
    ) -> JsonActionResponseMsg:
        if timeout <= 0:
            raise ValueError("Action timeout must be positive")
        request.fields = {str(field.Name): field for field in self._metadata.Request.Fields if field.Name is not None}
        request.DataSetWriterId = self._metadata.DataSetWriterId
        request.DataSetWriterName = self._metadata.DataSetWriterName
        request.WriterGroupName = writer_group_name
        if JsonDataSetMessageContentMask.MetaDataVersion in self._content_mask:
            request.MetaDataVersion = self._metadata.Request.ConfigurationVersion
        elif JsonDataSetMessageContentMask.MinorVersion in self._content_mask:
            request.MinorVersion = self._metadata.Request.ConfigurationVersion.MinorVersion
        if JsonDataSetMessageContentMask.Timestamp in self._content_mask:
            request.Timestamp = datetime.now(UTC)
        request.RequestId = self._next_request_id
        self._next_request_id = (self._next_request_id % 0xFFFF) + 1
        correlation = secrets.token_bytes(16)
        topic = response_address or action_response_topic(self._transport._settings, responder_id, writer_group_name)
        response_event = asyncio.Event()
        response_holder: list[JsonActionResponseMsg] = []

        async def receive(message: MqttMessage) -> None:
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
                        str(field.Name): field for field in self._metadata.Response.Fields if field.Name is not None
                    }
                    response.Payload = decode_action_payload(
                        response.Payload,
                        response.fields,
                        self._content_mask,
                        tuple(self._metadata.Response.Namespaces),
                    )
                    response_holder.append(response)
                    response_event.set()
                    return

        requested_qos = self._transport._settings.qos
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
            )
            await asyncio.wait_for(response_event.wait(), timeout=timeout)
            return response_holder[0]
        finally:
            await self._transport.unsubscribe(topic)
