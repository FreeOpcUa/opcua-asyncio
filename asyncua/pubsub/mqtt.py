"""
MQTT transport for PubSub JSON (OPC 10000-14, 7.3.4).
The MQTT client is injected through the MqttClient protocol, no MQTT library is required.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import ssl
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from uuid import uuid4

from ..ua.uaerrors import UaError
from ..ua.uaprotocol_auto import (
    BrokerConnectionTransportDataType,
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
CONTENT_TYPE_JSON_GZIP = "application/json+gzip"
DEFAULT_PREFIX = "opcua"
ENCODING_JSON = "json"
TYPE_DATA = "data"
TYPE_METADATA = "metadata"
TYPE_STATUS = "status"
TYPE_CONNECTION = "connection"
TYPE_APPLICATION = "application"
TYPE_ENDPOINTS = "endpoints"
TYPE_ACTION_REQUEST = "action-request"
TYPE_ACTION_RESPONSE = "action-response"
TYPE_ACTION_METADATA = "action-metadata"
TYPE_ACTION_RESPONDER = "action-responder"
RETAINED_TYPES = frozenset(
    {
        TYPE_METADATA,
        TYPE_STATUS,
        TYPE_CONNECTION,
        TYPE_APPLICATION,
        TYPE_ENDPOINTS,
        TYPE_ACTION_METADATA,
        TYPE_ACTION_RESPONDER,
    }
)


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


@dataclass(frozen=True)
class MqttConnectionOptions:
    """Resolved MQTT broker and client options, without PubSub configuration."""

    url: str
    client_id: str
    protocol_version: MqttProtocolVersion
    keep_alive: int
    ssl_context: ssl.SSLContext | bool
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    properties: dict[str, Any] = field(default_factory=dict, repr=False)


MqttHandler = Callable[[MqttMessage], Awaitable[None]]
MqttCredentialProvider = Callable[[str | None, str | None], Awaitable[tuple[str | None, str | None] | None]]


@runtime_checkable
class MqttClient(Protocol):
    """
    Minimal async MQTT client interface needed by PubSub.
    Implement it with any MQTT library (aiomqtt, gmqtt, paho, ...) and inject it into the connection.
    MQTT 3.1.1 clients ignore content_type, user_properties and message_expiry.
    """

    @property
    def protocol_version(self) -> MqttProtocolVersion: ...

    async def connect(self, options: MqttConnectionOptions, will: MqttMessage | None = None) -> None:
        """Connects using resolved MQTT options."""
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


class RetainedTopicStore(Protocol):
    async def load(self, publisher_key: str) -> set[str]: ...

    async def save(self, publisher_key: str, topics: set[str]) -> None: ...


class JsonFileRetainedTopicStore:
    """Persists retained MQTT topics owned by one PubSub publisher."""

    def __init__(self, directory: str | Path) -> None:
        self._directory = Path(directory)

    def _path(self, publisher_key: str) -> Path:
        name = hashlib.sha256(publisher_key.encode("utf-8")).hexdigest()
        return self._directory / f"{name}.json"

    async def load(self, publisher_key: str) -> set[str]:
        return await asyncio.to_thread(self._load_sync, publisher_key)

    def _load_sync(self, publisher_key: str) -> set[str]:
        path = self._path(publisher_key)
        if not path.exists():
            return set()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise UaError(f"Cannot load retained-topic registry at {path}") from exc
        if not isinstance(data, list) or not all(isinstance(topic, str) for topic in data):
            raise UaError(f"Invalid retained-topic registry at {path}")
        return set(data)

    async def save(self, publisher_key: str, topics: set[str]) -> None:
        await asyncio.to_thread(self._save_sync, publisher_key, topics)

    def _save_sync(self, publisher_key: str, topics: set[str]) -> None:
        path = self._path(publisher_key)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(sorted(topics)), encoding="utf-8")
            temporary.replace(path)
        except OSError as exc:
            temporary.unlink(missing_ok=True)
            raise UaError(f"Cannot save retained-topic registry at {path}") from exc


@dataclass
class MqttSettings:
    """
    Settings of a PubSub JSON MQTT connection
    prefix: first topic level
    qos: QoS used if the transport settings do not specify one
    metadata_expiry: Message Expiry Interval in seconds of retained messages (MQTT 5 only)
    announce_connection: publish a retained ua-connection discovery message when the connection starts
    status_interval: positive intervals publish a cyclic Operational status message in addition to the mandatory Will
    """

    prefix: str = DEFAULT_PREFIX
    qos: int = 1
    metadata_expiry: int | None = 3600
    url: str = "mqtt://localhost:1883"
    announce_connection: bool = False
    announce_application: bool = False
    announce_endpoints: bool = False
    gzip_json: bool = False
    max_decompressed_size: int = 16 * 1024 * 1024
    status_interval: float | None = None
    mqtt_version: str = "BestAvailable"
    client_id: str | None = None
    connection_properties: list[KeyValuePair] = field(default_factory=list)
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    ssl_context: ssl.SSLContext | None = field(default=None, repr=False, compare=False)
    resource_uri: str | None = None
    authentication_profile_uri: str | None = None
    credential_provider: MqttCredentialProvider | None = field(default=None, repr=False, compare=False)
    max_outgoing_packet_size: int | None = None
    keep_alive: int = 60
    retained_topic_store: RetainedTopicStore | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.qos not in (0, 1, 2):
            raise ValueError("qos must be 0, 1 or 2")
        if self.metadata_expiry is not None and self.metadata_expiry <= 0:
            raise ValueError("metadata_expiry must be positive")
        if self.status_interval is not None and self.status_interval <= 0:
            raise ValueError("status_interval must be positive")
        if self.mqtt_version not in {"3.1.1", "5.0", "BestAvailable"}:
            raise ValueError(f"Unsupported MQTT version: {self.mqtt_version}")
        if self.max_outgoing_packet_size is not None and self.max_outgoing_packet_size <= 0:
            raise ValueError("max_outgoing_packet_size must be positive")
        if not 0 <= self.keep_alive <= 0xFFFF:
            raise ValueError("keep_alive must fit in UInt16")
        if self.max_decompressed_size <= 0:
            raise ValueError("max_decompressed_size must be positive")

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
    def from_key_value(
        cls,
        url: str,
        properties: list[KeyValuePair],
        transport_settings: BrokerConnectionTransportDataType | None = None,
    ) -> MqttSettings:
        settings: dict[str, str] = {}
        for pair in properties:
            if pair.Key.NamespaceIndex != 0:
                raise UaError("MQTT connection property QualifiedName must use NamespaceIndex 0")
            if pair.Value.Value is not None:
                settings[str(pair.Key.Name)] = str(pair.Value.Value)

        # Table 201: accept the connection- prefixed keys this implementation writes as
        # well as the literal ns=0 Name spellings for interoperability
        def get(*names: str) -> str | None:
            for name in names:
                if name in settings:
                    return settings[name]
            return None

        prefix_value = get("connection-MqttTopicPrefix", "MqttTopicPrefix")
        version_value = get("connection-MqttVersion", "MqttVersion")
        return cls(
            url=url,
            prefix=DEFAULT_PREFIX if prefix_value is None else prefix_value,
            mqtt_version="BestAvailable" if version_value is None else version_value,
            client_id=get("connection-ClientID", "ClientID"),
            connection_properties=properties,
            resource_uri=transport_settings.ResourceUri if transport_settings is not None else None,
            authentication_profile_uri=(
                transport_settings.AuthenticationProfileUri if transport_settings is not None else None
            ),
        )

    def get_address(self) -> NetworkAddressUrlDataType:
        return NetworkAddressUrlDataType("", self.url)


def qos_from_broker(qos: BrokerTransportQualityOfService | int | None, default: int) -> int:
    if qos is None:
        return default
    return _QOS_MAP.get(BrokerTransportQualityOfService(qos), default)


def _varint_width(value: int) -> int:
    width = 1
    while value >= 128:
        value >>= 7
        width += 1
    return width


def _utf8_property_size(value: str) -> int:
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise UaError("MQTT property contains invalid UTF-8") from exc
    if len(encoded) > 65535:
        raise UaError("MQTT UTF-8 property exceeds 65535 bytes")
    return 2 + len(encoded)


def mqtt_publish_packet_size(message: MqttMessage, protocol_version: MqttProtocolVersion) -> int:
    """Returns the MQTT PUBLISH packet size including fixed header and properties."""
    try:
        topic = message.topic.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise UaError("MQTT topic contains invalid UTF-8") from exc
    if not topic or len(topic) > 65535:
        raise UaError("MQTT topic length must be between 1 and 65535 bytes")
    if message.qos not in (0, 1, 2):
        raise UaError(f"Invalid MQTT publish QoS: {message.qos}")
    remaining_length = 2 + len(topic) + (2 if message.qos else 0) + len(message.payload)
    if protocol_version is MqttProtocolVersion.V50:
        properties_size = 0
        if message.message_expiry is not None:
            if not 0 <= message.message_expiry <= 0xFFFFFFFF:
                raise UaError("MQTT message expiry must fit in UInt32")
            properties_size += 5
        if message.content_type is not None:
            properties_size += 1 + _utf8_property_size(message.content_type)
        for name, value in message.user_properties.items():
            properties_size += 1 + _utf8_property_size(name) + _utf8_property_size(value)
        remaining_length += _varint_width(properties_size) + properties_size
    if remaining_length > 268435455:
        raise UaError("MQTT PUBLISH packet exceeds the protocol maximum size")
    return 1 + _varint_width(remaining_length) + remaining_length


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


def action_request_topic(
    settings: MqttSettings,
    responder_id: str,
    writer_group: str,
    group_transport: object | None = None,
) -> str:
    """Topic of action requests, a QueueName overrides the default topic (§7.3.4.7.9)"""
    if isinstance(group_transport, BrokerWriterGroupTransportDataType) and group_transport.QueueName:
        return validate_topic_name(group_transport.QueueName)
    return build_topic(settings, TYPE_ACTION_REQUEST, responder_id, writer_group)


def action_response_topic(settings: MqttSettings, responder_id: str, writer_group: str) -> str:
    """Default topic of action responses, ResponseAddress of the request overrides it"""
    return build_topic(settings, TYPE_ACTION_RESPONSE, responder_id, writer_group)


def action_metadata_topic(
    settings: MqttSettings,
    publisher_id: str,
    writer_group: str,
    writer: str,
    writer_transport: object | None = None,
) -> str:
    """Topic of action metadata, a MetaDataQueueName overrides the default topic"""
    if isinstance(writer_transport, BrokerDataSetWriterTransportDataType) and writer_transport.MetaDataQueueName:
        return validate_topic_name(writer_transport.MetaDataQueueName)
    return build_topic(settings, TYPE_ACTION_METADATA, publisher_id, writer_group, writer)


def action_responder_topic(settings: MqttSettings, publisher_id: str) -> str:
    return build_topic(settings, TYPE_ACTION_RESPONDER, publisher_id)


def reader_data_filter(settings: MqttSettings, publisher_id: str, transport: object | None) -> str:
    if isinstance(transport, BrokerDataSetReaderTransportDataType) and transport.QueueName:
        return validate_topic_filter(transport.QueueName)
    if publisher_id == "+":
        return build_topic(settings, TYPE_DATA, "_").rsplit("/", 1)[0] + "/+/#"
    return build_topic(settings, TYPE_DATA, publisher_id) + "/#"


def reader_metadata_filter(settings: MqttSettings, publisher_id: str, transport: object | None) -> str:
    if isinstance(transport, BrokerDataSetReaderTransportDataType) and transport.MetaDataQueueName:
        return validate_topic_filter(transport.MetaDataQueueName)
    if publisher_id == "+":
        return build_topic(settings, TYPE_METADATA, "_").rsplit("/", 1)[0] + "/+/#"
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
