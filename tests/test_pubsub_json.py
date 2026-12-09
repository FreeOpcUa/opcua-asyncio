import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest

from asyncua import pubsub, ua
from asyncua.pubsub.json_message import (
    DATASET_KEYFRAME,
    JsonConnectionMsg,
    JsonDataSetMsg,
    JsonMetaDataMsg,
    JsonNetworkMsg,
    decode_message,
    encode_metadata_message,
    encode_network_message,
    to_bytes,
)
from asyncua.pubsub.mqtt import (
    MqttClient,
    MqttHandler,
    MqttMessage,
    MqttProtocolVersion,
    MqttSettings,
    build_topic,
    topic_matches,
    validate_topic_filter,
)
from asyncua.ua.ua_json import JsonContext, JsonDecoder, JsonEncoder, JsonEncoding
from asyncua.ua.uaerrors import UaError

NW = ua.JsonNetworkMessageContentMask
DS = ua.JsonDataSetMessageContentMask


class FakeBroker:
    def __init__(self) -> None:
        self.subscriptions: list[tuple[str, MqttHandler]] = []
        self.retained: dict[str, MqttMessage] = {}
        self.published: list[MqttMessage] = []

    async def deliver(self, message: MqttMessage) -> None:
        self.published.append(message)
        if message.retain:
            if message.payload:
                self.retained[message.topic] = message
            else:
                self.retained.pop(message.topic, None)
        for topic_filter, handler in list(self.subscriptions):
            if topic_matches(topic_filter, message.topic):
                await handler(message)


class FakeMqttClient:
    def __init__(
        self,
        broker: FakeBroker,
        protocol_version: MqttProtocolVersion = MqttProtocolVersion.V50,
        maximum_qos: int = 2,
    ) -> None:
        self.broker = broker
        self.protocol_version = protocol_version
        self.maximum_qos = maximum_qos
        self.requested_qos: list[int] = []
        self.will: MqttMessage | None = None
        self.connected = False
        self.own: list[tuple[str, MqttHandler]] = []

    async def connect(self, settings: MqttSettings, publisher_id: str, will: MqttMessage | None = None) -> None:
        self.will = will
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False

    async def publish(self, message: MqttMessage) -> None:
        await self.broker.deliver(message)

    async def subscribe(self, topic: str, qos: int, handler: MqttHandler) -> int:
        self.requested_qos.append(qos)
        entry = (topic, handler)
        self.own.append(entry)
        self.broker.subscriptions.append(entry)
        for retained in list(self.broker.retained.values()):
            if topic_matches(topic, retained.topic):
                await handler(retained)
        return min(qos, self.maximum_qos)

    async def unsubscribe(self, topic: str) -> None:
        for entry in [e for e in self.own if e[0] == topic]:
            self.own.remove(entry)
            self.broker.subscriptions.remove(entry)


def test_fake_client_is_a_mqtt_client() -> None:
    assert isinstance(FakeMqttClient(FakeBroker()), MqttClient)


def test_topics() -> None:
    settings = MqttSettings()
    assert build_topic(settings, "data", "pub", "group", "writer") == "opcua/json/data/pub/group/writer"
    assert build_topic(settings, "metadata", "pub") == "opcua/json/metadata/pub"
    for bad in ["a/b", "a+", "#", "$SYS", ""]:
        with pytest.raises(UaError):
            build_topic(settings, "data", bad)
    assert topic_matches("opcua/json/data/p/#", "opcua/json/data/p/g/w")
    assert topic_matches("opcua/json/+/p", "opcua/json/data/p")
    assert not topic_matches("opcua/json/data/p", "opcua/json/data/p/g")


def test_mqtt_settings_roundtrip_standard_connection_properties() -> None:
    settings = MqttSettings(prefix="plant/line", mqtt_version="5.0", client_id="publisher")

    restored = MqttSettings.from_key_value(settings.url, settings.get_key_value())

    assert restored.prefix == settings.prefix
    assert restored.mqtt_version == settings.mqtt_version
    assert restored.client_id == settings.client_id


def test_mqtt311_connection_properties_only_include_client_id() -> None:
    settings = MqttSettings(prefix="plant/line", mqtt_version="3.1.1", client_id="publisher")

    properties = settings.get_key_value()

    assert [str(property.Key.Name) for property in properties] == ["connection-ClientID"]


def test_topic_prefix_and_publish_queue_are_validated() -> None:
    assert build_topic(MqttSettings(prefix="plant/line"), "data", "pub") == "plant/line/json/data/pub"
    assert validate_topic_filter("plant/json/data/+/#") == "plant/json/data/+/#"
    for invalid_filter in ("plant/data/#/writer", "plant/data/a#"):
        with pytest.raises(UaError):
            validate_topic_filter(invalid_filter)
    for prefix in ("", "bad#prefix", "bad\x7f", "bad\u00a0prefix"):
        with pytest.raises(UaError):
            build_topic(MqttSettings(prefix=prefix), "data", "pub")


def test_json_qos_configuration_is_validated() -> None:
    reader = pubsub.DataSetReader.new_json(
        ua.Variant("pub", ua.VariantType.String),
        ua.UInt16(1),
    )
    assert reader._cfg.TransportSettings.RequestedDeliveryGuarantee == ua.BrokerTransportQualityOfService.AtLeastOnce
    with pytest.raises(UaError):
        pubsub.DataSetReader.new_json(
            ua.Variant("pub", ua.VariantType.String),
            ua.UInt16(1),
            qos=ua.BrokerTransportQualityOfService.NotSpecified,
        )
    with pytest.raises(UaError):
        pubsub.DataSetWriter.new_json(
            "W",
            "D",
            ua.UInt16(1),
            qos=ua.BrokerTransportQualityOfService.AtLeastOnce,
        )


async def test_reader_enters_error_when_broker_downgrades_requested_qos() -> None:
    broker = FakeBroker()
    client = FakeMqttClient(broker, maximum_qos=0)
    settings = MqttSettings(qos=0)
    reader = pubsub.DataSetReader.new_json(
        ua.Variant("Pub", ua.VariantType.String),
        ua.UInt16(1),
        qos=ua.BrokerTransportQualityOfService.AtLeastOnce,
    )
    connection = pubsub.PubSubConnection.mqtt_json("sub", "Sub", client, settings=settings)
    transport = pubsub.MqttJsonTransport(client, settings, "Sub")

    with pytest.raises(UaError, match="granted QoS 0"):
        await connection._subscribe_reader(transport, settings, "Pub", reader)

    assert client.requested_qos[-1] == 1
    assert await reader.get_state() == ua.PubSubState.Error


def test_compact_and_verbose_scalars() -> None:
    compact = JsonEncoder(JsonContext(JsonEncoding.COMPACT))
    verbose = JsonEncoder(JsonContext(JsonEncoding.VERBOSE))
    big = ua.Variant(2**40, ua.VariantType.UInt64)
    assert compact.encode_variant(big) == {"UaType": 9, "Value": "1099511627776"}
    nan = ua.Variant(float("nan"), ua.VariantType.Double)
    assert compact.encode_variant(nan)["Value"] == "NaN"
    status = ua.Variant(ua.StatusCode(0x80AB0000), ua.VariantType.StatusCode)
    assert "Symbol" not in compact.encode_variant(status)["Value"]
    assert verbose.encode_variant(status)["Value"]["Symbol"] == "BadInvalidArgument"


def test_datetime_min_value_is_encoded_as_null() -> None:
    value = ua.Variant(datetime.min.replace(tzinfo=UTC), ua.VariantType.DateTime)
    encoder = JsonEncoder()
    decoder = JsonDecoder()

    encoded = encoder.encode_variant(value)

    assert encoded == {"UaType": int(ua.VariantType.DateTime)}
    assert decoder.decode_variant(encoded, ua.VariantType.DateTime) == ua.Variant(None, ua.VariantType.DateTime)


def test_variant_roundtrip() -> None:
    encoder = JsonEncoder(JsonContext(JsonEncoding.COMPACT, namespaces=("http://opcfoundation.org/UA/", "urn:x")))
    decoder = JsonDecoder(JsonContext(JsonEncoding.COMPACT, namespaces=("http://opcfoundation.org/UA/", "urn:x")))
    values = [
        ua.Variant(5, ua.VariantType.Int32),
        ua.Variant([1, 2, 3], ua.VariantType.Byte),
        ua.Variant("text", ua.VariantType.String),
        ua.Variant(ua.NodeId("abc", 1), ua.VariantType.NodeId),
        ua.Variant(ua.LocalizedText("t", "en"), ua.VariantType.LocalizedText),
        ua.Variant(b"\x00\x01", ua.VariantType.ByteString),
    ]
    for v in values:
        assert decoder.decode_variant(json.loads(json.dumps(encoder.encode_variant(v)))) == v


def test_datavalue_roundtrip() -> None:
    encoder = JsonEncoder()
    decoder = JsonDecoder()
    dv = ua.DataValue(
        ua.Variant(3.5, ua.VariantType.Double),
        ua.StatusCode(0x40000000),
        datetime(2024, 1, 2, 3, 4, 5, 678000, tzinfo=UTC),
    )
    assert decoder.decode_datavalue(encoder.encode_datavalue(dv)) == dv


def test_metadata_structure_roundtrip() -> None:
    meta = ua.DataSetMetaDataType(Name="x", Fields=[ua.FieldMetaData(Name="a", BuiltInType=6, DataType=ua.NodeId(6))])
    encoded = JsonEncoder().encode_structure(meta)
    assert JsonDecoder().decode_structure(ua.DataSetMetaDataType, encoded) == meta


def test_metadata_uses_its_namespace_array_for_nodeids() -> None:
    metadata = ua.DataSetMetaDataType(
        Name="custom",
        Namespaces=["http://opcfoundation.org/UA/", "urn:example"],
        Fields=[ua.FieldMetaData(Name="Value", BuiltInType=int(ua.VariantType.Int32), DataType=ua.NodeId(1234, 1))],
    )
    message = JsonMetaDataMsg("pub", 1, "group", "writer", metadata)

    encoded = encode_metadata_message(message)
    decoded = decode_message(to_bytes(encoded))

    assert encoded["MetaData"]["Fields"][0]["DataType"].startswith("nsu=")
    assert isinstance(decoded, JsonMetaDataMsg)
    assert decoded.MetaData.Fields[0].DataType == ua.NodeId(1234, 1)


def _dataset_msg(mask: ua.JsonDataSetMessageContentMask) -> JsonDataSetMsg:
    return JsonDataSetMsg(
        DataSetWriterId=7,
        SequenceNumber=3,
        Timestamp=datetime(2024, 1, 1, tzinfo=UTC),
        MessageType=DATASET_KEYFRAME,
        Payload={"a": ua.DataValue(ua.Variant(1, ua.VariantType.Int32))},
        content_mask=mask,
    )


def test_network_message_layouts() -> None:
    mask = DS.DataSetWriterId | DS.SequenceNumber | DS.MessageType | DS.FieldEncoding1 | DS.FieldEncoding2
    msg = JsonNetworkMsg(PublisherId="p", WriterGroupName="g", Messages=[_dataset_msg(mask)])
    full = NW.NetworkMessageHeader | NW.DataSetMessageHeader | NW.PublisherId | NW.WriterGroupName
    encoded = encode_network_message(msg, full)
    assert isinstance(encoded, dict)
    assert encoded["MessageType"] == "ua-data"
    assert encoded["PublisherId"] == "p"
    assert encoded["Messages"][0] == {
        "DataSetWriterId": 7,
        "SequenceNumber": 3,
        "MessageType": "ua-keyframe",
        "Payload": {"a": {"UaType": 6, "Value": 1}},
    }
    single = encode_network_message(msg, full | NW.SingleDataSetMessage)
    assert isinstance(single, dict)
    assert isinstance(single["Messages"], dict)
    assert encode_network_message(msg, NW.DataSetMessageHeader) == [encoded["Messages"][0]]
    assert encode_network_message(msg, NW.SingleDataSetMessage) == {"a": {"UaType": 6, "Value": 1}}
    with pytest.raises(UaError):
        encode_network_message(msg, NW.DataSetMessageHeader | NW.PublisherId)


async def test_writer_includes_dataset_class_id_when_masked() -> None:
    pds = await _published_dataset()
    class_id = ua.Guid("3a9d77c5-1436-4d54-8a43-4203f2a4a343")
    pds.dataset._meta.DataSetClassId = class_id
    writer = pubsub.DataSetWriter.new_json("W", "Simple", ua.UInt16(1))
    group = pubsub.WriterGroup.new_json(
        "G",
        ua.UInt16(1),
        writer=[writer],
        network_mask=NW.NetworkMessageHeader | NW.DataSetMessageHeader | NW.DataSetClassId,
    )
    publisher = pubsub.PubSub.new(datasets=[pds])
    sender = Mock()
    sender.get_publisher_id.return_value = "P"
    sender.send_json_metadata = AsyncMock()
    sender.send_json_data = AsyncMock()

    await group._generate_json(sender, publisher, {})

    encoded = sender.send_json_data.await_args.args[2]
    assert encoded["DataSetClassId"] == str(class_id)


async def test_writer_splits_network_messages_for_different_dataset_class_ids() -> None:
    first = await _published_dataset("First")
    second = await _published_dataset("Second")
    first_id = ua.Guid("3a9d77c5-1436-4d54-8a43-4203f2a4a343")
    second_id = ua.Guid("4a9d77c5-1436-4d54-8a43-4203f2a4a343")
    first.dataset._meta.DataSetClassId = first_id
    second.dataset._meta.DataSetClassId = second_id
    writers = [
        pubsub.DataSetWriter.new_json("W1", "First", ua.UInt16(1)),
        pubsub.DataSetWriter.new_json("W2", "Second", ua.UInt16(2)),
    ]
    group = pubsub.WriterGroup.new_json(
        "G",
        ua.UInt16(1),
        writer=writers,
        network_mask=NW.NetworkMessageHeader | NW.DataSetMessageHeader | NW.DataSetClassId,
    )
    publisher = pubsub.PubSub.new(datasets=[first, second])
    sender = Mock()
    sender.get_publisher_id.return_value = "P"
    sender.send_json_metadata = AsyncMock()
    sender.send_json_data = AsyncMock()

    await group._generate_json(sender, publisher, {})

    encoded_messages = [call.args[2] for call in sender.send_json_data.await_args_list]
    assert {message["DataSetClassId"] for message in encoded_messages} == {str(first_id), str(second_id)}
    assert all(len(message["Messages"]) == 1 for message in encoded_messages)


def test_verbose_payload_is_collapsed_per_spec() -> None:
    mask = DS.DataSetWriterId | DS.FieldEncoding2
    fields = {
        "Temp": ua.FieldMetaData(Name="Temp", BuiltInType=int(ua.VariantType.Double), ValueRank=-1),
        "Any": ua.FieldMetaData(Name="Any", BuiltInType=int(ua.VariantType.Variant), ValueRank=-1),
    }
    now = datetime(2024, 1, 1, tzinfo=UTC)
    payload = {
        "Temp": ua.DataValue(ua.Variant(25.5, ua.VariantType.Double)),
        "Any": ua.DataValue(ua.Variant("Apple", ua.VariantType.String)),
    }
    msg = JsonDataSetMsg(DataSetWriterId=7, Timestamp=now, Payload=payload, content_mask=mask, fields=fields)
    encoded = encode_network_message(JsonNetworkMsg(Messages=[msg]), NW.DataSetMessageHeader)
    assert encoded == [{"DataSetWriterId": 7, "Payload": {"Temp": 25.5, "Any": {"UaType": 12, "Value": "Apple"}}}]
    msg.field_mask = ua.DataSetFieldContentMask.SourceTimestamp
    msg.Payload = {
        "Temp": ua.DataValue(ua.Variant(25.5, ua.VariantType.Double), SourceTimestamp=now),
    }
    encoded = encode_network_message(JsonNetworkMsg(Messages=[msg]), NW.DataSetMessageHeader)
    assert isinstance(encoded, list)
    assert encoded[0]["Payload"]["Temp"] == {"Value": 25.5, "SourceTimestamp": "2024-01-01T00:00:00Z"}


def test_compact_encoding_ignores_raw_data_flag_for_abstract_fields() -> None:
    fields = {
        "Any": ua.FieldMetaData(Name="Any", BuiltInType=int(ua.VariantType.Variant), ValueRank=-1),
    }
    dataset_message = JsonDataSetMsg(
        Payload={"Any": ua.DataValue(ua.Variant("Apple", ua.VariantType.String))},
        fields=fields,
        content_mask=DS.FieldEncoding1 | DS.FieldEncoding2,
        field_mask=ua.DataSetFieldContentMask.RawData,
    )

    encoded = encode_network_message(JsonNetworkMsg(Messages=[dataset_message]), NW.DataSetMessageHeader)

    assert isinstance(encoded, list)
    assert encoded[0]["Payload"]["Any"] == {"UaType": int(ua.VariantType.String), "Value": "Apple"}


async def test_datavalue_status_is_not_promoted_to_dataset_header() -> None:
    pds = await _published_dataset()
    uncertain = ua.StatusCode(ua.StatusCodes.UncertainLastUsableValue)
    pds.get_source().datasources["Simple"]["String"] = ua.DataValue(
        ua.Variant("hello", ua.VariantType.String), uncertain
    )
    writer = pubsub.DataSetWriter.new_json("W", "Simple", ua.UInt16(1), datavalue=True)

    message = await writer.generate_json_dataset(pds, "P", "G")
    encoded = encode_network_message(JsonNetworkMsg(Messages=[message]), NW.DataSetMessageHeader)

    assert message.Status is not None and message.Status.is_good()
    assert isinstance(encoded, list)
    assert "Status" not in encoded[0]
    assert encoded[0]["Payload"]["String"]["Status"]["Code"] == uncertain.value


def test_a3_layouts() -> None:
    now = datetime(2021, 9, 27, 18, 45, 19, 555000, tzinfo=UTC)
    fields = {
        "Name": ua.FieldMetaData(Name="Name", BuiltInType=int(ua.VariantType.String), ValueRank=-1),
        "Active": ua.FieldMetaData(Name="Active", BuiltInType=int(ua.VariantType.Boolean), ValueRank=-1),
    }
    payload = {
        "Name": ua.DataValue(ua.Variant("A", ua.VariantType.String)),
        "Active": ua.DataValue(ua.Variant(True, ua.VariantType.Boolean)),
    }

    def build(mask: ua.JsonDataSetMessageContentMask) -> JsonNetworkMsg:
        msg = JsonDataSetMsg(
            DataSetWriterId=102,
            PublisherId="MyPublisher",
            SequenceNumber=5,
            MinorVersion=672341762,
            Timestamp=now,
            Payload=payload,
            fields=fields,
            content_mask=mask,
            field_mask=ua.DataSetFieldContentMask.RawData,
        )
        return JsonNetworkMsg(PublisherId="MyPublisher", Messages=[msg])

    minimal = encode_network_message(build(DS.FieldEncoding2), NW.SingleDataSetMessage)
    assert minimal == {"Name": "A", "Active": True}

    single_mask = DS.DataSetWriterId | DS.SequenceNumber | DS.MinorVersion | DS.Timestamp | DS.PublisherId
    single = encode_network_message(
        build(single_mask | DS.FieldEncoding2), NW.SingleDataSetMessage | NW.DataSetMessageHeader
    )
    assert single == {
        "PublisherId": "MyPublisher",
        "DataSetWriterId": 102,
        "SequenceNumber": 5,
        "MinorVersion": 672341762,
        "Timestamp": "2021-09-27T18:45:19.555Z",
        "Payload": {"Name": "A", "Active": True},
    }

    multi = encode_network_message(
        build((single_mask & ~DS.PublisherId) | DS.FieldEncoding2),
        NW.NetworkMessageHeader | NW.DataSetMessageHeader | NW.PublisherId,
    )
    assert isinstance(multi, dict)
    assert multi["PublisherId"] == "MyPublisher"
    assert multi["Messages"][0]["Payload"] == {"Name": "A", "Active": True}
    assert "PublisherId" not in multi["Messages"][0]


def test_metadata_decoder_rejects_missing_required_fields() -> None:
    msg = JsonMetaDataMsg(
        PublisherId="p",
        DataSetWriterId=1,
        WriterGroupName="g",
        DataSetWriterName="w",
        MetaData=ua.DataSetMetaDataType(Name="m"),
    )
    raw = encode_metadata_message(msg)
    del raw["WriterGroupName"]
    del raw["Timestamp"]

    with pytest.raises(UaError):
        decode_message(raw)


def test_decode_message_variants() -> None:
    mask = DS.DataSetWriterId | DS.FieldEncoding1 | DS.FieldEncoding2
    msg = JsonNetworkMsg(PublisherId="p", Messages=[_dataset_msg(mask)])
    for nw in (NW.NetworkMessageHeader | NW.DataSetMessageHeader | NW.PublisherId, NW.DataSetMessageHeader):
        decoded = decode_message(to_bytes(encode_network_message(msg, nw)))
        assert isinstance(decoded, JsonNetworkMsg)
        assert decoded.Messages[0].DataSetWriterId == 7
        assert decoded.Messages[0].RawPayload == {"a": {"UaType": 6, "Value": 1}}


def test_metadata_message_roundtrip() -> None:
    meta = ua.DataSetMetaDataType(Name="x", Fields=[ua.FieldMetaData(Name="a", BuiltInType=6, DataType=ua.NodeId(6))])
    msg = JsonMetaDataMsg("p", 7, "g", "w", meta)
    decoded = decode_message(to_bytes(encode_metadata_message(msg)))
    assert isinstance(decoded, JsonMetaDataMsg)
    assert decoded.MetaData == meta
    assert decoded.DataSetWriterId == 7


class Sink:
    def __init__(self) -> None:
        self.values: dict[str, ua.DataValue] = {}
        self.event = asyncio.Event()

    async def on_dataset_received(self, meta: pubsub.DataSetMeta, fields: list[pubsub.DataSetValue]) -> None:
        for field in fields:
            if field.Name is None:
                raise ValueError("Received DataSet field has no name")
            self.values[str(field.Name)] = field.Value
        self.event.set()

    async def on_state_change(self, meta: pubsub.DataSetMeta, state: ua.PubSubState) -> None:
        pass


async def _published_dataset(name: str = "Simple") -> pubsub.PublishedDataSet:
    meta = pubsub.DataSetMeta.Create(ua.String(name))
    meta.add_field(pubsub.DataSetField.CreateScalar(ua.String("Int32"), ua.VariantType.Int32))
    meta.add_field(pubsub.DataSetField.CreateScalar(ua.String("String"), ua.VariantType.String))
    meta.add_field(pubsub.DataSetField.CreateScalar(ua.String("Double"), ua.VariantType.Double))
    pds = pubsub.PublishedDataSet.Create(name, meta)
    pds.get_source().datasources[name] = {
        "Int32": ua.DataValue(ua.Variant(ua.Int32(42), ua.VariantType.Int32)),
        "String": ua.DataValue(ua.Variant("hello", ua.VariantType.String)),
        "Double": ua.DataValue(ua.Variant(1.5, ua.VariantType.Double)),
    }
    return pds


@pytest.mark.parametrize("encoding", [JsonEncoding.COMPACT, JsonEncoding.VERBOSE])
@pytest.mark.parametrize("datavalue", [False, True])
async def test_publisher_to_subscriber_over_fake_broker(encoding: JsonEncoding, datavalue: bool) -> None:
    broker = FakeBroker()
    pds = await _published_dataset()
    writer = pubsub.WriterGroup.new_json(
        "Group1",
        ua.UInt16(1),
        publishing_interval=50,
        writer=[
            pubsub.DataSetWriter.new_json("Writer1", "Simple", ua.UInt16(5), encoding=encoding, datavalue=datavalue)
        ],
    )
    publisher = pubsub.PubSubConnection.mqtt_json("pub", "PubA", FakeMqttClient(broker), writer_groups=[writer])
    ps_pub = pubsub.PubSub()
    await ps_pub.add_connection(publisher)
    await ps_pub.add_published_dataset(pds)

    sink = Sink()
    reader = pubsub.DataSetReader.new_json(
        ua.Variant("PubA", ua.VariantType.String),
        ua.UInt16(5),
        meta=pubsub.DataSetMeta(ua.DataSetMetaDataType(Name="Simple")),
        subscribed=sink,
    )
    group = pubsub.ReaderGroup.new(name="rg", reader=[reader], enable=True)
    subscriber = pubsub.PubSubConnection.mqtt_json("sub", "SubB", FakeMqttClient(broker), reader_groups=[group])
    ps_sub = pubsub.PubSub()
    await ps_sub.add_connection(subscriber)

    async with ps_sub, ps_pub:
        await asyncio.wait_for(sink.event.wait(), 2)

    assert sink.values["Int32"].Value.Value == 42
    assert sink.values["String"].Value.Value == "hello"
    assert sink.values["Double"].Value.Value == 1.5
    topics = {m.topic for m in broker.published}
    assert "opcua/json/data/PubA/Group1" in topics
    assert "opcua/json/metadata/PubA/Group1/Writer1" in topics
    status = [m for m in broker.published if m.topic == "opcua/json/status/PubA"]
    assert all(m.retain for m in status)
    assert json.loads(status[0].payload)["Status"] == ua.PubSubState.Operational
    assert json.loads(status[-1].payload)["Status"] == ua.PubSubState.Disabled
    metadata = broker.retained["opcua/json/metadata/PubA/Group1/Writer1"]
    assert metadata.retain
    assert reader._meta.get_field("Int32") is not None


async def test_single_dataset_message_uses_writer_topic_and_queue_name() -> None:
    broker = FakeBroker()
    pds = await _published_dataset()
    writers = [
        pubsub.DataSetWriter.new_json("W1", "Simple", ua.UInt16(1)),
        pubsub.DataSetWriter.new_json("W2", "Simple", ua.UInt16(2), queue_name="custom/topic"),
    ]
    group = pubsub.WriterGroup.new_json(
        "G",
        ua.UInt16(1),
        publishing_interval=20,
        writer=writers,
        network_mask=NW.NetworkMessageHeader | NW.DataSetMessageHeader | NW.SingleDataSetMessage | NW.PublisherId,
    )
    con = pubsub.PubSubConnection.mqtt_json("pub", 7, FakeMqttClient(broker), writer_groups=[group])
    ps = pubsub.PubSub()
    await ps.add_connection(con)
    await ps.add_published_dataset(pds)
    async with ps:
        await asyncio.sleep(0.1)
    topics = {m.topic for m in broker.published}
    assert "opcua/json/data/7/G/W1" in topics
    assert "custom/topic" in topics


async def test_key_frame_count_produces_delta_frames_and_keepalives() -> None:
    pds = await _published_dataset()
    writer = pubsub.DataSetWriter.new_json("W", "Simple", ua.UInt16(1), key_frame_count=3)
    group = "G"
    types = []
    payloads = []
    for index in range(6):
        if index == 1:
            pds.get_source().datasources["Simple"]["Int32"] = ua.DataValue(
                ua.Variant(ua.Int32(43), ua.VariantType.Int32)
            )
        msg = await writer.generate_json_dataset(pds, "P", group)
        types.append(msg.MessageType)
        payloads.append(None if msg.Payload is None else sorted(msg.Payload))
    assert types == ["ua-keyframe", "ua-deltaframe", "ua-keepalive", "ua-keyframe", "ua-keepalive", "ua-keepalive"]
    assert payloads[1] == ["Int32"]
    assert payloads[2] is None


async def test_connection_announcement_is_retained_and_decodable() -> None:
    broker = FakeBroker()
    con = pubsub.PubSubConnection.mqtt_json(
        "pub", "PubA", FakeMqttClient(broker), settings=MqttSettings(announce_connection=True)
    )
    ps = pubsub.PubSub()
    await ps.add_connection(con)
    async with ps:
        pass
    message = broker.retained["opcua/json/connection/PubA"]
    assert message.retain
    decoded = decode_message(message.payload)
    assert isinstance(decoded, JsonConnectionMsg)
    assert decoded.PublisherId == "PubA"
    assert decoded.Connection.Name == "pub"


async def test_mqtt311_clears_stale_and_current_retained_topics() -> None:
    broker = FakeBroker()
    stale_topic = "opcua/json/metadata/PubA/Removed/Writer"
    broker.retained[stale_topic] = MqttMessage(stale_topic, b"{}", retain=True)
    client = FakeMqttClient(broker, MqttProtocolVersion.V311)
    connection = pubsub.PubSubConnection.mqtt_json(
        "pub", "PubA", client, settings=MqttSettings(announce_connection=True)
    )
    publisher = pubsub.PubSub.new(connections=[connection])

    async with publisher:
        pass

    assert broker.retained == {}


async def test_mqtt5_refreshes_retained_messages_before_expiry() -> None:
    broker = FakeBroker()
    settings = MqttSettings(metadata_expiry=1, announce_connection=True)
    connection = pubsub.PubSubConnection.mqtt_json("pub", "PubA", FakeMqttClient(broker), settings=settings)
    publisher = pubsub.PubSub.new(connections=[connection])

    async with publisher:
        await asyncio.sleep(0.6)

    statuses = [message for message in broker.published if message.topic == "opcua/json/status/PubA"]
    assert len(statuses) >= 3
    assert all(message.message_expiry == 1 for message in statuses)
    assert json.loads(statuses[0].payload)["MessageId"] != json.loads(statuses[1].payload)["MessageId"]


async def test_cyclic_status_messages_include_report_times() -> None:
    broker = FakeBroker()
    client = FakeMqttClient(broker)
    settings = MqttSettings(status_interval=0.01)
    connection = pubsub.PubSubConnection.mqtt_json("pub", "PubA", client, settings=settings)
    publisher = pubsub.PubSub.new(connections=[connection])

    async with publisher:
        await asyncio.sleep(0.025)

    statuses = [json.loads(message.payload) for message in broker.published if message.topic.endswith("/status/PubA")]
    cyclic = [message for message in statuses if message["IsCyclic"]]
    assert client.will is None
    assert cyclic
    assert "Timestamp" in cyclic[0]
    assert "NextReportTime" in cyclic[0]


async def test_start_without_client_fails() -> None:
    cfg = ua.PubSubConnectionDataType(
        Name="c",
        PublisherId=ua.Variant("p", ua.VariantType.String),
        TransportProfileUri="http://opcfoundation.org/UA-Profile/Transport/pubsub-mqtt-json",
    )
    con = pubsub.PubSubConnection(cfg)
    with pytest.raises(UaError):
        await con.start()
