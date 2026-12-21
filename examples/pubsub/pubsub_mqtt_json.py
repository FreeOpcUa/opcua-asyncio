"""
Example publishing and subscribing PubSub JSON over MQTT.
No MQTT library is a dependency of asyncua: any client is injected by implementing the MqttClient protocol.
Here a tiny in-process broker is used, replace InMemoryMqttClient with an adapter for your MQTT library.
"""

import asyncio
import logging

from asyncua import pubsub, ua
from asyncua.pubsub.dataset import PubSubDataSourceDict
from asyncua.pubsub.mqtt import MqttConnectionOptions, MqttHandler, MqttMessage, MqttProtocolVersion, topic_matches


class InMemoryBroker:
    def __init__(self) -> None:
        self.subscriptions: list[tuple[str, MqttHandler]] = []
        self.retained: dict[str, MqttMessage] = {}


class InMemoryMqttClient:
    protocol_version = MqttProtocolVersion.V50

    def __init__(self, broker: InMemoryBroker) -> None:
        self.broker = broker

    async def connect(self, options: MqttConnectionOptions, will: MqttMessage | None = None) -> None:
        self.protocol_version = options.protocol_version

    async def disconnect(self) -> None:
        pass

    async def publish(self, message: MqttMessage) -> None:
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
    async def on_dataset_received(self, meta: pubsub.DataSetMeta, fields: list[pubsub.DataSetValue]) -> None:
        values = []
        for field in fields:
            variant = field.Value.Value
            values.append((field.Name, None if variant is None else variant.Value))
        print(dict(values))

    async def on_state_change(self, meta: pubsub.DataSetMeta, state: ua.PubSubState) -> None:
        pass


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    broker = InMemoryBroker()
    meta = pubsub.DataSetMeta.Create("Simple")
    meta.add_scalar("Counter", ua.VariantType.Int32)
    pds = pubsub.PublishedDataSet.Create("SimpleDataSet", meta)
    source = pds.get_source()
    if not isinstance(source, PubSubDataSourceDict):
        raise TypeError("The in-memory example requires a dictionary DataSet source")
    publisher = pubsub.PubSubConnection.mqtt_json(
        "Publisher",
        "PublisherA",
        InMemoryMqttClient(broker),
        writer_groups=[
            pubsub.WriterGroup.new_json(
                "WriterGroup1",
                ua.UInt16(1),
                publishing_interval=1000,
                writer=[pubsub.DataSetWriter.new_json("Writer1", "SimpleDataSet", ua.UInt16(1))],
            )
        ],
    )
    subscriber = pubsub.PubSubConnection.mqtt_json(
        "Subscriber",
        "SubscriberB",
        InMemoryMqttClient(broker),
        reader_groups=[
            pubsub.ReaderGroup.new(
                name="ReaderGroup1",
                reader=[
                    pubsub.DataSetReader.new_json(
                        ua.Variant("PublisherA", ua.VariantType.String),
                        ua.UInt16(1),
                        meta=pubsub.DataSetMeta(ua.DataSetMetaDataType(Name="Simple")),
                        subscribed=Sink(),
                    )
                ],
                enable=True,
            )
        ],
    )
    ps_pub = pubsub.PubSub()
    await ps_pub.add_connection(publisher)
    await ps_pub.add_published_dataset(pds)
    ps_sub = pubsub.PubSub()
    await ps_sub.add_connection(subscriber)
    async with ps_sub, ps_pub:
        for i in range(5):
            source.datasources["Simple"] = {"Counter": ua.DataValue(ua.Variant(ua.Int32(i), ua.VariantType.Int32))}
            await asyncio.sleep(1)


if __name__ == "__main__":
    asyncio.run(main())
