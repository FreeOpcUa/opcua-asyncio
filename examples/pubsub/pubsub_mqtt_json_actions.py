"""Exchange callback-driven OPC UA Action requests and responses over MQTT JSON."""

from __future__ import annotations

import asyncio
import os
import uuid

from asyncua import pubsub, ua
from asyncua.pubsub.json_message import (
    JsonActionMetaDataMsg,
    JsonActionNetworkMsg,
    JsonActionRequestMsg,
    JsonActionResponseMsg,
)


async def main() -> None:
    suffix = uuid.uuid4().hex[:8]
    responder_id = f"responder-{suffix}"
    requestor_id = f"requestor-{suffix}"
    settings = pubsub.MqttSettings(
        url=os.getenv("ASYNCUA_MQTT_URL", "mqtt://localhost:1883"),
        prefix="asyncua/examples/actions",
        mqtt_version=os.getenv("ASYNCUA_MQTT_VERSION", "BestAvailable"),
        username=os.getenv("ASYNCUA_MQTT_USERNAME"),
        password=os.getenv("ASYNCUA_MQTT_PASSWORD"),
        qos=1,
    )
    request_fields = ua.DataSetMetaDataType(
        Name="Multiply",
        Fields=[
            ua.FieldMetaData(
                Name="Value",
                BuiltInType=int(ua.VariantType.Int32),
                DataType=ua.NodeId(ua.ObjectIds.Int32),
                ValueRank=-1,
            )
        ],
    )
    response_fields = ua.DataSetMetaDataType(
        Name="Multiply",
        Fields=[
            ua.FieldMetaData(
                Name="Result",
                BuiltInType=int(ua.VariantType.Int32),
                DataType=ua.NodeId(ua.ObjectIds.Int32),
                ValueRank=-1,
            )
        ],
    )
    config_version = ua.ConfigurationVersionDataType(MajorVersion=1, MinorVersion=1)
    request_fields.ConfigurationVersion = config_version
    response_fields.ConfigurationVersion = config_version
    metadata = JsonActionMetaDataMsg(
        PublisherId=responder_id,
        DataSetWriterId=2,
        DataSetWriterName="ActionResponseWriter",
        ActionTargets=[ua.ActionTargetDataType(ActionTargetId=1, Name="Multiply")],
        Request=request_fields,
        Response=response_fields,
    )
    content_mask = (
        ua.JsonDataSetMessageContentMask.FieldEncoding1
        | ua.JsonDataSetMessageContentMask.FieldEncoding2
        | ua.JsonDataSetMessageContentMask.MetaDataVersion
        | ua.JsonDataSetMessageContentMask.Timestamp
        | ua.JsonDataSetMessageContentMask.MessageType
    )
    responder_transport = pubsub.MqttJsonTransport(pubsub.GmqttClient(), settings, responder_id)
    requestor_transport = pubsub.MqttJsonTransport(pubsub.GmqttClient(), settings, requestor_id)

    async def execute_action(
        _network: JsonActionNetworkMsg,
        request: JsonActionRequestMsg,
    ) -> JsonActionResponseMsg:
        value = request.Payload["Value"]
        if not isinstance(value, ua.Variant):
            raise TypeError("Action Value was not decoded as a Variant")
        return JsonActionResponseMsg(
            DataSetWriterId=2,
            ActionTargetId=request.ActionTargetId,
            RequestId=request.RequestId,
            ActionState=ua.ActionState.Done,
            Payload={"Result": ua.Variant(value.Value * 2, ua.VariantType.Int32)},
            Status=ua.StatusCode(),
        )

    responder = pubsub.MqttActionResponder(
        responder_transport,
        responder_id,
        "Actions",
        metadata,
        execute_action,
        content_mask,
    )
    requestor = pubsub.MqttActionRequestor(requestor_transport, requestor_id, metadata, content_mask)

    await responder_transport.start()
    await requestor_transport.start()
    try:
        await responder.start()
        for value in (21, 42, 63):
            response = await requestor.request(
                responder_id,
                "Actions",
                JsonActionRequestMsg(
                    DataSetWriterId=2,
                    ActionTargetId=1,
                    RequestId=0,
                    ActionState=ua.ActionState.Executing,
                    Payload={"Value": ua.Variant(value, ua.VariantType.Int32)},
                ),
                timeout=5,
            )
            print(f"Action result for {value}: {response.Payload['Result'].Value}")
    finally:
        await responder.stop()
        await requestor_transport.stop()
        await responder_transport.stop()


if __name__ == "__main__":
    asyncio.run(main())
