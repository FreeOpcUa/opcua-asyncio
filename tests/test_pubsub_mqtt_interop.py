import asyncio
import os
import uuid

import pytest

from asyncua import pubsub, ua
from asyncua.pubsub.json_message import JsonNetworkMsg

BROKER_URL = os.getenv("ASYNCUA_MQTT_BROKER_URL")


@pytest.mark.skipif(not BROKER_URL, reason="Set ASYNCUA_MQTT_BROKER_URL to run real-broker interoperability tests")
async def test_mqtt_json_message_roundtrip_with_real_broker() -> None:
    if BROKER_URL is None:
        pytest.skip("Set ASYNCUA_MQTT_BROKER_URL to run real-broker interoperability tests")
    publisher_id = f"asyncua-pub-{uuid.uuid4().hex}"
    subscriber_id = f"asyncua-sub-{uuid.uuid4().hex}"
    settings = pubsub.MqttSettings(
        url=BROKER_URL,
        prefix=f"asyncua/interop/{uuid.uuid4().hex}",
        mqtt_version=os.getenv("ASYNCUA_MQTT_VERSION", "BestAvailable"),
        username=os.getenv("ASYNCUA_MQTT_USERNAME"),
        password=os.getenv("ASYNCUA_MQTT_PASSWORD"),
        qos=1,
        metadata_expiry=60,
    )
    publisher = pubsub.MqttJsonTransport(pubsub.GmqttClient(), settings, publisher_id)
    subscriber = pubsub.MqttJsonTransport(pubsub.GmqttClient(), settings, subscriber_id)
    received = asyncio.Event()
    messages = []
    topic = f"{settings.prefix}/json/data/{publisher_id}/Interop"

    async def on_message(message: pubsub.MqttMessage) -> None:
        messages.append(message)
        received.set()

    try:
        await subscriber.start()
        granted_qos = await subscriber.subscribe(topic, 1, on_message)
        assert granted_qos >= 1
        await publisher.start()
        await publisher.send_json_data(
            ua.WriterGroupDataType(Name="Interop"),
            None,
            {
                "MessageId": str(uuid.uuid4()),
                "MessageType": "ua-data",
                "Messages": [
                    {
                        "DataSetWriterId": 1,
                        "MessageType": "ua-keyframe",
                        "Payload": {"Value": {"UaType": int(ua.VariantType.Int32), "Value": 42}},
                    }
                ],
            },
        )
        await asyncio.wait_for(received.wait(), timeout=10)
        decoded = subscriber.decode(messages[0])
        assert isinstance(decoded, JsonNetworkMsg)
        assert decoded.Messages[0].RawPayload == {"Value": {"UaType": int(ua.VariantType.Int32), "Value": 42}}
        assert messages[0].qos >= 1
    finally:
        await publisher.stop()
        await subscriber.stop()
