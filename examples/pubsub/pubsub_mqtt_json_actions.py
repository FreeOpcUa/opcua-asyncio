"""
Example exchanging callback-driven PubSub Actions over MQTT JSON.
No MQTT library is a dependency of asyncua: any client is injected by implementing the MqttClient protocol.
Here a tiny in-process broker is used, replace InMemoryMqttClient with an adapter for your MQTT library.
"""

import asyncio
import logging

from asyncua import pubsub, ua
from asyncua.pubsub.json_message import (
    JsonActionMetaDataMsg,
    JsonActionNetworkMsg,
    JsonActionRequestMsg,
    JsonActionResponseMsg,
)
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


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    broker = InMemoryBroker()
    settings = pubsub.MqttSettings(prefix="asyncua/examples/actions")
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
        PublisherId="ActionResponder",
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
    responder_transport = pubsub.MqttJsonTransport(InMemoryMqttClient(broker), settings, "ActionResponder")
    requestor_transport = pubsub.MqttJsonTransport(InMemoryMqttClient(broker), settings, "ActionRequestor")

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
        responder_transport, "ActionResponder", "Actions", metadata, execute_action, content_mask
    )
    requestor = pubsub.MqttActionRequestor(requestor_transport, "ActionRequestor", metadata, content_mask)

    await responder_transport.start()
    await requestor_transport.start()
    try:
        await responder.start()
        for value in (21, 42, 63):
            response = await requestor.request(
                "ActionResponder",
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
