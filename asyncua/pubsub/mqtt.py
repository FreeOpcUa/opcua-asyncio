"""
MQTT transport for PubSub JSON (OPC 10000-14, 7.3.4).
The MQTT client is injected through the MqttClient protocol, no MQTT library is required.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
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
from ..ua.uatypes import QualifiedName, Variant, VariantType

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


class MqttProtocolVersion(Enum):
    V311 = "3.1.1"
    V50 = "5.0"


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

    @property
    def protocol_version(self) -> MqttProtocolVersion: ...

    async def connect(
        self,
        settings: MqttSettings,
        publisher_id: str,
        will: MqttMessage | None = None,
    ) -> None:
        """Connects with PubSub settings, using PublisherId as ClientID when none is configured."""
        ...

    async def disconnect(self) -> None:
        """Disconnects from the broker"""
        ...

    async def publish(self, message: MqttMessage) -> None:
        """Publishes a message"""
        ...

    async def subscribe(self, topic: str, qos: int, handler: MqttHandler) -> int:
        """Subscribes and returns the granted QoS, or raises if the subscription is rejected."""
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
    status_interval: positive intervals enable cyclic status; None requires an exclusive PublisherId and uses a Will
    """

    prefix: str = DEFAULT_PREFIX
    qos: int = 1
    metadata_expiry: int | None = 3600
    url: str = "mqtt://localhost:1883"
    announce_connection: bool = False
    status_interval: float | None = None
    mqtt_version: str = "BestAvailable"
    client_id: str | None = None
    connection_properties: list[KeyValuePair] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.qos not in (0, 1, 2):
            raise ValueError("qos must be 0, 1 or 2")
        if self.metadata_expiry is not None and self.metadata_expiry <= 0:
            raise ValueError("metadata_expiry must be positive")
        if self.status_interval is not None and self.status_interval <= 0:
            raise ValueError("status_interval must be positive")
        if self.mqtt_version not in {"3.1.1", "5.0", "BestAvailable"}:
            raise ValueError(f"Unsupported MQTT version: {self.mqtt_version}")

    def get_key_value(self) -> list[KeyValuePair]:
        known = {"connection-MqttVersion", "connection-MqttTopicPrefix", "connection-ClientID"}
        properties = (
            []
            if self.mqtt_version == "3.1.1"
            else [pair for pair in self.connection_properties if str(pair.Key.Name) not in known]
        )
        if self.mqtt_version != "3.1.1":
            if self.mqtt_version != "BestAvailable":
                properties.append(
                    KeyValuePair(
                        QualifiedName("connection-MqttVersion", 0), Variant(self.mqtt_version, VariantType.String)
                    )
                )
            properties.append(
                KeyValuePair(QualifiedName("connection-MqttTopicPrefix", 0), Variant(self.prefix, VariantType.String))
            )
        if self.client_id is not None:
            properties.append(
                KeyValuePair(QualifiedName("connection-ClientID", 0), Variant(self.client_id, VariantType.String))
            )
        return properties

    @classmethod
    def from_key_value(cls, url: str, properties: list[KeyValuePair]) -> MqttSettings:
        settings: dict[str, str] = {}
        for pair in properties:
            if pair.Key.NamespaceIndex != 0:
                raise UaError("MQTT connection property QualifiedName must use NamespaceIndex 0")
            if pair.Value.Value is not None:
                settings[str(pair.Key.Name)] = str(pair.Value.Value)
        return cls(
            url=url,
            prefix=settings.get("connection-MqttTopicPrefix", DEFAULT_PREFIX),
            mqtt_version=settings.get("connection-MqttVersion", "BestAvailable"),
            client_id=settings.get("connection-ClientID"),
            connection_properties=properties,
        )

    def get_address(self) -> NetworkAddressUrlDataType:
        return NetworkAddressUrlDataType("", self.url)


def qos_from_broker(qos: BrokerTransportQualityOfService | int | None, default: int) -> int:
    if qos is None:
        return default
    return _QOS_MAP.get(BrokerTransportQualityOfService(qos), default)


def validate_topic_level(level: str) -> str:
    """Checks a topic level as required by OPC 10000-14, 7.3.4.7.1"""
    invalid_character = any(
        not character.isprintable() or (character.isspace() and character != " ") for character in level
    )
    if not level or level.startswith("$") or any(character in level for character in "/+#") or invalid_character:
        raise UaError(f"Invalid MQTT topic level: {level!r}")
    return level


def validate_topic_name(topic: str) -> str:
    for level in topic.split("/"):
        validate_topic_level(level)
    return topic


def validate_topic_filter(topic_filter: str) -> str:
    levels = topic_filter.split("/")
    for index, level in enumerate(levels):
        if level == "#":
            if index != len(levels) - 1:
                raise UaError(f"Invalid MQTT topic filter: {topic_filter!r}")
        elif level == "+":
            continue
        else:
            if "+" in level or "#" in level:
                raise UaError(f"Invalid MQTT topic filter: {topic_filter!r}")
            validate_topic_level(level)
    return topic_filter


def build_topic(
    settings: MqttSettings,
    message_type: str,
    publisher_id: str,
    writer_group: str | None = None,
    writer: str | None = None,
) -> str:
    prefix_levels = [validate_topic_level(level) for level in settings.prefix.split("/")]
    levels = [
        *prefix_levels,
        ENCODING_JSON,
        validate_topic_level(message_type),
        validate_topic_level(str(publisher_id)),
    ]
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
        return validate_topic_name(writer_transport.QueueName)
    if isinstance(group_transport, BrokerWriterGroupTransportDataType) and group_transport.QueueName:
        return validate_topic_name(group_transport.QueueName)
    return build_topic(settings, TYPE_DATA, publisher_id, writer_group, writer)


def metadata_topic(
    settings: MqttSettings,
    publisher_id: str,
    writer_group: str,
    writer: str,
    writer_transport: object | None = None,
) -> str:
    if isinstance(writer_transport, BrokerDataSetWriterTransportDataType) and writer_transport.MetaDataQueueName:
        return validate_topic_name(writer_transport.MetaDataQueueName)
    return build_topic(settings, TYPE_METADATA, publisher_id, writer_group, writer)


def reader_data_filter(settings: MqttSettings, publisher_id: str, transport: object | None) -> str:
    if isinstance(transport, BrokerDataSetReaderTransportDataType) and transport.QueueName:
        return validate_topic_filter(transport.QueueName)
    return build_topic(settings, TYPE_DATA, publisher_id) + "/#"


def reader_metadata_filter(settings: MqttSettings, publisher_id: str, transport: object | None) -> str:
    if isinstance(transport, BrokerDataSetReaderTransportDataType) and transport.MetaDataQueueName:
        return validate_topic_filter(transport.MetaDataQueueName)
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
