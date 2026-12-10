"""Publish server events as OPC UA JSON DataSetMessages over MQTT."""

from __future__ import annotations

import asyncio
import os
import uuid

from asyncua import Server, pubsub, ua


async def main() -> None:
    server = Server()
    await server.init()
    server.set_endpoint("opc.tcp://127.0.0.1:4840/event-publisher/")
    publisher_id = f"events-{uuid.uuid4().hex[:12]}"
    settings = pubsub.MqttSettings(
        url=os.getenv("ASYNCUA_MQTT_URL", "mqtt://localhost:1883"),
        prefix="asyncua/examples/events",
        mqtt_version=os.getenv("ASYNCUA_MQTT_VERSION", "BestAvailable"),
        username=os.getenv("ASYNCUA_MQTT_USERNAME"),
        password=os.getenv("ASYNCUA_MQTT_PASSWORD"),
        client_id=publisher_id,
        qos=1,
        announce_connection=True,
    )
    event_filter = await server.get_default_event_filter([ua.NodeIds.BaseEventType])
    dataset = pubsub.PublishedEvents.CreateEvents(
        "ServerEvents",
        server,
        ua.NodeIds.Server,
        event_filter.SelectClauses,
        event_filter.WhereClause,
    )
    writer_group = pubsub.WriterGroup.new_json(
        "EventWriterGroup",
        ua.UInt16(1),
        publishing_interval=100,
        writer=[pubsub.DataSetWriter.new_json("EventWriter", "ServerEvents", ua.UInt16(1))],
    )
    connection = pubsub.PubSubConnection.mqtt_json(
        "MQTT Event Publisher",
        publisher_id,
        pubsub.GmqttClient(),
        settings,
        writer_groups=[writer_group],
    )
    publisher = await server.get_pubsub()
    event_generator = await server.get_event_generator(
        ua.NodeIds.BaseEventType,
        emitting_node=ua.NodeIds.Server,
    )

    async with server:
        await publisher.add_published_dataset(dataset)
        await publisher.add_connection(connection)
        try:
            await publisher.start()
            print(f"Publishing event DataSet on {settings.url}")
            index = 0
            while True:
                event_generator.event.Message = ua.LocalizedText(f"Example event {index}")
                event_generator.event.Severity = ua.UInt16(100 + index % 100)
                await event_generator.trigger(message=f"Example event {index}")
                index += 1
                await asyncio.sleep(1)
        finally:
            await publisher.stop()


if __name__ == "__main__":
    asyncio.run(main())
