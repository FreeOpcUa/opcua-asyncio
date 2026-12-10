"""Optional gmqtt adapter for the PubSub MQTT client protocol."""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
from typing import Any
from urllib.parse import urlsplit

from ..ua.ua_json import JsonContext, JsonEncoder, JsonEncoding
from ..ua.uaerrors import UaError
from ..ua.uatypes import Variant, VariantType
from .mqtt import MqttClient, MqttHandler, MqttMessage, MqttProtocolVersion, MqttSettings, topic_matches

logger = logging.getLogger(__name__)


class GmqttClient(MqttClient):
    """An optional MQTT 3.1.1 / MQTT 5 adapter backed by gmqtt."""

    def __init__(self) -> None:
        self._client: Any | None = None
        self._gmqtt: Any = None
        self._constants: Any = None
        self._handlers: dict[str, list[MqttHandler]] = {}
        self._subscription_futures: dict[int, asyncio.Future[int]] = {}
        self._protocol_version = MqttProtocolVersion.V50
        self._server_maximum_packet_size: int | None = None

    @property
    def protocol_version(self) -> MqttProtocolVersion:
        return self._protocol_version

    @property
    def maximum_packet_size(self) -> int | None:
        return self._server_maximum_packet_size

    async def connect(self, settings: MqttSettings, publisher_id: str, will: MqttMessage | None = None) -> None:
        try:
            self._gmqtt = importlib.import_module("gmqtt")
            self._constants = importlib.import_module("gmqtt.mqtt.constants")
        except ImportError as exc:
            raise RuntimeError("Install the optional MQTT adapter with `uv sync --extra mqtt`.") from exc

        address = urlsplit(settings.url)
        if address.scheme not in {"mqtt", "mqtts"} or address.hostname is None:
            raise ValueError(f"Unsupported MQTT URL: {settings.url}")

        if settings.mqtt_version == "3.1.1":
            version = self._constants.MQTTv311
            self._protocol_version = MqttProtocolVersion.V311
        else:
            version = self._constants.MQTTv50
            self._protocol_version = MqttProtocolVersion.V50

        will_message = None
        if will is not None:
            will_message = self._gmqtt.Message(
                will.topic,
                will.payload,
                qos=will.qos,
                retain=will.retain,
                **self._message_properties(will),
            )
        username = settings.username
        password = settings.password
        if settings.credential_provider is not None:
            credentials = await settings.credential_provider(settings.resource_uri, settings.authentication_profile_uri)
            if credentials is not None:
                username, password = credentials
        supported_profile = "http://opcfoundation.org/UA-Profile/Authentication/mqtt-username"
        if settings.authentication_profile_uri not in (None, "", supported_profile):
            raise UaError(f"Unsupported MQTT authentication profile: {settings.authentication_profile_uri}")
        if settings.authentication_profile_uri == supported_profile and username is None and password is None:
            raise UaError("The MQTT username authentication profile requires credentials")
        if settings.resource_uri and username is None and password is None:
            raise UaError("ResourceUri requires a credential provider or configured MQTT credentials")

        client = self._gmqtt.Client(
            settings.client_id or publisher_id,
            will_message=will_message,
            **self._connection_properties(settings),
        )
        if username is not None or password is not None:
            client.set_auth_credentials(username, password)
        self._client = client
        client.on_message = self._on_message
        client.on_subscribe = self._on_subscribe
        address_port = address.port or (8883 if address.scheme == "mqtts" else 1883)
        try:
            await client.connect(
                address.hostname,
                address_port,
                keepalive=settings.keep_alive,
                ssl=settings.ssl_context or address.scheme == "mqtts",
                version=version,
            )
        except BaseException:
            await client.disconnect()
            self._client = None
            raise
        negotiated_version = client._connection_state.protocol_version
        self._protocol_version = (
            MqttProtocolVersion.V311 if negotiated_version == self._constants.MQTTv311 else MqttProtocolVersion.V50
        )
        server_properties = getattr(client._connection_state, "server_properties", {}) or {}
        maximum_packet_size = server_properties.get("maximum_packet_size")
        self._server_maximum_packet_size = int(maximum_packet_size) if maximum_packet_size is not None else None

    def _connection_properties(self, settings: MqttSettings) -> dict[str, Any]:
        names = {
            "ReceiveMaximum": "receive_maximum",
            "MaximumPacketSize": "maximum_packet_size",
            "SessionExpiryInterval": "session_expiry_interval",
            "TopicAliasMaximum": "topic_alias_maximum",
            "RequestResponseInformation": "request_response_info",
            "RequestProblemInformation": "request_problem_info",
        }
        properties: dict[str, Any] = {}
        user_properties: list[tuple[str, str]] = []
        for pair in settings.connection_properties:
            name = str(pair.Key.Name).removeprefix("connection-")
            if name in {"MqttVersion", "MqttTopicPrefix", "ClientID"}:
                continue
            value = pair.Value.Value
            if name in names:
                properties[names[name]] = value
            else:
                user_properties.append((name, self._encode_user_property(pair.Value)))
        if user_properties:
            properties["user_property"] = user_properties
        return properties

    def _message_properties(self, message: MqttMessage) -> dict[str, Any]:
        if self._protocol_version is MqttProtocolVersion.V311:
            return {}
        properties: dict[str, Any] = {}
        if message.content_type is not None:
            properties["content_type"] = message.content_type
        if message.user_properties:
            properties["user_property"] = list(message.user_properties.items())
        if message.message_expiry is not None:
            properties["message_expiry_interval"] = message.message_expiry
        return properties

    @staticmethod
    def _encode_user_property(value: Variant) -> str:
        if value.VariantType is VariantType.String:
            return str(value.Value)
        encoded = JsonEncoder(JsonContext(JsonEncoding.VERBOSE)).encode_variant(value)
        return json.dumps(encoded, separators=(",", ":"), ensure_ascii=False)

    @staticmethod
    def _first_property(properties: dict[str, Any], name: str) -> Any:
        value = properties.get(name)
        if isinstance(value, list):
            return value[0] if value else None
        return value

    async def _on_message(self, _client: Any, topic: str, payload: bytes, qos: int, properties: dict[str, Any]) -> int:
        properties = properties or {}
        received = MqttMessage(
            topic=topic,
            payload=bytes(payload),
            qos=qos,
            retain=bool(properties.get("retain", False)),
            content_type=self._first_property(properties, "content_type"),
            user_properties=dict(properties.get("user_property", [])),
            message_expiry=self._first_property(properties, "message_expiry_interval"),
        )
        for topic_filter, handlers in list(self._handlers.items()):
            if topic_matches(topic_filter, topic):
                for handler in handlers:
                    try:
                        await handler(received)
                    except Exception:
                        logger.exception("MQTT message handler failed for topic %s", topic)
                        return 128
        return 0

    def _on_subscribe(self, _client: Any, message_id: int, qos: tuple[int, ...], _properties: dict[str, Any]) -> None:
        future = self._subscription_futures.pop(message_id, None)
        if future is None or future.done():
            return
        granted_qos = qos[0] if qos else 128
        if granted_qos > 2:
            future.set_exception(ConnectionError(f"MQTT SUBSCRIBE rejected with reason code {granted_qos}"))
        else:
            future.set_result(granted_qos)

    async def disconnect(self) -> None:
        client = self._client
        self._client = None
        self._server_maximum_packet_size = None
        if client is not None:
            await client.disconnect()
        self._subscription_futures.clear()
        self._handlers.clear()

    async def publish(self, message: MqttMessage) -> None:
        if self._client is None:
            raise ConnectionError("MQTT client is not connected")
        outgoing = self._gmqtt.Message(
            message.topic,
            message.payload,
            qos=message.qos,
            retain=message.retain,
            **self._message_properties(message),
        )
        self._client.publish(outgoing)

    async def subscribe(self, topic: str, qos: int, handler: MqttHandler) -> int:
        if self._client is None:
            raise ConnectionError("MQTT client is not connected")
        future = asyncio.get_running_loop().create_future()
        self._handlers.setdefault(topic, []).append(handler)
        message_id = self._client.subscribe(topic, qos=qos)
        self._subscription_futures[message_id] = future
        try:
            return await asyncio.wait_for(future, timeout=20)
        except BaseException:
            self._subscription_futures.pop(message_id, None)
            handlers = self._handlers.get(topic, [])
            if handler in handlers:
                handlers.remove(handler)
            if not handlers:
                self._handlers.pop(topic, None)
            raise

    async def unsubscribe(self, topic: str) -> None:
        if self._client is None:
            return
        self._client.unsubscribe(topic)
        self._handlers.pop(topic, None)
