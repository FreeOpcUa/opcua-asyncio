"""
Example showing the complete PubSub JSON messages (OPC 10000-14, 7.2.5) on the wire.
Two DataSetWriters in one WriterGroup publish different DataSets:
- "Machine": VerboseEncoding, fields as DataValue (status and timestamps), key frames and delta frames
- "Environment": CompactEncoding, fields as Variant
Every MQTT message (topic, QoS, RETAIN, user properties) and its JSON payload is printed by the broker.
The MQTT client is injected, no MQTT library is a dependency of asyncua.
"""

import asyncio
import json
from datetime import UTC, datetime

from asyncua import pubsub, ua
from asyncua.pubsub.dataset import PubSubDataSourceDict
from asyncua.pubsub.mqtt import (
    MqttConnectionOptions,
    MqttHandler,
    MqttMessage,
    MqttProtocolVersion,
    MqttSettings,
    topic_matches,
)
from asyncua.ua.ua_json import JsonEncoding


class PrintingBroker:
    def __init__(self) -> None:
        self.subscriptions: list[tuple[str, MqttHandler]] = []
        self.retained: dict[str, MqttMessage] = {}

    def show(self, message: MqttMessage) -> None:
        print(f"--- {message.topic}  qos={message.qos} retain={message.retain} {message.user_properties}")
        if message.payload:
            print(json.dumps(json.loads(message.payload), indent=2))


class InMemoryMqttClient:
    protocol_version = MqttProtocolVersion.V50

    def __init__(self, broker: PrintingBroker, show: bool = False) -> None:
        self.broker = broker
        self.show = show

    async def connect(self, options: MqttConnectionOptions, will: MqttMessage | None = None) -> None:
        self.protocol_version = options.protocol_version

    async def disconnect(self) -> None:
        pass

    async def publish(self, message: MqttMessage) -> None:
        if self.show:
            self.broker.show(message)
        if message.retain:
            if message.payload:
                self.broker.retained[message.topic] = message
            else:
                self.broker.retained.pop(message.topic, None)
        for topic_filter, handler in list(self.broker.subscriptions):
            if topic_matches(topic_filter, message.topic):
                await handler(message)

    async def subscribe(self, topic: str, qos: int, handler: MqttHandler) -> int:
        self.broker.subscriptions.append((topic, handler))
        for retained in list(self.broker.retained.values()):
            if topic_matches(topic, retained.topic):
                await handler(retained)
        return qos

    async def unsubscribe(self, topic: str) -> None:
        self.broker.subscriptions = [s for s in self.broker.subscriptions if s[0] != topic]


class Sink:
    def __init__(self, name: str) -> None:
        self.name = name

    async def on_dataset_received(self, meta: pubsub.DataSetMeta, fields: list[pubsub.DataSetValue]) -> None:
        values = []
        for field in fields:
            variant = field.Value.Value
            value = None if variant is None else variant.Value
            values.append(f"{field.Name}={value!r}")
        print(f"subscriber {self.name}: {{{', '.join(values)}}}")

    async def on_state_change(self, meta: pubsub.DataSetMeta, state: ua.PubSubState) -> None:
        pass


def machine_dataset() -> pubsub.PublishedDataSet:
    meta = pubsub.DataSetMeta.Create("Machine")
    meta.add_scalar("Running", ua.VariantType.Boolean)
    meta.add_scalar("Speed", ua.VariantType.Double)
    meta.add_scalar("Operator", ua.VariantType.String)
    meta.add_array("Temperatures", ua.VariantType.Float)
    return pubsub.PublishedDataSet.Create("Machine", meta)


def environment_dataset() -> pubsub.PublishedDataSet:
    meta = pubsub.DataSetMeta.Create("Environment")
    meta.add_scalar("Humidity", ua.VariantType.UInt16)
    meta.add_scalar("Counter", ua.VariantType.UInt64)
    return pubsub.PublishedDataSet.Create("Environment", meta)


def machine_values(speed: float, now: datetime) -> dict[str, ua.DataValue]:
    return {
        "Running": ua.DataValue(ua.Variant(True, ua.VariantType.Boolean), SourceTimestamp=now),
        "Speed": ua.DataValue(ua.Variant(speed, ua.VariantType.Double), SourceTimestamp=now),
        "Operator": ua.DataValue(
            ua.Variant("Ada", ua.VariantType.String), ua.StatusCode(ua.StatusCodes.UncertainLastUsableValue), now
        ),
        "Temperatures": ua.DataValue(ua.Variant([21.5, 22.0, 22.5], ua.VariantType.Float), SourceTimestamp=now),
    }


async def main() -> None:
    broker = PrintingBroker()
    machine = machine_dataset()
    environment = environment_dataset()
    writers = pubsub.WriterGroup.new_json(
        "Line1",
        ua.UInt16(1),
        publishing_interval=500,
        writer=[
            pubsub.DataSetWriter.new_json(
                "MachineWriter",
                "Machine",
                ua.UInt16(10),
                encoding=JsonEncoding.VERBOSE,
                datavalue=True,
                key_frame_count=3,
            ),
            pubsub.DataSetWriter.new_json("EnvironmentWriter", "Environment", ua.UInt16(20)),
        ],
        header_layout_uri="http://opcfoundation.org/UA/PubSub-Layouts/JSON-NetworkMessage",
    )
    settings = MqttSettings(prefix="factory", qos=1, announce_connection=True)
    publisher = pubsub.PubSubConnection.mqtt_json(
        "Publisher", "Plant42", InMemoryMqttClient(broker, show=True), settings, writer_groups=[writers]
    )
    readers = [
        pubsub.DataSetReader.new_json(
            ua.Variant("Plant42", ua.VariantType.String),
            ua.UInt16(writer_id),
            meta=pubsub.DataSetMeta(ua.DataSetMetaDataType(Name=name)),
            subscribed=Sink(name),
        )
        for writer_id, name in ((10, "Machine"), (20, "Environment"))
    ]
    subscriber = pubsub.PubSubConnection.mqtt_json(
        "Subscriber",
        "Dashboard",
        InMemoryMqttClient(broker),
        settings,
        reader_groups=[pubsub.ReaderGroup.new(name="ReaderGroup1", reader=readers, enable=True)],
    )
    ps_pub = pubsub.PubSub()
    await ps_pub.add_connection(publisher)
    await ps_pub.add_published_dataset(machine)
    await ps_pub.add_published_dataset(environment)
    ps_sub = pubsub.PubSub()
    await ps_sub.add_connection(subscriber)
    machine_source = machine.get_source()
    environment_source = environment.get_source()
    if not isinstance(machine_source, PubSubDataSourceDict) or not isinstance(environment_source, PubSubDataSourceDict):
        raise TypeError("The in-memory example requires dictionary DataSet sources")

    def update(i: int) -> None:
        machine_source.datasources.setdefault("Machine", {}).update(
            machine_values(1200.0 + 10 * (i // 2), datetime.now(UTC))
        )
        environment_source.datasources.setdefault("Environment", {}).update(
            {
                "Humidity": ua.DataValue(ua.Variant(ua.UInt16(40 + i), ua.VariantType.UInt16)),
                "Counter": ua.DataValue(ua.Variant(ua.UInt64(10**12 + i), ua.VariantType.UInt64)),
            }
        )

    update(0)
    async with ps_sub, ps_pub:
        for i in range(1, 5):
            await asyncio.sleep(0.5)
            update(i)


if __name__ == "__main__":
    asyncio.run(main())
