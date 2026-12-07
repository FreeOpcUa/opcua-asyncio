"""
MQTT transport for PubSub JSON (OPC 10000-14, 7.3.4).
The MQTT client is injected through the MqttClient protocol, no MQTT library is required.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from ..ua.uaerrors import UaError
from ..ua.uaprotocol_auto import (
    BrokerDataSetReaderTransportDataType,
    BrokerDataSetWriterTransportDataType,
    BrokerTransportQualityOfService,
    BrokerWriterGroupTransportDataType,
    KeyValuePair,
    NetworkAddressUrlDataType,
)

logger = logging.getLogger(__name__)

MQTT_JSON_PROFILE = "http://opcfoundation.org/UA-Profile/Transport/pubsub-mqtt-json"
MQTT_URI_SCHEME = "mqtt"
CONTENT_TYPE_JSON = "application/json"
DEFAULT_PREFIX = "opcua"
ENCODING_JSON = "json"
TYPE_DATA = "data"
TYPE_METADATA = "metadata"
TYPE_STATUS = "status"
TYPE_CONNECTION = "connection"
RETAINED_TYPES = frozenset({TYPE_METADATA, TYPE_STATUS, TYPE_CONNECTION, "application", "endpoints"})

_QOS_MAP = {
    BrokerTransportQualityOfService.BestEffort: 0,
    BrokerTransportQualityOfService.AtMostOnce: 0,
    BrokerTransportQualityOfService.AtLeastOnce: 1,
    BrokerTransportQualityOfService.ExactlyOnce: 2,
}


@dataclass
class MqttMessage:
    """A message published or received through an MqttClient"""

    topic: str
    payload: bytes
    qos: int = 1
    retain: bool = False
    content_type: str | None = None
    user_properties: dict[str, str] = field(default_factory=dict)
    message_expiry: int | None = None


MqttHandler = Callable[[MqttMessage], Awaitable[None]]


@runtime_checkable
class MqttClient(Protocol):
    """
    Minimal async MQTT client interface needed by PubSub.
    Implement it with any MQTT library (aiomqtt, gmqtt, paho, ...) and inject it into the connection.
    MQTT 3.1.1 clients ignore content_type, user_properties and message_expiry.
    """

    async def connect(self, will: MqttMessage | None = None) -> None:
        """Connects to the broker and registers the last will message"""
        ...

    async def disconnect(self) -> None:
        """Disconnects from the broker"""
        ...

    async def publish(self, message: MqttMessage) -> None:
        """Publishes a message"""
        ...

    async def subscribe(self, topic: str, qos: int, handler: MqttHandler) -> None:
        """Subscribes to a topic filter, the handler is called for each matching message"""
        ...

    async def unsubscribe(self, topic: str) -> None:
        """Removes a subscription"""
        ...


@dataclass
class MqttSettings:
    """
    Settings of a PubSub JSON MQTT connection
    prefix: first topic level
    qos: QoS used if the transport settings do not specify one
    metadata_expiry: Message Expiry Interval in seconds of retained messages (MQTT 5 only)
    announce_connection: publish a retained ua-connection discovery message when the connection starts
    """

    prefix: str = DEFAULT_PREFIX
    qos: int = 1
    metadata_expiry: int | None = None
    url: str = "mqtt://localhost:1883"
    announce_connection: bool = False

    def get_key_value(self) -> list[KeyValuePair]:
        return []

    def get_address(self) -> NetworkAddressUrlDataType:
        return NetworkAddressUrlDataType("", self.url)


def qos_from_broker(qos: BrokerTransportQualityOfService | int | None, default: int) -> int:
    if qos is None:
        return default
    return _QOS_MAP.get(BrokerTransportQualityOfService(qos), default)


def validate_topic_level(level: str) -> str:
    """Checks a topic level as required by OPC 10000-14, 7.3.4.4"""
    if not level or level.startswith("$") or any(c in level for c in "/+#") or any(ord(c) < 32 for c in level):
        raise UaError(f"Invalid MQTT topic level: {level!r}")
    return level


def build_topic(
    settings: MqttSettings,
    message_type: str,
    publisher_id: str,
    writer_group: str | None = None,
    writer: str | None = None,
) -> str:
    levels = [settings.prefix, ENCODING_JSON, message_type, validate_topic_level(str(publisher_id))]
    if writer_group is not None:
        levels.append(validate_topic_level(writer_group))
        if writer is not None:
            levels.append(validate_topic_level(writer))
    return "/".join(levels)


def data_topic(
    settings: MqttSettings,
    publisher_id: str,
    writer_group: str,
    group_transport: object | None,
    writer: str | None = None,
    writer_transport: object | None = None,
) -> str:
    """Topic of data messages, a QueueName overrides the default topic"""
    if isinstance(writer_transport, BrokerDataSetWriterTransportDataType) and writer_transport.QueueName:
        return writer_transport.QueueName
    if isinstance(group_transport, BrokerWriterGroupTransportDataType) and group_transport.QueueName:
        return group_transport.QueueName
    return build_topic(settings, TYPE_DATA, publisher_id, writer_group, writer)


def metadata_topic(
    settings: MqttSettings,
    publisher_id: str,
    writer_group: str,
    writer: str,
    writer_transport: object | None = None,
) -> str:
    if isinstance(writer_transport, BrokerDataSetWriterTransportDataType) and writer_transport.MetaDataQueueName:
        return writer_transport.MetaDataQueueName
    return build_topic(settings, TYPE_METADATA, publisher_id, writer_group, writer)


def reader_data_filter(settings: MqttSettings, publisher_id: str, transport: object | None) -> str:
    if isinstance(transport, BrokerDataSetReaderTransportDataType) and transport.QueueName:
        return transport.QueueName
    return build_topic(settings, TYPE_DATA, publisher_id) + "/#"


def reader_metadata_filter(settings: MqttSettings, publisher_id: str, transport: object | None) -> str:
    if isinstance(transport, BrokerDataSetReaderTransportDataType) and transport.MetaDataQueueName:
        return transport.MetaDataQueueName
    return build_topic(settings, TYPE_METADATA, publisher_id) + "/#"


def topic_matches(topic_filter: str, topic: str) -> bool:
    """Matches a topic against an MQTT topic filter with + and # wildcards"""
    filter_levels = topic_filter.split("/")
    levels = topic.split("/")
    for i, f in enumerate(filter_levels):
        if f == "#":
            return True
        if i >= len(levels) or (f != "+" and f != levels[i]):
            return False
    return len(filter_levels) == len(levels)
