"""
Transport which sends and receives PubSub JSON messages through an injected MqttClient
"""

from __future__ import annotations

import logging
from typing import Any

from ..ua.uaprotocol_auto import DataSetWriterDataType, PubSubConnectionDataType, PubSubState, WriterGroupDataType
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
    MqttSettings,
    build_topic,
    data_topic,
    metadata_topic,
    qos_from_broker,
)

logger = logging.getLogger(__name__)

UA_MESSAGE_TYPE = "UAMessageType"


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

    def get_publisher_id(self) -> Byte | UInt16 | UInt32 | UInt64 | String:
        return self._publisher_id

    def _status_message(self, state: PubSubState) -> MqttMessage:
        msg = JsonStatusMsg(PublisherId=str(self._publisher_id), Status=state, IsCyclic=False)
        return self._message(
            build_topic(self._settings, TYPE_STATUS, str(self._publisher_id)),
            to_bytes(encode_status_message(msg)),
            TYPE_STATUS,
        )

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

    async def start(self, announce: PubSubConnectionDataType | None = None) -> None:
        await self._client.connect(self._status_message(PubSubState.Error))
        self._connected = True
        await self._client.publish(self._status_message(PubSubState.Operational))
        if announce is not None:
            await self.send_json_connection(JsonConnectionMsg(PublisherId=str(self._publisher_id), Connection=announce))

    async def stop(self) -> None:
        if not self._connected:
            return
        self._connected = False
        try:
            await self._client.publish(self._status_message(PubSubState.Disabled))
        finally:
            await self._client.disconnect()

    async def subscribe(self, topic_filter: str, handler: MqttHandler) -> None:
        await self._client.subscribe(topic_filter, self._settings.qos, handler)

    async def unsubscribe(self, topic_filter: str) -> None:
        await self._client.unsubscribe(topic_filter)

    async def send_json_data(
        self,
        group: WriterGroupDataType,
        writer: DataSetWriterDataType | None,
        message: dict[str, Any] | list[Any],
    ) -> None:
        topic = data_topic(
            self._settings,
            str(self._publisher_id),
            group.Name,
            group.TransportSettings,
            writer.Name if writer is not None else None,
            writer.TransportSettings if writer is not None else None,
        )
        qos = self._qos(group, writer)
        await self._client.publish(self._message(topic, to_bytes(message), TYPE_DATA, qos))

    async def send_json_metadata(
        self, group: WriterGroupDataType, writer: DataSetWriterDataType, message: JsonMetaDataMsg
    ) -> None:
        topic = metadata_topic(
            self._settings, str(self._publisher_id), group.Name, writer.Name, writer.TransportSettings
        )
        await self._client.publish(self._message(topic, to_bytes(encode_metadata_message(message)), TYPE_METADATA))

    async def send_json_connection(self, message: JsonConnectionMsg) -> None:
        topic = build_topic(self._settings, TYPE_CONNECTION, str(self._publisher_id))
        await self._client.publish(self._message(topic, to_bytes(encode_connection_message(message)), TYPE_CONNECTION))

    def _qos(self, group: WriterGroupDataType, writer: DataSetWriterDataType | None) -> int:
        requested = getattr(writer.TransportSettings, "RequestedDeliveryGuarantee", None) if writer else None
        if not requested:
            requested = getattr(group.TransportSettings, "RequestedDeliveryGuarantee", None)
        return qos_from_broker(requested, self._settings.qos)

    def decode(
        self, message: MqttMessage
    ) -> JsonNetworkMsg | JsonMetaDataMsg | JsonStatusMsg | JsonConnectionMsg | None:
        try:
            return decode_message(message.payload)
        except Exception:
            logger.exception("Cannot decode JSON PubSub message on topic %s", message.topic)
            return None
