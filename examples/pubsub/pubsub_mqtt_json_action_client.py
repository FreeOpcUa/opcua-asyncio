"""Call the `Multiply` method of server-pubsub-mqtt-json-action-method.py as an MQTT Action requestor.

Start a broker on localhost:1883 and the server example first. This client needs no OPC UA connection:
it only exchanges PubSub JSON Action messages over MQTT. Install the adapter with `uv sync --extra mqtt`.
"""

from __future__ import annotations

import asyncio
import uuid

from asyncua import pubsub, ua
from asyncua.pubsub.json_message import JsonActionMetaDataMsg, JsonActionRequestMsg

RESPONDER_ID = "asyncua-action-server"
WRITER_GROUP_NAME = "Actions"


def int32_field(name: str) -> ua.FieldMetaData:
    return ua.FieldMetaData(
        Name=name,
        BuiltInType=int(ua.VariantType.Int32),
        DataType=ua.NodeId(ua.ObjectIds.Int32),
        ValueRank=-1,
    )


async def main() -> None:
    requestor_id = f"pubsub-mqtt-json-action-client-py"
    settings = pubsub.MqttSettings(
        url="mqtt://127.0.0.1:1883",
        prefix="asyncua/examples/action-method",
        mqtt_version="5.0",
        qos=1,
    )
    # The requestor must know the Action metadata published by the responder.
    config_version = ua.ConfigurationVersionDataType(MajorVersion=1, MinorVersion=1)
    metadata = JsonActionMetaDataMsg(
        PublisherId=RESPONDER_ID,
        DataSetWriterId=2,
        DataSetWriterName="MultiplyActionWriter",
        ActionTargets=[ua.ActionTargetDataType(ActionTargetId=1, Name="Multiply")],
        Request=ua.DataSetMetaDataType(
            Name="Multiply",
            Fields=[int32_field("Value"), int32_field("Factor")],
            ConfigurationVersion=config_version,
        ),
        Response=ua.DataSetMetaDataType(
            Name="Multiply",
            Fields=[int32_field("Result")],
            ConfigurationVersion=config_version,
        ),
    )
    content_mask = (
        ua.JsonDataSetMessageContentMask.FieldEncoding1
        | ua.JsonDataSetMessageContentMask.FieldEncoding2
        | ua.JsonDataSetMessageContentMask.MetaDataVersion
        | ua.JsonDataSetMessageContentMask.Timestamp
        | ua.JsonDataSetMessageContentMask.MessageType
    )

    transport = pubsub.MqttJsonTransport(pubsub.GmqttClient(), settings, requestor_id)
    requestor = pubsub.MqttActionRequestor(transport, requestor_id, metadata, content_mask)
    await transport.start()
    try:
        for value, factor in ((3, 7), (6, 7), (-2, 21)):
            response = await requestor.request(
                RESPONDER_ID,
                WRITER_GROUP_NAME,
                JsonActionRequestMsg(
                    DataSetWriterId=2,
                    ActionTargetId=1,
                    RequestId=0,
                    ActionState=ua.ActionState.Executing,
                    Payload={
                        "Value": ua.Variant(value, ua.VariantType.Int32),
                        "Factor": ua.Variant(factor, ua.VariantType.Int32),
                    },
                ),
                timeout=5,
            )
            print(f"Multiply({value}, {factor}) -> {response.Payload['Result'].Value} (status {response.Status})")
    finally:
        await transport.stop()


if __name__ == "__main__":
    asyncio.run(main())
