"""Expose an OPC UA server method as a PubSub Action over MQTT JSON.

The Action responder callback maps each MQTT Action request to a call of the OPC UA method `Multiply`
on this server and returns the method result as the Action response. Use
`pubsub_mqtt_json_action_client.py` as the MQTT requestor.

Install the optional MQTT adapter with `uv sync --extra mqtt` and start a broker on localhost:1883.
"""

from __future__ import annotations

import asyncio

from asyncua import Server, pubsub, ua, uamethod
from asyncua.pubsub.json_message import (
    JsonActionMetaDataMsg,
    JsonActionNetworkMsg,
    JsonActionRequestMsg,
    JsonActionResponseMsg,
)


@uamethod
def multiply(parent: ua.NodeId, value: int, factor: int) -> int:
    return value * factor


def int32_argument(name: str) -> ua.Argument:
    argument = ua.Argument()
    argument.Name = name
    argument.DataType = ua.NodeId(ua.ObjectIds.Int32)
    argument.ValueRank = -1
    argument.ArrayDimensions = []
    return argument


def int32_field(name: str) -> ua.FieldMetaData:
    return ua.FieldMetaData(
        Name=name,
        BuiltInType=int(ua.VariantType.Int32),
        DataType=ua.NodeId(ua.ObjectIds.Int32),
        ValueRank=-1,
    )


async def main() -> None:
    server = Server()
    await server.init()
    server.set_endpoint("opc.tcp://0.0.0.0:4840/freeopcua/mqtt-json-action-server/")
    namespace = await server.register_namespace("urn:freeopcua:examples:pubsub:mqtt-json-action")
    folder = await server.nodes.objects.add_folder(namespace, "ActionDemo")
    method = await folder.add_method(
        namespace,
        "Multiply",
        multiply,
        [int32_argument("Value"), int32_argument("Factor")],
        [int32_argument("Result")],
    )

    responder_id = "asyncua-action-server"
    writer_group_name = "Actions"
    settings = pubsub.MqttSettings(
        url="mqtt://127.0.0.1:1883",
        prefix="asyncua/examples/action-method",
        mqtt_version="5.0",
        qos=1,
    )

    # Action metadata mirrors the method's input and output arguments.
    config_version = ua.ConfigurationVersionDataType(MajorVersion=1, MinorVersion=1)
    request_fields = ua.DataSetMetaDataType(
        Name="Multiply",
        Fields=[int32_field("Value"), int32_field("Factor")],
        ConfigurationVersion=config_version,
    )
    response_fields = ua.DataSetMetaDataType(
        Name="Multiply",
        Fields=[int32_field("Result")],
        ConfigurationVersion=config_version,
    )
    metadata = JsonActionMetaDataMsg(
        PublisherId=responder_id,
        DataSetWriterId=2,
        DataSetWriterName="MultiplyActionWriter",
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

    async def call_server_method(
        _network: JsonActionNetworkMsg,
        request: JsonActionRequestMsg,
    ) -> JsonActionResponseMsg:
        arguments = [request.Payload[name].Value for name in ("Value", "Factor")]
        try:
            (result,) = await folder.call_method(method.nodeid, *arguments)
            status = ua.StatusCode()
            payload = {"Result": ua.Variant(result, ua.VariantType.Int32)}
        except ua.UaStatusCodeError as exc:
            status = ua.StatusCode(exc.code)
            payload = {}
        return JsonActionResponseMsg(
            DataSetWriterId=2,
            ActionTargetId=request.ActionTargetId,
            RequestId=request.RequestId,
            ActionState=ua.ActionState.Done,
            Payload=payload,
            Status=status,
        )

    responder_transport = pubsub.MqttJsonTransport(pubsub.GmqttClient(), settings, responder_id)
    responder = pubsub.MqttActionResponder(
        responder_transport, responder_id, writer_group_name, metadata, call_server_method, content_mask
    )

    async with server:
        await responder_transport.start()
        try:
            await responder.start()
            print(f"OPC UA endpoint: {server.endpoint}")
            print(f"Serving Action requests as responder {responder_id!r} below {settings.prefix}")
            print("Run pubsub_mqtt_json_action_client.py to call the Multiply method over MQTT")
            await asyncio.Event().wait()
        finally:
            await responder.stop()
            await responder_transport.stop()


if __name__ == "__main__":
    asyncio.run(main())
