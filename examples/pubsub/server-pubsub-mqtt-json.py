"""Publish OPC UA built-in signals and ExtensionObjects as PubSub JSON through test.mosquitto.org.

Install the optional MQTT adapter with `uv sync --extra mqtt`. The core package has no MQTT dependency.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

from asyncua import Server, new_struct, new_struct_field, pubsub, ua
from asyncua.pubsub.mqtt import MqttSettings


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
        url="mqtt://127.0.0.1:1883",
        prefix="asyncua/examples",
        mqtt_version="5.0",
        client_id=publisher_id,
        qos=1,
        announce_connection=True,
    )
    dataset_name = "ExampleSignals"
    event_dataset_name = "ExampleEvents"
    event_filter = await server.get_default_event_filter([ua.NodeIds.BaseEventType])
    events_dataset = pubsub.PublishedEvents.CreateEvents(
        event_dataset_name,
        server,
        ua.NodeIds.Server,
        event_filter.SelectClauses,
        event_filter.WhereClause,
    )
    writer_group = pubsub.WriterGroup.new_json(
        "ExampleWriterGroup",
        ua.UInt16(1),
        publishing_interval=1000,
        writer=[
            pubsub.DataSetWriter.new_json("SignalsWriter", dataset_name, ua.UInt16(1)),
            pubsub.DataSetWriter.new_json("EventsWriter", event_dataset_name, ua.UInt16(2)),
        ],
    )
    connection = pubsub.PubSubConnection.mqtt_json(
        "Mosquitto JSON Publisher",
        publisher_id,
        pubsub.GmqttClient(),
        settings,
        writer_groups=[writer_group],
    )
    pubsub_server = await server.get_pubsub()

    async with server:
        dataset = await pubsub.PublishedDataItems.Create(dataset_name, server, target_variables)
        await pubsub_server.add_published_dataset(dataset)
        await pubsub_server.add_published_dataset(events_dataset)
        await pubsub_server.add_connection(connection)
        event_generator = await server.get_event_generator()
        try:
            await pubsub_server.start()
            print(f"OPC UA endpoint: {server.endpoint}")
            print(f"MQTT broker: {settings.url}")
            print(f"MQTT data topic: {settings.prefix}/json/data/{publisher_id}/ExampleWriterGroup")
            print(f"Published {len(target_variables)} fields in dataset {dataset_name!r}")
            print(f"Publishing Server events from ua:Server in DataSet {event_dataset_name!r}")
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
                event_generator.event.Message = ua.LocalizedText(f"PubSub JSON example event {value}")
                event_generator.event.Severity = ua.UInt16(100 + value % 100)
                await event_generator.trigger(message=f"PubSub JSON example event {value}")
                value += 1
                await asyncio.sleep(1)
        finally:
            await pubsub_server.stop()


if __name__ == "__main__":
    asyncio.run(main())
