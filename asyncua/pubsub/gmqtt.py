"""Optional gmqtt adapter for the PubSub MQTT client protocol."""

from __future__ import annotations

import asyncio
import importlib
import logging
from typing import Any
from urllib.parse import urlsplit

from .mqtt import MqttClient, MqttConnectionOptions, MqttHandler, MqttMessage, MqttProtocolVersion, topic_matches

logger = logging.getLogger(__name__)


class GmqttClient(MqttClient):
    """An optional MQTT 3.1.1 / MQTT 5 adapter backed by gmqtt."""

    def __init__(self) -> None:
        self._client: Any | None = None
        self._gmqtt: Any = None
        self._constants: Any = None
        self._handlers: dict[str, list[MqttHandler]] = {}
        self._subscription_qos: dict[str, int] = {}
        self._subscription_futures: dict[int, asyncio.Future[int]] = {}
        self._reconnect_subscriptions: dict[int, str] = {}
        self._resubscribe_task: asyncio.Task[None] | None = None
        self._connected_once = False
        self._protocol_version = MqttProtocolVersion.V50
        self._server_maximum_packet_size: int | None = None

    @property
    def protocol_version(self) -> MqttProtocolVersion:
        return self._protocol_version

    @property
    def maximum_packet_size(self) -> int | None:
        return self._server_maximum_packet_size

    async def connect(self, options: MqttConnectionOptions, will: MqttMessage | None = None) -> None:
        try:
            self._gmqtt = importlib.import_module("gmqtt")
            self._constants = importlib.import_module("gmqtt.mqtt.constants")
        except ImportError as exc:
            raise RuntimeError("Install the optional MQTT adapter with `uv sync --extra mqtt`.") from exc

        address = urlsplit(options.url)
        if address.scheme not in {"mqtt", "mqtts"} or address.hostname is None:
            raise ValueError(f"Unsupported MQTT URL: {options.url}")

        if options.protocol_version is MqttProtocolVersion.V311:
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
        client = self._gmqtt.Client(
            options.client_id,
            will_message=will_message,
            **options.properties,
        )
        if options.username is not None or options.password is not None:
            client.set_auth_credentials(options.username, options.password)
        self._client = client
        client.on_message = self._on_message
        client.on_subscribe = self._on_subscribe
        client.on_connect = self._on_connect
        address_port = address.port or (8883 if address.scheme == "mqtts" else 1883)
        try:
            await client.connect(
                address.hostname,
                address_port,
                keepalive=options.keep_alive,
                ssl=options.ssl_context,
                version=version,
            )
        except BaseException:
            await client.disconnect()
            self._client = None
            raise
        self._connected_once = True
        negotiated_version = client._connection_state.protocol_version
        self._protocol_version = (
            MqttProtocolVersion.V311 if negotiated_version == self._constants.MQTTv311 else MqttProtocolVersion.V50
        )
        server_properties = getattr(client._connection_state, "server_properties", {}) or {}
        maximum_packet_size = server_properties.get("maximum_packet_size")
        self._server_maximum_packet_size = int(maximum_packet_size) if maximum_packet_size is not None else None

    def _on_connect(self, _client: Any, _flags: Any, reason_code: int, _properties: Any) -> None:
        if reason_code != 0:
            return
        if self._connected_once and (self._resubscribe_task is None or self._resubscribe_task.done()):
            self._resubscribe_task = asyncio.create_task(self._resubscribe())

    async def _resubscribe(self) -> None:
        client = self._client
        if client is None:
            return
        for topic, qos in self._subscription_qos.items():
            try:
                message_id = client.subscribe(topic, qos=qos)
            except Exception:
                logger.exception("Cannot resubscribe to MQTT topic %s", topic)
            else:
                self._reconnect_subscriptions[message_id] = topic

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
        failed = False
        for topic_filter, handlers in list(self._handlers.items()):
            if topic_matches(topic_filter, topic):
                for handler in handlers:
                    try:
                        await handler(received)
                    except Exception:
                        logger.exception("MQTT message handler failed for topic %s", topic)
                        failed = True
        return 128 if failed else 0

    def _on_subscribe(self, _client: Any, message_id: int, qos: tuple[int, ...], _properties: dict[str, Any]) -> None:
        future = self._subscription_futures.pop(message_id, None)
        if future is None:
            topic = self._reconnect_subscriptions.pop(message_id, None)
            granted_qos = qos[0] if qos else 128
            if topic is not None and granted_qos > 2:
                logger.error("MQTT broker rejected resubscription to %s with reason code %s", topic, granted_qos)
            return
        if future.done():
            return
        granted_qos = qos[0] if qos else 128
        if granted_qos > 2:
            future.set_exception(ConnectionError(f"MQTT SUBSCRIBE rejected with reason code {granted_qos}"))
        else:
            future.set_result(granted_qos)

    async def disconnect(self) -> None:
        client = self._client
        self._client = None
        self._connected_once = False
        self._server_maximum_packet_size = None
        task = self._resubscribe_task
        self._resubscribe_task = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if client is not None:
            await client.disconnect()
        self._subscription_futures.clear()
        self._reconnect_subscriptions.clear()
        self._handlers.clear()
        self._subscription_qos.clear()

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
        self._subscription_qos[topic] = max(qos, self._subscription_qos.get(topic, 0))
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
                self._subscription_qos.pop(topic, None)
            raise

    async def unsubscribe(self, topic: str) -> None:
        if self._client is None:
            return
        self._client.unsubscribe(topic)
        self._handlers.pop(topic, None)
        self._subscription_qos.pop(topic, None)
