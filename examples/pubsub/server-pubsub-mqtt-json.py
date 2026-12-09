"""Publish OPC UA built-in signals and ExtensionObjects as PubSub JSON through test.mosquitto.org.

Install the optional MQTT adapter with `uv sync --extra mqtt`. The core package has no MQTT dependency.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from asyncua import Server, new_struct, new_struct_field, pubsub, ua
from asyncua.pubsub.mqtt import (
    MqttClient,
    MqttHandler,
    MqttMessage,
    MqttProtocolVersion,
    MqttSettings,
    topic_matches,
)
from asyncua.ua.ua_json import JsonContext, JsonEncoder, JsonEncoding

logger = logging.getLogger(__name__)


class GmqttClient(MqttClient):
    def __init__(self) -> None:
        self._client: Any | None = None
        self._gmqtt: Any = None
        self._constants: Any = None
        self._handlers: dict[str, list[MqttHandler]] = {}
        self._subscription_futures: dict[int, asyncio.Future[int]] = {}
        self._protocol_version = MqttProtocolVersion.V50

    @property
    def protocol_version(self) -> MqttProtocolVersion:
        return self._protocol_version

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
        client = self._gmqtt.Client(
            settings.client_id or publisher_id,
            will_message=will_message,
            **self._connection_properties(settings),
        )
        self._client = client
        client.on_message = self._on_message
        client.on_subscribe = self._on_subscribe
        address_port = address.port or (8883 if address.scheme == "mqtts" else 1883)
        try:
            await client.connect(
                address.hostname,
                address_port,
                keepalive=60,
                ssl=address.scheme == "mqtts",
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
    def _encode_user_property(value: ua.Variant) -> str:
        if value.VariantType is ua.VariantType.String:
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


async def main() -> None:
    server = Server()
    await server.init()
    server.set_endpoint("opc.tcp://0.0.0.0:4840/freeopcua/mqtt-json-server/")
    namespace_uri = "urn:freeopcua:examples:pubsub:mqtt-json"
    namespace = await server.register_namespace(namespace_uri)
    folder = await server.nodes.objects.add_folder(namespace, "MqttJsonDemo")

    # Add a custom structure to the server's DataTypeDefinition model, then load
    # it into asyncua so the JSON encoder knows its fields and DataType NodeId.
    sensor_type, _ = await new_struct(
        server,
        namespace,
        "SensorReading",
        [
            new_struct_field("SensorId", ua.NodeIds.String),
            new_struct_field("Temperature", ua.NodeIds.Double),
            new_struct_field("IsAlarm", ua.NodeIds.Boolean),
            new_struct_field("Samples", ua.NodeIds.Float, array=True),
        ],
    )
    await server.load_data_type_definitions()
    sensor_reading_type = ua.get_type(sensor_type.nodeid)
    sensor_reading = sensor_reading_type(
        SensorId="sensor-01",
        Temperature=21.5,
        IsAlarm=False,
        Samples=[ua.Float(21.3), ua.Float(21.4), ua.Float(21.5)],
    )
    sensor_reading_2 = sensor_reading_type(
        SensorId="sensor-02",
        Temperature=22.1,
        IsAlarm=False,
        Samples=[ua.Float(21.9), ua.Float(22.0), ua.Float(22.1)],
    )

    signals: dict[str, Any] = {}
    target_variables: list[pubsub.TargetVariable] = []

    async def add_signal(
        name: str,
        value: Any,
        variant_type: ua.VariantType,
        datatype: ua.NodeId | None = None,
        array: bool = False,
    ) -> None:
        signal_datatype = datatype or ua.NodeId(int(variant_type))
        if variant_type is ua.VariantType.Variant:
            # add_variable() calls Variant.from_python(), which intentionally rejects
            # an already-constructed Variant. A Variant-valued signal needs the
            # explicit outer Variant wrapper instead.
            node = await folder.add_variable_with_id(
                ua.NodeId(name, namespace),
                ua.QualifiedName(name, namespace),
                ua.Variant(value, variant_type),
                datatype=signal_datatype,
            )
        else:
            node = await folder.add_variable(
                namespace,
                name,
                value,
                varianttype=variant_type,
                datatype=signal_datatype,
            )
        await node.set_writable()
        signals[name] = node
        target_variables.append(
            pubsub.TargetVariable(
                Name=name,
                SourceNode=node.nodeid,
                ValueRank=ua.ValueRank.OneDimension if array else ua.ValueRank.Scalar,
            )
        )

    now = datetime.now(UTC)
    builtin_signals: list[tuple[str, Any, ua.VariantType]] = [
        ("Counter", ua.UInt32(0), ua.VariantType.UInt32),
        ("Boolean", True, ua.VariantType.Boolean),
        ("SByte", ua.SByte(-8), ua.VariantType.SByte),
        ("Byte", ua.Byte(8), ua.VariantType.Byte),
        ("Int16", ua.Int16(-160), ua.VariantType.Int16),
        ("UInt16", ua.UInt16(160), ua.VariantType.UInt16),
        ("Int32", ua.Int32(-32000), ua.VariantType.Int32),
        ("UInt32", ua.UInt32(32000), ua.VariantType.UInt32),
        ("Int64", ua.Int64(-64000), ua.VariantType.Int64),
        ("UInt64", ua.UInt64(64000), ua.VariantType.UInt64),
        ("Float", ua.Float(12.5), ua.VariantType.Float),
        ("Double", ua.Double(21.5), ua.VariantType.Double),
        ("String", "hello from asyncua", ua.VariantType.String),
        ("DateTime", now, ua.VariantType.DateTime),
        ("Guid", uuid.uuid4(), ua.VariantType.Guid),
        ("ByteString", b"opc-ua-mqtt", ua.VariantType.ByteString),
        ("XmlElement", ua.XmlElement('<sample state="good"/>'), ua.VariantType.XmlElement),
        ("NodeId", ua.NodeId("SampleNode", namespace), ua.VariantType.NodeId),
        (
            "ExpandedNodeId",
            ua.ExpandedNodeId("SampleNode", NamespaceUri=namespace_uri),
            ua.VariantType.ExpandedNodeId,
        ),
        ("StatusCode", ua.StatusCode(), ua.VariantType.StatusCode),
        ("QualifiedName", ua.QualifiedName("Sample", namespace), ua.VariantType.QualifiedName),
        ("LocalizedText", ua.LocalizedText("Ready", "en"), ua.VariantType.LocalizedText),
        (
            "DataValue",
            ua.DataValue(ua.Variant(ua.Double(21.5), ua.VariantType.Double), StatusCode=ua.StatusCode()),
            ua.VariantType.DataValue,
        ),
        ("Variant", ua.Variant(ua.Int32(42), ua.VariantType.Int32), ua.VariantType.Variant),
        (
            "DiagnosticInfo",
            ua.DiagnosticInfo(AdditionalInfo="sample diagnostic"),
            ua.VariantType.DiagnosticInfo,
        ),
    ]
    for name, value, variant_type in builtin_signals:
        await add_signal(name, value, variant_type)

    # Arrays use the same field metadata as scalar values, with an explicit rank.
    for name, value, variant_type in [
        ("ByteArray", [ua.Byte(1), ua.Byte(2), ua.Byte(3)], ua.VariantType.Byte),
        ("Int16Array", [ua.Int16(-1), ua.Int16(0), ua.Int16(1)], ua.VariantType.Int16),
        ("UInt32Array", [ua.UInt32(10), ua.UInt32(20), ua.UInt32(30)], ua.VariantType.UInt32),
        ("FloatArray", [ua.Float(1.25), ua.Float(2.5), ua.Float(5.0)], ua.VariantType.Float),
        ("DoubleArray", [ua.Double(1.1), ua.Double(2.2), ua.Double(3.3)], ua.VariantType.Double),
        ("StringArray", ["north", "east", "south", "west"], ua.VariantType.String),
    ]:
        await add_signal(name, value, variant_type, array=True)

    # Standard ExtensionObjects and a custom structure registered above.
    standard_structures = [
        ("Range", ua.Range(Low=-40.0, High=125.0), ua.Range.data_type),
        (
            "EUInformation",
            ua.EUInformation(
                NamespaceUri="http://www.opcfoundation.org/UA/units/un/cefact",
                UnitId=4408652,
                DisplayName=ua.LocalizedText("degree Celsius", "en"),
                Description=ua.LocalizedText("Temperature", "en"),
            ),
            ua.EUInformation.data_type,
        ),
        (
            "Argument",
            ua.Argument(
                Name="Temperature",
                DataType=ua.NodeIds.Double,
                ValueRank=ua.ValueRank.Scalar,
                Description=ua.LocalizedText("Measured temperature", "en"),
            ),
            ua.Argument.data_type,
        ),
    ]
    for name, value, datatype in standard_structures:
        await add_signal(name, value, ua.VariantType.ExtensionObject, datatype)

    await add_signal(
        "RangeArray",
        [ua.Range(-10.0, 10.0), ua.Range(0.0, 100.0)],
        ua.VariantType.ExtensionObject,
        ua.Range.data_type,
        array=True,
    )
    await add_signal("CustomSensorReading", sensor_reading, ua.VariantType.ExtensionObject, sensor_type.nodeid)
    await add_signal(
        "CustomSensorReadingArray",
        [sensor_reading, sensor_reading_2],
        ua.VariantType.ExtensionObject,
        sensor_type.nodeid,
        array=True,
    )

    publisher_id = f"asyncua-{uuid.uuid4().hex[:12]}"
    settings = MqttSettings(
        url="mqtt://test.mosquitto.org:1883",
        prefix="asyncua/examples",
        mqtt_version="5.0",
        client_id=publisher_id,
        qos=1,
        announce_connection=True,
    )
    dataset_name = "ExampleSignals"
    writer_group = pubsub.WriterGroup.new_json(
        "ExampleWriterGroup",
        ua.UInt16(1),
        publishing_interval=1000,
        writer=[pubsub.DataSetWriter.new_json("SignalsWriter", dataset_name, ua.UInt16(1))],
    )
    connection = pubsub.PubSubConnection.mqtt_json(
        "Mosquitto JSON Publisher",
        publisher_id,
        GmqttClient(),
        settings,
        writer_groups=[writer_group],
    )
    pubsub_server = await server.get_pubsub()

    async with server:
        dataset = await pubsub.PublishedDataItems.Create(dataset_name, server, target_variables)
        await pubsub_server.add_published_dataset(dataset)
        await pubsub_server.add_connection(connection)
        try:
            await pubsub_server.start()
            print(f"OPC UA endpoint: {server.endpoint}")
            print(f"MQTT broker: {settings.url}")
            print(f"MQTT data topic: {settings.prefix}/json/data/{publisher_id}/ExampleWriterGroup")
            print(f"Published {len(target_variables)} fields in dataset {dataset_name!r}")
            value = 0
            while True:
                await signals["Counter"].write_value(ua.UInt32(value), ua.VariantType.UInt32)
                sensor_reading.Temperature = 20.0 + (value % 100) / 10
                sensor_reading.Samples = [
                    ua.Float(sensor_reading.Temperature - 0.2),
                    ua.Float(sensor_reading.Temperature - 0.1),
                    ua.Float(sensor_reading.Temperature),
                ]
                await signals["Double"].write_value(ua.Double(sensor_reading.Temperature), ua.VariantType.Double)
                await signals["CustomSensorReading"].write_value(sensor_reading, ua.VariantType.ExtensionObject)
                value += 1
                await asyncio.sleep(1)
        finally:
            await pubsub_server.stop()


if __name__ == "__main__":
    asyncio.run(main())
