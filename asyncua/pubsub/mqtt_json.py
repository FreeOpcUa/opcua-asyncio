"""
Transport which sends and receives PubSub JSON messages through an injected MqttClient
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from ..ua.uaerrors import UaError
from ..ua.uaprotocol_auto import (
    BrokerDataSetWriterTransportDataType,
    BrokerTransportQualityOfService,
    DataSetWriterDataType,
    PubSubConnectionDataType,
    PubSubState,
    WriterGroupDataType,
)
from ..ua.uatypes import Byte, String, UInt16, UInt32, UInt64
from .json_message import (
    JsonConnectionMsg,
    JsonMetaDataMsg,
    JsonNetworkMsg,
    JsonStatusMsg,
    decode_message,
    encode_connection_message,
    encode_metadata_message,
    encode_status_message,
    to_bytes,
)
from .mqtt import (
    CONTENT_TYPE_JSON,
    RETAINED_TYPES,
    TYPE_CONNECTION,
    TYPE_DATA,
    TYPE_METADATA,
    TYPE_STATUS,
    MqttClient,
    MqttHandler,
    MqttMessage,
    MqttProtocolVersion,
    MqttSettings,
    build_topic,
    data_topic,
    metadata_topic,
    qos_from_broker,
)

logger = logging.getLogger(__name__)

UA_MESSAGE_TYPE = "UAMessageType"
RetainedMessageFactory = Callable[[], MqttMessage]


class MqttJsonTransport:
    """Sends and receives PubSub JSON messages over MQTT"""

    def __init__(
        self,
        client: MqttClient,
        settings: MqttSettings,
        publisher_id: Byte | UInt16 | UInt32 | UInt64 | String,
    ) -> None:
        self._client = client
        self._settings = settings
        self._publisher_id = publisher_id
        self._connected = False
        self._discovery_filters: list[str] = []
        self._retained_topics: set[str] = set()
        self._retained_factories: dict[str, RetainedMessageFactory] = {}
        self._refresh_task: asyncio.Task[None] | None = None
        self._status_task: asyncio.Task[None] | None = None

    def get_publisher_id(self) -> Byte | UInt16 | UInt32 | UInt64 | String:
        return self._publisher_id

    def _status_topic(self) -> str:
        return build_topic(self._settings, TYPE_STATUS, str(self._publisher_id))

    def _connection_topic(self) -> str:
        return build_topic(self._settings, TYPE_CONNECTION, str(self._publisher_id))

    def _status_message(self, state: PubSubState) -> MqttMessage:
        interval = self._settings.status_interval
        cyclic = interval is not None and state is PubSubState.Operational
        now = datetime.now(UTC)
        message = JsonStatusMsg(
            PublisherId=str(self._publisher_id),
            Status=state,
            IsCyclic=cyclic,
            Timestamp=now if cyclic else None,
            NextReportTime=now + timedelta(seconds=interval) if cyclic and interval is not None else None,
        )
        return self._message(self._status_topic(), to_bytes(encode_status_message(message)), TYPE_STATUS)

    async def _publish(self, message: MqttMessage, refresh: RetainedMessageFactory | None = None) -> None:
        await self._client.publish(message)
        if not message.retain:
            return
        if message.payload:
            self._retained_topics.add(message.topic)
            if refresh is not None:
                self._retained_factories[message.topic] = refresh
        else:
            self._retained_topics.discard(message.topic)
            self._retained_factories.pop(message.topic, None)

    async def _publish_status(self, state: PubSubState) -> None:
        await self._publish(self._status_message(state), lambda: self._status_message(state))

    async def _subscribe_discovery_topics(self, expected_topics: set[str]) -> None:
        publisher_id = str(self._publisher_id)
        metadata_filter = build_topic(self._settings, TYPE_METADATA, publisher_id) + "/#"
        filters = {
            metadata_filter,
            self._status_topic(),
            self._connection_topic(),
            *expected_topics,
        }

        async def clear_stale(message: MqttMessage) -> None:
            if not message.retain or not message.payload:
                return
            self._retained_topics.add(message.topic)
            if message.topic not in expected_topics:
                await self._publish(MqttMessage(message.topic, b"", message.qos, retain=True))

        for topic_filter in sorted(filters):
            granted_qos = await self._client.subscribe(topic_filter, self._settings.qos, clear_stale)
            if granted_qos < self._settings.qos:
                raise UaError(f"MQTT broker granted QoS {granted_qos} for discovery filter {topic_filter}")
            self._discovery_filters.append(topic_filter)

    async def _refresh_retained(self) -> None:
        expiry = self._settings.metadata_expiry
        if expiry is None:
            return
        while True:
            await asyncio.sleep(expiry / 2)
            for factory in list(self._retained_factories.values()):
                try:
                    await self._publish(factory())
                except Exception:
                    logger.exception("Cannot refresh retained MQTT PubSub message")

    async def _publish_cyclic_status(self) -> None:
        interval = self._settings.status_interval
        if interval is None:
            return
        while True:
            await asyncio.sleep(interval)
            await self._publish_status(PubSubState.Operational)

    def _message(self, topic: str, payload: bytes, message_type: str, qos: int | None = None) -> MqttMessage:
        return MqttMessage(
            topic=topic,
            payload=payload,
            qos=self._settings.qos if qos is None else qos,
            retain=message_type in RETAINED_TYPES,
            content_type=CONTENT_TYPE_JSON,
            user_properties={UA_MESSAGE_TYPE: f"ua-{message_type}"},
            message_expiry=self._settings.metadata_expiry if message_type in RETAINED_TYPES else None,
        )

    async def start(
        self,
        announce: PubSubConnectionDataType | None = None,
        retained_topics: set[str] | None = None,
    ) -> None:
        will = None if self._settings.status_interval is not None else self._status_message(PubSubState.Error)
        await self._client.connect(self._settings, str(self._publisher_id), will)
        self._connected = True
        if (
            self._settings.mqtt_version != "BestAvailable"
            and self._settings.mqtt_version != self._client.protocol_version.value
        ):
            await self._client.disconnect()
            self._connected = False
            raise UaError("The injected MQTT client negotiated a different protocol version than configured")
        if self._client.protocol_version is MqttProtocolVersion.V50 and self._settings.metadata_expiry is None:
            await self._client.disconnect()
            self._connected = False
            raise UaError("MQTT 5.0 requires an expiry interval for retained PubSub messages")
        try:
            expected_topics = set(retained_topics or ())
            expected_topics.add(self._status_topic())
            if announce is not None:
                expected_topics.add(self._connection_topic())
            await self._subscribe_discovery_topics(expected_topics)
            await self._publish_status(PubSubState.Operational)
            if announce is not None:
                await self.send_json_connection(
                    JsonConnectionMsg(PublisherId=str(self._publisher_id), Connection=announce)
                )
            if self._settings.status_interval is not None:
                self._status_task = asyncio.create_task(self._publish_cyclic_status())
            if self._client.protocol_version is MqttProtocolVersion.V50:
                self._refresh_task = asyncio.create_task(self._refresh_retained())
        except BaseException:
            try:
                await self.stop()
            except Exception:
                logger.exception("Cannot clean up MQTT transport after startup failure")
            raise

    async def _cancel_task(self, task: asyncio.Task[None] | None) -> None:
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def stop(self) -> None:
        if not self._connected:
            return
        await self._cancel_task(self._status_task)
        await self._cancel_task(self._refresh_task)
        self._status_task = None
        self._refresh_task = None
        try:
            await self._publish_status(PubSubState.Disabled)
            if self._client.protocol_version is MqttProtocolVersion.V311:
                for topic in sorted(self._retained_topics):
                    await self._client.publish(MqttMessage(topic, b"", self._settings.qos, retain=True))
                self._retained_topics.clear()
                self._retained_factories.clear()
        finally:
            for topic_filter in self._discovery_filters:
                try:
                    await self._client.unsubscribe(topic_filter)
                except Exception:
                    logger.exception("Cannot unsubscribe %s", topic_filter)
            self._discovery_filters = []
            self._connected = False
            await self._client.disconnect()

    async def subscribe(self, topic_filter: str, qos: int, handler: MqttHandler) -> int:
        return await self._client.subscribe(topic_filter, qos, handler)

    async def unsubscribe(self, topic_filter: str) -> None:
        await self._client.unsubscribe(topic_filter)

    async def send_json_data(
        self,
        group: WriterGroupDataType,
        writer: DataSetWriterDataType | None,
        message: dict[str, Any] | list[Any],
    ) -> None:
        if group.Name is None:
            raise UaError("MQTT JSON requires a WriterGroup name")
        if writer is not None and writer.Name is None:
            raise UaError("MQTT JSON requires a DataSetWriter name")
        topic = data_topic(
            self._settings,
            str(self._publisher_id),
            str(group.Name),
            group.TransportSettings,
            str(writer.Name) if writer is not None else None,
            writer.TransportSettings if writer is not None else None,
        )
        qos = self._qos(group, writer)
        await self._publish(self._message(topic, to_bytes(message), TYPE_DATA, qos))

    async def send_json_metadata(
        self, group: WriterGroupDataType, writer: DataSetWriterDataType, message: JsonMetaDataMsg
    ) -> None:
        if group.Name is None or writer.Name is None:
            raise UaError("MQTT metadata requires WriterGroup and DataSetWriter names")
        topic = metadata_topic(
            self._settings, str(self._publisher_id), str(group.Name), str(writer.Name), writer.TransportSettings
        )
        qos = self._qos(group, writer)

        def refresh() -> MqttMessage:
            updated = replace(message, MessageId=str(uuid.uuid4()), Timestamp=datetime.now(UTC))
            return self._message(topic, to_bytes(encode_metadata_message(updated)), TYPE_METADATA, qos)

        await self._publish(refresh(), refresh)

    async def send_json_connection(self, message: JsonConnectionMsg) -> None:
        topic = self._connection_topic()

        def refresh() -> MqttMessage:
            updated = replace(message, MessageId=str(uuid.uuid4()), Timestamp=datetime.now(UTC))
            return self._message(topic, to_bytes(encode_connection_message(updated)), TYPE_CONNECTION)

        await self._publish(refresh(), refresh)

    def _qos(self, group: WriterGroupDataType, writer: DataSetWriterDataType | None) -> int:
        writer_transport = writer.TransportSettings if writer is not None else None
        requested = getattr(writer_transport, "RequestedDeliveryGuarantee", None)
        if requested not in (None, BrokerTransportQualityOfService.NotSpecified):
            if not isinstance(writer_transport, BrokerDataSetWriterTransportDataType) or not writer_transport.QueueName:
                raise UaError("A DataSetWriter QoS override requires a QueueName")
            return qos_from_broker(requested, self._settings.qos)
        group_transport = group.TransportSettings
        requested = getattr(group_transport, "RequestedDeliveryGuarantee", None)
        return qos_from_broker(requested, self._settings.qos)

    def decode(
        self, message: MqttMessage
    ) -> JsonNetworkMsg | JsonMetaDataMsg | JsonStatusMsg | JsonConnectionMsg | None:
        try:
            return decode_message(message.payload)
        except Exception:
            logger.exception("Cannot decode JSON PubSub message on topic %s", message.topic)
            return None
