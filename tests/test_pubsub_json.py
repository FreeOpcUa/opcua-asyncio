import asyncio
import json
import logging
from datetime import UTC, datetime
from enum import IntEnum
from unittest.mock import AsyncMock, Mock

import pytest

from asyncua import pubsub, ua
from asyncua.common.events import Event
from asyncua.common.structures104 import make_structure
from asyncua.pubsub.json_message import (
    DATASET_KEYFRAME,
    JsonActionMetaDataMsg,
    JsonActionNetworkMsg,
    JsonActionRequestMsg,
    JsonActionResponderMsg,
    JsonActionResponseMsg,
    JsonApplicationMsg,
    JsonConnectionMsg,
    JsonDataSetMsg,
    JsonEndpointsMsg,
    JsonMetaDataMsg,
    JsonNetworkMsg,
    decode_message,
    decode_payload,
    encode_action_metadata_message,
    encode_action_network_message,
    encode_action_responder_message,
    encode_application_message,
    encode_connection_message,
    encode_endpoints_message,
    encode_metadata_message,
    encode_network_message,
    to_bytes,
)
from asyncua.pubsub.mqtt import (
    CONTENT_TYPE_JSON,
    CONTENT_TYPE_JSON_GZIP,
    JsonFileRetainedTopicStore,
    MqttClient,
    MqttConnectionOptions,
    MqttHandler,
    MqttMessage,
    MqttProtocolVersion,
    MqttSettings,
    build_topic,
    mqtt_publish_packet_size,
    qos_from_broker,
    reader_data_filter,
    reader_metadata_filter,
    topic_matches,
    validate_topic_filter,
)
from asyncua.pubsub.reader import classify_sequence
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

    async def connect(self, options: MqttConnectionOptions, will: MqttMessage | None = None) -> None:
        self.will = will
        self.protocol_version = options.protocol_version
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


def test_pubsub_mqtt_client_factory_creates_a_client() -> None:
    client = FakeMqttClient(FakeBroker())
    application = pubsub.PubSub.new(mqtt_client_factory=lambda: client)

    assert application.create_mqtt_client() is client


def test_topics() -> None:
    settings = MqttSettings()
    assert build_topic(settings, "data", "pub", "group", "writer") == "opcua/json/data/pub/group/writer"
    assert build_topic(settings, "metadata", "pub") == "opcua/json/metadata/pub"
    assert reader_data_filter(settings, "+", None) == "opcua/json/data/+/#"
    assert reader_metadata_filter(settings, "+", None) == "opcua/json/metadata/+/#"
    for bad in ["a/b", "a+", "#", "$SYS", ""]:
        with pytest.raises(UaError):
            build_topic(settings, "data", bad)
    assert topic_matches("opcua/json/data/p/#", "opcua/json/data/p/g/w")
    assert topic_matches("opcua/json/+/p", "opcua/json/data/p")
    assert not topic_matches("opcua/json/data/p", "opcua/json/data/p/g")


def test_mqtt_publish_packet_size_includes_protocol_headers_and_properties() -> None:
    message = MqttMessage("a", b"x")
    assert mqtt_publish_packet_size(message, MqttProtocolVersion.V311) == 8
    assert mqtt_publish_packet_size(message, MqttProtocolVersion.V50) == 9
    with_properties = MqttMessage(
        "a",
        b"x",
        qos=1,
        content_type="application/json",
        user_properties={"UAMessageType": "ua-data"},
        message_expiry=60,
    )
    assert mqtt_publish_packet_size(with_properties, MqttProtocolVersion.V50) > mqtt_publish_packet_size(
        MqttMessage("a", b"x", qos=1), MqttProtocolVersion.V50
    )


def test_gzip_json_transport_compresses_and_bounds_decompression() -> None:
    raw_message = {"MessageId": "id", "MessageType": "ua-data", "Messages": []}
    settings = MqttSettings(gzip_json=True, max_decompressed_size=1024)
    transport = pubsub.MqttJsonTransport(FakeMqttClient(FakeBroker()), settings, "Pub")
    compressed = transport._message("opcua/json/data/Pub", to_bytes(raw_message), "data")

    assert compressed.content_type == CONTENT_TYPE_JSON_GZIP
    decoded = transport.decode(compressed)
    assert isinstance(decoded, JsonNetworkMsg)
    assert decoded.Messages == []

    limited = pubsub.MqttJsonTransport(
        FakeMqttClient(FakeBroker()), MqttSettings(gzip_json=True, max_decompressed_size=4), "Pub"
    )
    assert limited.decode(compressed) is None


async def test_gzip_json_requires_mqtt5_content_type_support() -> None:
    client = FakeMqttClient(FakeBroker(), MqttProtocolVersion.V311)
    transport = pubsub.MqttJsonTransport(client, MqttSettings(gzip_json=True, mqtt_version="3.1.1"), "Pub")

    with pytest.raises(UaError, match=r"requires MQTT 5\.0"):
        await transport.start()

    assert not client.connected


async def test_mqtt_packet_limit_reports_transport_limit_event_callback() -> None:
    events: list[tuple[int, int]] = []

    async def report(actual: int, maximum: int) -> None:
        events.append((actual, maximum))

    broker = FakeBroker()
    client = FakeMqttClient(broker)
    transport = pubsub.MqttJsonTransport(client, MqttSettings(max_outgoing_packet_size=1), "Pub", report)

    with pytest.raises(UaError, match="PubSubTransportLimitsExceeded"):
        await transport._publish(MqttMessage("topic", b"payload"))

    assert events == [(mqtt_publish_packet_size(MqttMessage("topic", b"payload"), client.protocol_version), 1)]
    assert broker.published == []


async def test_mqtt_properties_override_retain_and_expiry_from_message_configuration() -> None:
    broker = FakeBroker()
    transport = pubsub.MqttJsonTransport(FakeMqttClient(broker), MqttSettings(), "Pub")
    group = pubsub.WriterGroup.new_json("G", ua.UInt16(1))
    writer = pubsub.DataSetWriter.new_json("W", "D", ua.UInt16(1))
    group._cfg.GroupProperties = [
        ua.KeyValuePair(ua.QualifiedName("message-RETAIN", 0), ua.Variant(True, ua.VariantType.Boolean))
    ]
    writer._cfg.DataSetWriterProperties = [
        ua.KeyValuePair(ua.QualifiedName("message-RETAIN", 0), ua.Variant(False, ua.VariantType.Boolean)),
        ua.KeyValuePair(ua.QualifiedName("message-MessageExpiryInterval", 0), ua.Variant(5, ua.VariantType.UInt32)),
        ua.KeyValuePair(ua.QualifiedName("message-Custom", 0), ua.Variant(7, ua.VariantType.UInt32)),
    ]

    await transport.send_json_data(group._cfg, writer._cfg, {"MessageType": "ua-data"})

    published = broker.published[-1]
    assert not published.retain
    assert published.message_expiry == 5
    assert json.loads(published.user_properties["Custom"]) == {"UaType": 7, "Value": 7}


def test_mqtt_settings_roundtrip_standard_connection_properties() -> None:
    settings = MqttSettings(prefix="plant/line", mqtt_version="5.0", client_id="publisher")

    restored = MqttSettings.from_key_value(settings.url, settings.get_key_value())

    assert restored.prefix == settings.prefix
    assert restored.mqtt_version == settings.mqtt_version
    assert restored.client_id == settings.client_id


def test_mqtt_broker_authentication_settings_roundtrip_without_serializing_secrets() -> None:
    settings = MqttSettings(
        username="user",
        password="secret",
        resource_uri="urn:broker-credentials",
        authentication_profile_uri="http://opcfoundation.org/UA-Profile/Authentication/mqtt-username",
    )
    connection = pubsub.PubSubConnection.mqtt_json("name", "publisher", FakeMqttClient(FakeBroker()), settings)
    config = connection.get_config()
    restored = MqttSettings.from_key_value(config.Address.Url, config.ConnectionProperties, config.TransportSettings)

    assert restored.resource_uri == settings.resource_uri
    assert restored.authentication_profile_uri == settings.authentication_profile_uri
    assert all("secret" not in str(pair.Value.Value) for pair in config.ConnectionProperties)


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


def test_qos_override_without_queue_name_is_rejected_and_not_specified_inherits() -> None:
    reader = pubsub.DataSetReader.new_json(
        ua.Variant("pub", ua.VariantType.String),
        ua.UInt16(1),
        qos=ua.BrokerTransportQualityOfService.NotSpecified,
    )
    assert reader._cfg.TransportSettings.RequestedDeliveryGuarantee == ua.BrokerTransportQualityOfService.NotSpecified
    with pytest.raises(UaError, match="QueueName"):
        pubsub.DataSetWriter.new_json(
            "W",
            "D",
            ua.UInt16(1),
            qos=ua.BrokerTransportQualityOfService.ExactlyOnce,
        )
    writer = pubsub.DataSetWriter.new_json(
        "W",
        "D",
        ua.UInt16(1),
        queue_name="opcua/json/data/pub/g/w",
        qos=ua.BrokerTransportQualityOfService.ExactlyOnce,
    )
    assert writer._cfg.TransportSettings.QueueName == "opcua/json/data/pub/g/w"
    assert writer._cfg.TransportSettings.RequestedDeliveryGuarantee == ua.BrokerTransportQualityOfService.ExactlyOnce
    settings = MqttSettings(qos=1)
    assert qos_from_broker(ua.BrokerTransportQualityOfService.ExactlyOnce, settings.qos) == 2
    assert qos_from_broker(ua.BrokerTransportQualityOfService.NotSpecified, settings.qos) == 1


async def test_transport_limit_reporting_without_server_is_safe() -> None:
    connection = pubsub.PubSubConnection.mqtt_json("name", "Pub", FakeMqttClient(FakeBroker()))

    await connection._report_mqtt_transport_limit(100, 50)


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


@pytest.mark.parametrize("encoding", [JsonEncoding.COMPACT, JsonEncoding.VERBOSE])
def test_empty_notification_structures_round_trip(encoding) -> None:
    context = JsonContext(encoding)
    for value in (ua.MonitoredItemNotification(), ua.KeyValuePair()):
        encoded = JsonEncoder(context).encode_structure(value)
        assert JsonDecoder(context).decode_structure(type(value), encoded) == value


@pytest.mark.parametrize("encoding", [JsonEncoding.COMPACT, JsonEncoding.VERBOSE])
def test_missing_datetime_field_decodes_to_none(encoding) -> None:
    decoded = JsonDecoder(JsonContext(encoding)).decode_structure(ua.JsonDataSetMessage, {})
    assert decoded.Timestamp is None


@pytest.mark.parametrize("encoding", [JsonEncoding.COMPACT, JsonEncoding.VERBOSE])
@pytest.mark.parametrize("value", [ua.EUInformation(UnitId=3), ua.Argument(Name="test", ValueRank=-1)])
def test_builtin_extension_object_roundtrip(encoding, value) -> None:
    context = JsonContext(encoding)
    encoded = JsonEncoder(context).encode_variant(ua.Variant(value, ua.VariantType.ExtensionObject))
    decoded = JsonDecoder(context).decode_variant(encoded)
    assert decoded.Value == value


@pytest.mark.parametrize("is_optional", [False, True])
def test_compact_structure_uses_ua_default_not_constructor_default(is_optional) -> None:
    value = ua.StructureField(Name="field", IsOptional=is_optional)
    encoded = JsonEncoder().encode_structure(value)
    assert ("IsOptional" in encoded) is is_optional
    assert JsonDecoder().decode_structure(ua.StructureField, encoded).IsOptional is is_optional


def test_variant_rejects_excessive_dimensions() -> None:
    with pytest.raises(UaError, match="Dimensions"):
        JsonDecoder().decode_variant({"UaType": int(ua.VariantType.Int32), "Value": [], "Dimensions": [100000000, 2]})
    with pytest.raises(UaError, match="Dimensions"):
        JsonDecoder().decode_variant({"UaType": int(ua.VariantType.Int32), "Value": [1], "Dimensions": 1})
    with pytest.raises(UaError, match="MAX_RESHAPE_ELEMENTS"):
        JsonDecoder().decode_variant(
            {
                "UaType": int(ua.VariantType.Int32),
                "Value": [0] * 1_000_001,
                "Dimensions": [1_000_001, 1],
            }
        )


def test_xml_element_roundtrip() -> None:
    value = ua.Variant(ua.XmlElement("<a/>"), ua.VariantType.XmlElement)
    encoded = JsonEncoder().encode_variant(value)
    assert encoded["Value"] == "<a/>"
    assert JsonDecoder().decode_variant(encoded) == value
    plain = ua.Variant("<a/>", ua.VariantType.XmlElement)
    assert JsonEncoder().encode_variant(plain)["Value"] == "<a/>"
    assert JsonDecoder().decode_variant(JsonEncoder().encode_variant(plain)) == value
    with pytest.raises(UaError):
        JsonDecoder().decode_variant({"UaType": int(ua.VariantType.XmlElement), "Value": 123})


def test_custom_structure_with_nested_custom_types(monkeypatch) -> None:
    class CustomEnum(IntEnum):
        Zero = 0
        One = 1

    inner_id, enum_id = ua.NodeId(50101, 2), ua.NodeId(50102, 2)
    inner = make_structure(
        inner_id,
        "JsonNestedInner",
        ua.StructureDefinition(
            Fields=[ua.StructureField(Name="Number", DataType=ua.NodeId(ua.ObjectIds.Int32), IsOptional=False)]
        ),
    )["JsonNestedInner"]
    monkeypatch.setitem(ua.extension_objects_by_datatype, inner_id, inner)
    monkeypatch.setitem(ua.enums_by_datatype, enum_id, CustomEnum)
    outer = make_structure(
        ua.NodeId(50103, 2),
        "JsonNestedOuter",
        ua.StructureDefinition(
            Fields=[
                ua.StructureField(Name="Inner", DataType=inner_id, IsOptional=False),
                ua.StructureField(Name="Choice", DataType=enum_id, IsOptional=False),
            ]
        ),
    )["JsonNestedOuter"]
    value = outer(Inner=inner(Number=7), Choice=CustomEnum.One)
    for encoding in (JsonEncoding.COMPACT, JsonEncoding.VERBOSE):
        context = JsonContext(encoding)
        encoded = JsonEncoder(context).encode_structure(value)
        assert JsonDecoder(context).decode_structure(outer, encoded) == value


def test_dataset_payload_uses_metadata_type_and_field_mask(monkeypatch) -> None:
    holder_id = ua.NodeId(50104, 2)
    holder = make_structure(
        holder_id,
        "JsonValueHolder",
        ua.StructureDefinition(
            Fields=[
                ua.StructureField(
                    Name="Value",
                    DataType=ua.NodeId(ua.ObjectIds.Int32),
                    IsOptional=False,
                )
            ]
        ),
    )["JsonValueHolder"]
    monkeypatch.setitem(ua.extension_objects_by_datatype, holder_id, holder)
    field = ua.FieldMetaData(
        Name="Holder",
        BuiltInType=int(ua.VariantType.ExtensionObject),
        DataType=holder_id,
        ValueRank=-1,
    )
    decoded = decode_payload({"Holder": {"Value": 42}}, [field])
    assert decoded["Holder"].Value == ua.Variant(holder(Value=42), ua.VariantType.ExtensionObject)

    scalar = ua.FieldMetaData(
        Name="Count",
        BuiltInType=int(ua.VariantType.Int32),
        DataType=ua.NodeId(ua.ObjectIds.Int32),
        ValueRank=-1,
    )
    datavalue = decode_payload(
        {"Count": {"Value": 42, "Status": {"Code": 0x40000000}}},
        [scalar],
        field_mask=ua.DataSetFieldContentMask.StatusCode,
    )["Count"]
    assert datavalue.Value == ua.Variant(42, ua.VariantType.Int32)
    assert datavalue.StatusCode == ua.StatusCode(0x40000000)


def test_decode_field_value_accepts_untyped_variant_wrapper() -> None:
    decoder = JsonDecoder(JsonContext(JsonEncoding.VERBOSE))
    scalar = decoder.decode_field_value({"Value": 42}, ua.VariantType.Int32, ua.NodeId(ua.ObjectIds.Int32), -1)
    assert scalar == ua.Variant(42, ua.VariantType.Int32)

    matrix = decoder.decode_field_value(
        {"Value": [1, 2, 3, 4], "Dimensions": [2, 2]},
        ua.VariantType.Int32,
        ua.NodeId(ua.ObjectIds.Int32),
        -1,
    )
    assert matrix == ua.Variant([[1, 2], [3, 4]], ua.VariantType.Int32, [2, 2], True)


def test_decode_payload_keeps_dimensions_of_datavalue_wrapper() -> None:
    field = ua.FieldMetaData(
        Name="Matrix",
        BuiltInType=int(ua.VariantType.Int32),
        DataType=ua.NodeId(ua.ObjectIds.Int32),
        ValueRank=-1,
    )
    decoded = decode_payload(
        {"Matrix": {"Value": [1, 2, 3, 4], "Dimensions": [2, 2]}},
        [field],
        field_mask=ua.DataSetFieldContentMask.StatusCode,
    )["Matrix"]
    assert decoded.Value == ua.Variant([[1, 2], [3, 4]], ua.VariantType.Int32, [2, 2], True)


def test_datavalue_bit_unwraps_structure_fields_instead_of_defaulting_members() -> None:
    range_field = ua.FieldMetaData(
        Name="r",
        BuiltInType=int(ua.VariantType.ExtensionObject),
        DataType=ua.NodeId(ua.ObjectIds.Range),
        ValueRank=-1,
    )
    decoded = decode_payload(
        {"r": {"Value": {"Low": 1.5, "High": 2.5}, "Status": {"Code": 0x40000000}}},
        [range_field],
        field_mask=ua.DataSetFieldContentMask.StatusCode,
    )["r"]
    assert decoded.Value.Value == ua.Range(Low=1.5, High=2.5)
    assert decoded.StatusCode == ua.StatusCode(0x40000000)

    key_value_field = ua.FieldMetaData(
        Name="kv",
        BuiltInType=int(ua.VariantType.ExtensionObject),
        DataType=ua.NodeId(ua.ObjectIds.KeyValuePair),
        ValueRank=-1,
    )
    decoded_kv = decode_payload(
        {
            "kv": {
                "Value": {
                    "Key": {"Name": "setpoint", "NamespaceIndex": 0},
                    "Value": {"UaType": 11, "Value": 12.5},
                }
            }
        },
        [key_value_field],
        field_mask=ua.DataSetFieldContentMask.StatusCode,
    )["kv"]
    assert decoded_kv.Value.Value == ua.KeyValuePair(
        Key=ua.QualifiedName("setpoint", 0),
        Value=ua.Variant(12.5, ua.VariantType.Double),
    )


def test_datavalue_bit_structure_with_value_member_roundtrips_through_encoder(monkeypatch) -> None:
    holder_id = ua.NodeId(50105, 2)
    holder = make_structure(
        holder_id,
        "JsonValueHolderBit",
        ua.StructureDefinition(
            Fields=[ua.StructureField(Name="Value", DataType=ua.NodeId(ua.ObjectIds.Int32), IsOptional=False)]
        ),
    )["JsonValueHolderBit"]
    monkeypatch.setitem(ua.extension_objects_by_datatype, holder_id, holder)
    field = ua.FieldMetaData(
        Name="Holder",
        BuiltInType=int(ua.VariantType.ExtensionObject),
        DataType=holder_id,
        ValueRank=-1,
    )
    encoder = JsonEncoder(JsonContext(JsonEncoding.VERBOSE))
    encoded = encoder.encode_field_datavalue(
        ua.DataValue(ua.Variant(holder(Value=42), ua.VariantType.ExtensionObject)), field
    )
    assert encoded["Value"] == {"Value": 42}
    decoded = decode_payload({"Holder": encoded}, [field], field_mask=ua.DataSetFieldContentMask.StatusCode)
    assert decoded["Holder"].Value.Value == holder(Value=42)
    bare = decode_payload({"Holder": {"Value": 42}}, [field])
    assert bare["Holder"].Value.Value == holder(Value=42)


def test_decode_headerless_json_uses_reader_masks() -> None:
    message = JsonNetworkMsg(Messages=[_dataset_msg(DS.FieldEncoding1 | DS.FieldEncoding2)])
    encoded = encode_network_message(message, NW.SingleDataSetMessage)
    decoded = decode_message(
        to_bytes(encoded),
        network_mask=NW.SingleDataSetMessage,
        dataset_mask=DS(0),
    )

    assert isinstance(decoded, JsonNetworkMsg)
    assert decoded.has_network_header is False
    assert decoded.Messages[0].RawPayload == {"a": {"UaType": 6, "Value": 1}}


def test_optional_structure_fields_follow_compact_and_verbose_mappings() -> None:
    definition = ua.StructureDefinition(StructureType=ua.StructureType.StructureWithOptionalFields)
    definition.Fields = [
        ua.StructureField(Name="Required", DataType=ua.NodeId(ua.ObjectIds.Int32), IsOptional=False),
        ua.StructureField(Name="Omitted", DataType=ua.NodeId(ua.ObjectIds.Int32), IsOptional=True),
        ua.StructureField(Name="Present", DataType=ua.NodeId(ua.ObjectIds.Int32), IsOptional=True),
    ]
    cls = make_structure(ua.NodeId(50001), "OptionalJsonCodecTest", definition)["OptionalJsonCodecTest"]
    value = cls(Required=ua.Int32(1), Present=ua.Int32(0))

    compact = JsonEncoder(JsonContext(JsonEncoding.COMPACT)).encode_structure(value)
    verbose = JsonEncoder(JsonContext(JsonEncoding.VERBOSE)).encode_structure(value)

    assert compact == {"EncodingMask": 2, "Required": 1}
    assert verbose == {"Required": 1, "Present": 0}
    decoded_compact = JsonDecoder(JsonContext(JsonEncoding.COMPACT)).decode_structure(cls, compact)
    decoded_verbose = JsonDecoder(JsonContext(JsonEncoding.VERBOSE)).decode_structure(cls, verbose)
    assert decoded_compact.Required == 1
    assert decoded_compact.Omitted is None
    assert decoded_compact.Present == 0
    assert decoded_verbose.Omitted is None
    assert decoded_verbose.Present == 0


def test_optional_structure_rejects_inconsistent_encoding_mask() -> None:
    definition = ua.StructureDefinition(StructureType=ua.StructureType.StructureWithOptionalFields)
    definition.Fields = [ua.StructureField(Name="Value", DataType=ua.NodeId(ua.ObjectIds.Int32), IsOptional=True)]
    cls = make_structure(ua.NodeId(50002), "OptionalJsonValidationTest", definition)["OptionalJsonValidationTest"]
    decoder = JsonDecoder(JsonContext(JsonEncoding.COMPACT))

    with pytest.raises(UaError, match="EncodingMask"):
        decoder.decode_structure(cls, {"Value": 1})
    with pytest.raises(UaError, match="bit is clear"):
        decoder.decode_structure(cls, {"EncodingMask": 0, "Value": 1})


def test_union_fields_follow_compact_and_verbose_mappings() -> None:
    definition = ua.StructureDefinition(StructureType=ua.StructureType.Union)
    definition.Fields = [
        ua.StructureField(Name="Count", DataType=ua.NodeId(ua.ObjectIds.Int32)),
        ua.StructureField(Name="Ratio", DataType=ua.NodeId(ua.ObjectIds.Double)),
    ]
    cls = make_structure(ua.NodeId(50003), "UnionJsonCodecTest", definition)["UnionJsonCodecTest"]
    value = cls()
    value.Ratio = ua.Double(2.5)

    compact = JsonEncoder(JsonContext(JsonEncoding.COMPACT)).encode_structure(value)
    verbose = JsonEncoder(JsonContext(JsonEncoding.VERBOSE)).encode_structure(value)

    assert compact == {"SwitchField": 2, "Ratio": 2.5}
    assert verbose == {"Ratio": 2.5}
    decoded_compact = JsonDecoder(JsonContext(JsonEncoding.COMPACT)).decode_structure(cls, compact)
    decoded_verbose = JsonDecoder(JsonContext(JsonEncoding.VERBOSE)).decode_structure(cls, verbose)
    assert decoded_compact.Encoding == 2
    assert decoded_compact.Ratio == 2.5
    assert decoded_verbose.Encoding == 2
    assert decoded_verbose.Ratio == 2.5
    assert JsonEncoder(JsonContext(JsonEncoding.COMPACT)).encode_structure(cls()) == {}


def test_union_rejects_invalid_switch_and_multiple_fields() -> None:
    definition = ua.StructureDefinition(StructureType=ua.StructureType.Union)
    definition.Fields = [ua.StructureField(Name="Count", DataType=ua.NodeId(ua.ObjectIds.Int32))]
    cls = make_structure(ua.NodeId(50004), "UnionJsonValidationTest", definition)["UnionJsonValidationTest"]

    with pytest.raises(UaError, match="SwitchField"):
        JsonDecoder(JsonContext(JsonEncoding.COMPACT)).decode_structure(cls, {"SwitchField": 2, "Count": 1})
    with pytest.raises(UaError, match="at most one"):
        JsonDecoder(JsonContext(JsonEncoding.VERBOSE)).decode_structure(cls, {"Count": 1, "Other": 2})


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


async def test_single_writer_queue_override_reaches_mqtt_sender() -> None:
    pds = await _published_dataset()
    writer = pubsub.DataSetWriter.new_json("W", "Simple", ua.UInt16(1), queue_name="custom/topic")
    group = pubsub.WriterGroup.new_json("G", ua.UInt16(1), writer=[writer])
    publisher = pubsub.PubSub.new(datasets=[pds])
    sender = Mock()
    sender.get_publisher_id.return_value = "P"
    sender.send_json_metadata = AsyncMock()
    sender.send_json_data = AsyncMock()

    await group._generate_json(sender, publisher, {})

    assert sender.send_json_data.await_args.args[1] is writer._cfg
    broker = FakeBroker()
    transport = pubsub.MqttJsonTransport(FakeMqttClient(broker), MqttSettings(), "P")
    await transport.send_json_data(group._cfg, writer._cfg, sender.send_json_data.await_args.args[2])
    assert broker.published[-1].topic == "custom/topic"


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


async def test_published_events_generate_ua_event_dataset_messages() -> None:
    selected_field = ua.SimpleAttributeOperand(
        BrowsePath=[ua.QualifiedName("Message", 0)],
        AttributeId=ua.AttributeIds.Value,
    )
    published_events = pubsub.PublishedEvents.CreateEvents(
        "Events", None, ua.NodeId(ua.ObjectIds.Server), [selected_field]
    )
    event = Event.from_event_fields([selected_field], [ua.Variant("alarm", ua.VariantType.String)])
    writer = pubsub.DataSetWriter.new_json("EventsWriter", "Events", ua.UInt16(1))

    dataset_message = await writer.generate_json_event_dataset(published_events, event, "Pub", "Group")
    encoded = encode_network_message(
        JsonNetworkMsg(Messages=[dataset_message]),
        NW.NetworkMessageHeader | NW.DataSetMessageHeader,
    )

    assert isinstance(encoded, dict)
    assert encoded["Messages"][0]["MessageType"] == "ua-event"
    assert encoded["Messages"][0]["Payload"]["Message"] == {"UaType": 12, "Value": "alarm"}


async def test_published_events_subscribes_and_drains_server_events() -> None:
    class FakeEventSubscription:
        def __init__(self, handler) -> None:
            self.handler = handler
            self.event_filter = None
            self.deleted = False

        async def subscribe_events_with_filter(self, source, event_filter, queuesize=0) -> int:
            self.event_filter = event_filter
            return 1

        async def delete(self) -> None:
            self.deleted = True

    class FakeServer:
        async def create_subscription(self, period, handler, queue_maxsize=0):
            self.subscription = FakeEventSubscription(handler)
            return self.subscription

        async def get_namespace_array(self) -> list[str]:
            return ["http://opcfoundation.org/UA/"]

    selected_field = ua.SimpleAttributeOperand(
        BrowsePath=[ua.QualifiedName("Message", 0)],
        AttributeId=ua.AttributeIds.Value,
    )
    server = FakeServer()
    published_events = pubsub.PublishedEvents.CreateEvents(
        "Events", server, ua.NodeId(ua.ObjectIds.Server), [selected_field]
    )

    await published_events.start()
    event = Event.from_event_fields([selected_field], [ua.Variant("alarm", ua.VariantType.String)])
    await server.subscription.handler.event_notification(event)

    assert server.subscription.event_filter.SelectClauses == [selected_field]
    assert await published_events.drain_events() == [event]
    await published_events.stop()
    assert server.subscription.deleted


async def test_writer_publishes_queued_event_data_as_ua_event() -> None:
    selected_field = ua.SimpleAttributeOperand(
        BrowsePath=[ua.QualifiedName("Message", 0)],
        AttributeId=ua.AttributeIds.Value,
    )
    published_events = pubsub.PublishedEvents.CreateEvents(
        "Events", None, ua.NodeId(ua.ObjectIds.Server), [selected_field]
    )
    event = Event.from_event_fields([selected_field], [ua.Variant("alarm", ua.VariantType.String)])
    source = published_events.get_source()
    await source.event_notification(event)
    writer = pubsub.DataSetWriter.new_json("EventsWriter", "Events", ua.UInt16(1))
    group = pubsub.WriterGroup.new_json("EventsGroup", ua.UInt16(1), writer=[writer])
    publisher = pubsub.PubSub.new(datasets=[published_events])
    sender = Mock()
    sender.get_publisher_id.return_value = "Pub"
    sender.send_json_metadata = AsyncMock()
    sender.send_json_data = AsyncMock()

    await group._generate_json(sender, publisher, {})

    message = sender.send_json_data.await_args.args[2]
    assert message["Messages"][0]["MessageType"] == "ua-event"
    assert message["Messages"][0]["Payload"]["Message"] == {"UaType": 12, "Value": "alarm"}


async def test_json_writer_extracts_promoted_fields_for_mqtt_properties() -> None:
    pds = await _published_dataset()
    pds.dataset._meta.Fields[0].FieldFlags = ua.DataSetFieldFlags.PromotedField
    writer = pubsub.DataSetWriter.new_json("W", "Simple", ua.UInt16(1))

    message = await writer.generate_json_dataset(pds, "Pub", "Group")

    assert message.promoted_fields == {"Int32": (ua.Variant(42, ua.VariantType.Int32), pds.dataset._meta.Fields[0])}


async def test_json_writer_sequence_number_starts_at_zero_and_wraps_at_uint32() -> None:
    """Test that JSON DataSetMessage sequence numbers start at 0 and wrap at 2^32.

    Per OPC UA Part 14 §7.2.3 and §7.2.5.4.1, the SequenceNumber is a UInt32
    that starts at 0 and rolls over from 2^32 - 1 back to 0.
    """
    pds = await _published_dataset()
    writer = pubsub.DataSetWriter.new_json("W", "Simple", ua.UInt16(1))

    msg0 = await writer.generate_json_dataset(pds, "Pub", "Group")
    assert msg0.SequenceNumber == 0

    msg1 = await writer.generate_json_dataset(pds, "Pub", "Group")
    assert msg1.SequenceNumber == 1

    # Simulate reaching the maximum value and cross the rollover boundary
    writer._seq_no = 0xFFFFFFFF
    msg_max = await writer.generate_json_dataset(pds, "Pub", "Group")
    assert msg_max.SequenceNumber == 0xFFFFFFFF

    msg_wrapped = await writer.generate_json_dataset(pds, "Pub", "Group")
    assert msg_wrapped.SequenceNumber == 0
    assert writer._seq_no == 1


async def test_json_event_writer_sequence_number_starts_at_zero() -> None:
    selected_field = ua.SimpleAttributeOperand(
        BrowsePath=[ua.QualifiedName("Message", 0)],
        AttributeId=ua.AttributeIds.Value,
    )
    published_events = pubsub.PublishedEvents.CreateEvents(
        "Events", None, ua.NodeId(ua.ObjectIds.Server), [selected_field]
    )
    event = Event.from_event_fields([selected_field], [ua.Variant("alarm", ua.VariantType.String)])
    writer = pubsub.DataSetWriter.new_json("EventsWriter", "Events", ua.UInt16(1))

    msg0 = await writer.generate_json_event_dataset(published_events, event, "Pub", "Group")
    assert msg0.SequenceNumber == 0

    msg1 = await writer.generate_json_event_dataset(published_events, event, "Pub", "Group")
    assert msg1.SequenceNumber == 1


async def test_writer_splits_promoted_fields_into_single_dataset_network_messages() -> None:
    first = await _published_dataset("First")
    second = await _published_dataset("Second")
    first.dataset._meta.Fields[0].FieldFlags = ua.DataSetFieldFlags.PromotedField
    writers = [
        pubsub.DataSetWriter.new_json("W1", "First", ua.UInt16(1)),
        pubsub.DataSetWriter.new_json("W2", "Second", ua.UInt16(2)),
    ]
    group = pubsub.WriterGroup.new_json("G", ua.UInt16(1), writer=writers)
    publisher = pubsub.PubSub.new(datasets=[first, second])
    sender = Mock()
    sender.get_publisher_id.return_value = "P"
    sender.send_json_metadata = AsyncMock()
    sender.send_json_data = AsyncMock()

    await group._generate_json(sender, publisher, {})

    assert len(sender.send_json_data.await_args_list) == 2
    assert all(len(call.args[2]["Messages"]) == 1 for call in sender.send_json_data.await_args_list)
    promoted_calls = [call for call in sender.send_json_data.await_args_list if call.args[3]]
    assert len(promoted_calls) == 1
    assert promoted_calls[0].args[3] == {"Int32": (ua.Variant(42, ua.VariantType.Int32), first.dataset._meta.Fields[0])}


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
    assert encoded[0]["Status"] == {}
    assert encoded[0]["Payload"]["String"]["Status"]["Code"] == uncertain.value


async def test_dataset_message_status_is_mask_gated() -> None:
    mask = DS.FieldEncoding1 | DS.FieldEncoding2 | DS.DataSetWriterId
    msg_with = JsonDataSetMsg(
        DataSetWriterId=1,
        Status=ua.StatusCode(ua.StatusCodes.UncertainLastUsableValue),
        content_mask=mask | DS.Status,
    )
    msg_without = JsonDataSetMsg(
        DataSetWriterId=1,
        Status=ua.StatusCode(ua.StatusCodes.UncertainLastUsableValue),
        content_mask=mask,
    )

    encoded_with = encode_network_message(JsonNetworkMsg(Messages=[msg_with]), NW.DataSetMessageHeader)
    encoded_without = encode_network_message(JsonNetworkMsg(Messages=[msg_without]), NW.DataSetMessageHeader)

    assert isinstance(encoded_with, list) and isinstance(encoded_without, list)
    assert encoded_with[0]["Status"]["Code"] == ua.StatusCodes.UncertainLastUsableValue
    assert "Status" not in encoded_without[0]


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


def test_connection_message_includes_writer_groups_and_strips_properties() -> None:
    connection = ua.PubSubConnectionDataType(
        Name="PublisherConnection",
        PublisherId=ua.Variant("Publisher", ua.VariantType.String),
        ConnectionProperties=[
            ua.KeyValuePair(ua.QualifiedName("secret", 0), ua.Variant("ignored", ua.VariantType.String))
        ],
        ReaderGroups=[ua.ReaderGroupDataType(Name="IgnoredReaderGroup")],
        WriterGroups=[
            ua.WriterGroupDataType(
                Name="Group",
                GroupProperties=[
                    ua.KeyValuePair(ua.QualifiedName("secret", 0), ua.Variant("ignored", ua.VariantType.String))
                ],
                DataSetWriters=[
                    ua.DataSetWriterDataType(
                        Name="Writer",
                        DataSetWriterProperties=[
                            ua.KeyValuePair(ua.QualifiedName("secret", 0), ua.Variant("ignored", ua.VariantType.String))
                        ],
                    )
                ],
            )
        ],
    )

    encoded = encode_connection_message(JsonConnectionMsg("Publisher", connection))
    decoded = decode_message(to_bytes(encoded))

    assert isinstance(decoded, JsonConnectionMsg)
    assert decoded.Connection.Name == "PublisherConnection"
    assert [group.Name for group in decoded.Connection.WriterGroups] == ["Group"]
    assert [writer.Name for writer in decoded.Connection.WriterGroups[0].DataSetWriters] == ["Writer"]
    assert decoded.Connection.ReaderGroups == []
    assert decoded.Connection.ConnectionProperties == []
    assert decoded.Connection.WriterGroups[0].GroupProperties == []
    assert decoded.Connection.WriterGroups[0].DataSetWriters[0].DataSetWriterProperties == []
    assert decoded.Connection.Address.NetworkInterface is None


def test_connection_message_preserves_broker_transport_subtypes() -> None:
    connection = ua.PubSubConnectionDataType(
        Name="c",
        PublisherId=ua.Variant("Pub", ua.VariantType.String),
        WriterGroups=[
            ua.WriterGroupDataType(
                Name="G",
                TransportSettings=ua.BrokerWriterGroupTransportDataType(QueueName="custom/request"),
                DataSetWriters=[
                    ua.DataSetWriterDataType(
                        Name="W",
                        TransportSettings=ua.BrokerDataSetWriterTransportDataType(MetaDataQueueName="custom/meta"),
                    )
                ],
            )
        ],
    )
    decoded = decode_message(to_bytes(encode_connection_message(JsonConnectionMsg("Pub", connection))))

    assert isinstance(decoded, JsonConnectionMsg)
    group = decoded.Connection.WriterGroups[0]
    assert isinstance(group.TransportSettings, ua.BrokerWriterGroupTransportDataType)
    assert group.TransportSettings.QueueName == "custom/request"
    writer = group.DataSetWriters[0]
    assert isinstance(writer.TransportSettings, ua.BrokerDataSetWriterTransportDataType)
    assert writer.TransportSettings.MetaDataQueueName == "custom/meta"


def test_from_key_value_accepts_literal_table_201_names() -> None:
    properties = [
        ua.KeyValuePair(ua.QualifiedName("MqttVersion", 0), ua.Variant("5.0", ua.VariantType.String)),
        ua.KeyValuePair(ua.QualifiedName("MqttTopicPrefix", 0), ua.Variant("plant", ua.VariantType.String)),
        ua.KeyValuePair(ua.QualifiedName("ClientID", 0), ua.Variant("client", ua.VariantType.String)),
    ]

    restored = MqttSettings.from_key_value("mqtt://localhost:1883", properties)

    assert restored.mqtt_version == "5.0"
    assert restored.prefix == "plant"
    assert restored.client_id == "client"


async def test_mqtt311_connection_options_discard_non_clientid_properties() -> None:
    settings = MqttSettings(
        mqtt_version="3.1.1",
        client_id="client",
        connection_properties=[
            ua.KeyValuePair(ua.QualifiedName("connection-ReceiveMaximum", 0), ua.Variant(10, ua.VariantType.UInt16)),
            ua.KeyValuePair(ua.QualifiedName("connection-Custom", 0), ua.Variant("value", ua.VariantType.String)),
        ],
    )
    transport = pubsub.MqttJsonTransport(FakeMqttClient(FakeBroker()), settings, "Pub")

    options = await transport._connection_options()

    assert options.client_id == "client"
    assert options.properties == {}


def test_json_writer_group_validates_keepalive_time() -> None:
    group = pubsub.WriterGroup.new_json(
        "G", 1, publishing_interval=ua.Duration(1000), keep_alive_time=ua.Duration(5000)
    )
    assert group._cfg.KeepAliveTime == 5000
    with pytest.raises(UaError, match="KeepAliveTime"):
        pubsub.WriterGroup.new_json("G", 1, publishing_interval=ua.Duration(1000), keep_alive_time=ua.Duration(500))
    pubsub.WriterGroup.new_json("G", 1, publishing_interval=ua.Duration(1000))


async def test_json_writer_group_start_rejects_invalid_keepalive() -> None:
    cfg = ua.WriterGroupDataType(
        Name="G",
        PublishingInterval=ua.Duration(1000),
        KeepAliveTime=ua.Duration(500),
        MessageSettings=ua.JsonWriterGroupMessageDataType(),
    )
    group = pubsub.WriterGroup(cfg)
    con = pubsub.PubSubConnection.mqtt_json("pub", "Pub", FakeMqttClient(FakeBroker()), writer_groups=[group])
    with pytest.raises(UaError, match="KeepAliveTime"):
        await con.start()


async def test_json_writer_group_start_rejects_qos_override_without_queue_name() -> None:
    # 6.4.2.5.4: the check must also cover writers loaded from a configuration
    writer_cfg = ua.DataSetWriterDataType(
        Name="W",
        TransportSettings=ua.BrokerDataSetWriterTransportDataType(
            RequestedDeliveryGuarantee=ua.BrokerTransportQualityOfService.AtLeastOnce,
        ),
    )
    cfg = ua.WriterGroupDataType(
        Name="G",
        MessageSettings=ua.JsonWriterGroupMessageDataType(),
        DataSetWriters=[writer_cfg],
    )
    group = pubsub.WriterGroup(cfg)
    con = pubsub.PubSubConnection.mqtt_json("pub", "Pub", FakeMqttClient(FakeBroker()), writer_groups=[group])
    with pytest.raises(UaError, match="QueueName"):
        await con.start()


async def test_json_writer_group_start_accepts_int_not_specified_qos() -> None:
    writer_cfg = ua.DataSetWriterDataType(
        Name="W",
        TransportSettings=ua.BrokerDataSetWriterTransportDataType(RequestedDeliveryGuarantee=0),
    )
    cfg = ua.WriterGroupDataType(
        Name="G",
        MessageSettings=ua.JsonWriterGroupMessageDataType(),
        DataSetWriters=[writer_cfg],
    )
    group = pubsub.WriterGroup(cfg)
    con = pubsub.PubSubConnection.mqtt_json("pub", "Pub", FakeMqttClient(FakeBroker()), writer_groups=[group])
    ps = pubsub.PubSub()
    await ps.add_connection(con)
    async with ps:
        pass


class _StopLoop(Exception):
    pass


async def _writer_group_delays(monkeypatch, fail: bool, cycles: int) -> list[float]:
    """Run a WriterGroup loop whose publish outcome is patched, record the sleep delays"""
    group = pubsub.WriterGroup(
        ua.WriterGroupDataType(
            Name="G",
            PublishingInterval=ua.Duration(100),
            MessageSettings=ua.JsonWriterGroupMessageDataType(),
        )
    )

    async def generate(sender: Mock, ps: Mock, versions: dict[int, tuple[int, int]]) -> None:
        if fail:
            raise UaError("boom")

    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) >= cycles:
            raise _StopLoop()

    with monkeypatch.context() as mp:
        mp.setattr(group, "_generate_json", generate)
        mp.setattr(asyncio, "sleep", fake_sleep)
        with pytest.raises(_StopLoop):
            await group.run(Mock(), Mock())
    return delays


async def test_writer_group_retries_at_the_publishing_interval(monkeypatch) -> None:
    delays = await _writer_group_delays(monkeypatch, fail=False, cycles=3)

    assert delays == [0.1, 0.1, 0.1]


async def test_writer_group_backs_off_on_repeated_failures(monkeypatch) -> None:
    delays = await _writer_group_delays(monkeypatch, fail=True, cycles=5)

    assert delays == [0.1, 0.2, 0.4, 0.8, 1.6]


def test_metadata_message_roundtrip() -> None:
    meta = ua.DataSetMetaDataType(Name="x", Fields=[ua.FieldMetaData(Name="a", BuiltInType=6, DataType=ua.NodeId(6))])
    msg = JsonMetaDataMsg("p", 7, "g", "w", meta)
    decoded = decode_message(to_bytes(encode_metadata_message(msg)))
    assert isinstance(decoded, JsonMetaDataMsg)
    assert decoded.MetaData == meta
    assert decoded.DataSetWriterId == 7


def test_application_and_endpoints_discovery_message_roundtrips() -> None:
    description = ua.ApplicationDescription(
        ApplicationUri="urn:example:publisher",
        ProductUri="urn:example:product",
        ApplicationName=ua.LocalizedText("Publisher"),
    )
    endpoint = ua.EndpointDescription(EndpointUrl="opc.tcp://localhost:4840", Server=description)
    application = JsonApplicationMsg("publisher", description, ["PubSub"])
    endpoints = JsonEndpointsMsg("publisher", [endpoint])

    decoded_application = decode_message(to_bytes(encode_application_message(application)))
    decoded_endpoints = decode_message(to_bytes(encode_endpoints_message(endpoints)))

    assert isinstance(decoded_application, JsonApplicationMsg)
    assert decoded_application.Description == description
    assert decoded_application.ServerCapabilities == ["PubSub"]
    assert isinstance(decoded_endpoints, JsonEndpointsMsg)
    assert decoded_endpoints.Endpoints == [endpoint]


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


async def test_headerless_reader_matches_data_topic_to_writer_metadata() -> None:
    broker = FakeBroker()
    client = FakeMqttClient(broker)
    sink = Sink()
    field = ua.FieldMetaData(
        Name="Count",
        BuiltInType=int(ua.VariantType.Int32),
        DataType=ua.NodeId(ua.ObjectIds.Int32),
        ValueRank=-1,
    )
    meta = ua.DataSetMetaDataType(Name="D", Fields=[field])
    reader = pubsub.DataSetReader.new_json(
        ua.Variant("Pub", ua.VariantType.String),
        ua.UInt16(1),
        meta=pubsub.DataSetMeta(meta),
        subscribed=sink,
        network_mask=NW.SingleDataSetMessage,
    )
    connection = pubsub.PubSubConnection.mqtt_json("sub", "Sub", client)
    settings = MqttSettings()
    transport = pubsub.MqttJsonTransport(client, settings, "Sub")
    await connection._subscribe_reader(transport, settings, "Pub", reader)

    for writer_id, writer_name in ((1, "W1"), (2, "W2")):
        message = JsonMetaDataMsg("Pub", writer_id, "G", writer_name, meta)
        topic = f"opcua/json/metadata/Pub/G/{writer_name}"
        await broker.deliver(MqttMessage(topic, to_bytes(encode_metadata_message(message))))

    await broker.deliver(MqttMessage("opcua/json/data/Pub/G", to_bytes({"Count": 10})))
    assert "Count" not in sink.values

    await broker.deliver(MqttMessage("opcua/json/data/Pub/G/W1", to_bytes({"Count": 42})))
    assert sink.values["Count"].Value == ua.Variant(42, ua.VariantType.Int32)


async def test_headerless_reader_matches_wildcard_queue_filter_from_metadata() -> None:
    broker = FakeBroker()
    client = FakeMqttClient(broker)
    sink = Sink()
    field = ua.FieldMetaData(
        Name="Count",
        BuiltInType=int(ua.VariantType.Int32),
        DataType=ua.NodeId(ua.ObjectIds.Int32),
        ValueRank=-1,
    )
    meta = ua.DataSetMetaDataType(Name="D", Fields=[field])
    reader = pubsub.DataSetReader.new_json(
        ua.Variant("Pub", ua.VariantType.String),
        ua.UInt16(1),
        meta=pubsub.DataSetMeta(meta),
        subscribed=sink,
        network_mask=NW.SingleDataSetMessage,
        queue_name="custom/data/#",
    )
    connection = pubsub.PubSubConnection.mqtt_json("sub", "Sub", client)
    settings = MqttSettings()
    transport = pubsub.MqttJsonTransport(client, settings, "Sub")
    await connection._subscribe_reader(transport, settings, "Pub", reader)

    await broker.deliver(MqttMessage("custom/data/x", to_bytes({"Count": 7})))
    assert "Count" not in sink.values

    message = JsonMetaDataMsg("Pub", 1, "G", "W1", meta)
    await broker.deliver(MqttMessage("opcua/json/metadata/Pub/G/W1", to_bytes(encode_metadata_message(message))))

    await broker.deliver(MqttMessage("custom/data/x", to_bytes({"Count": 42})))
    assert sink.values["Count"].Value == ua.Variant(42, ua.VariantType.Int32)


async def test_headerless_reader_drops_writer_level_topics_without_metadata(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # the reader knows its writer id but not the writer name, so a <pub>/<group>/<writer>
    # topic cannot be attributed to it; it must drop them (wrong data is worse than none)
    broker = FakeBroker()
    client = FakeMqttClient(broker)
    sink = Sink()
    field = ua.FieldMetaData(
        Name="Count",
        BuiltInType=int(ua.VariantType.Int32),
        DataType=ua.NodeId(ua.ObjectIds.Int32),
        ValueRank=-1,
    )
    meta = ua.DataSetMetaDataType(Name="D", Fields=[field])
    reader = pubsub.DataSetReader.new_json(
        ua.Variant("Pub", ua.VariantType.String),
        ua.UInt16(1),
        meta=pubsub.DataSetMeta(meta),
        subscribed=sink,
        network_mask=NW.SingleDataSetMessage,
    )
    connection = pubsub.PubSubConnection.mqtt_json("sub", "Sub", client)
    settings = MqttSettings()
    transport = pubsub.MqttJsonTransport(client, settings, "Sub")
    await connection._subscribe_reader(transport, settings, "Pub", reader)

    with caplog.at_level(logging.WARNING):
        await broker.deliver(MqttMessage("opcua/json/data/Pub/G/W1", to_bytes({"Count": 1})))
        await broker.deliver(MqttMessage("opcua/json/data/Pub/G/W2", to_bytes({"Count": 2})))
        await broker.deliver(MqttMessage("opcua/json/data/Pub/Other/W1", to_bytes({"Count": 3})))
    assert "Count" not in sink.values
    assert sum("headerless" in record.getMessage() for record in caplog.records) == 3


async def test_headerless_reader_drops_and_logs_unmapped_topics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    broker = FakeBroker()
    client = FakeMqttClient(broker)
    sink = Sink()
    field = ua.FieldMetaData(
        Name="Count",
        BuiltInType=int(ua.VariantType.Int32),
        DataType=ua.NodeId(ua.ObjectIds.Int32),
        ValueRank=-1,
    )
    meta = ua.DataSetMetaDataType(Name="D", Fields=[field])
    reader = pubsub.DataSetReader.new_json(
        ua.Variant("Pub", ua.VariantType.String),
        ua.UInt16(1),
        meta=pubsub.DataSetMeta(meta),
        subscribed=sink,
        network_mask=NW.SingleDataSetMessage,
    )
    connection = pubsub.PubSubConnection.mqtt_json("sub", "Sub", client)
    settings = MqttSettings()
    transport = pubsub.MqttJsonTransport(client, settings, "Sub")
    await connection._subscribe_reader(transport, settings, "Pub", reader)

    with caplog.at_level(logging.WARNING):
        await broker.deliver(MqttMessage("opcua/json/data/Pub/G", to_bytes({"Count": 1})))
        await broker.deliver(MqttMessage("opcua/json/data/Pub/G/W1/extra", to_bytes({"Count": 2})))
    assert "Count" not in sink.values
    assert sum("headerless" in record.getMessage() for record in caplog.records) == 2
    await broker.deliver(MqttMessage("opcua/json/data/Pub/G", to_bytes({"Count": 3})))
    assert sum("headerless" in record.getMessage() for record in caplog.records) == 2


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


async def test_subscriber_decodes_mqtt_promoted_fields_using_dataset_metadata() -> None:
    sink = Sink()
    field = ua.FieldMetaData(
        Name="Count",
        FieldFlags=ua.DataSetFieldFlags.PromotedField,
        BuiltInType=int(ua.VariantType.Int32),
        DataType=ua.NodeId(ua.ObjectIds.Int32),
        ValueRank=-1,
    )
    metadata = pubsub.DataSetMeta(ua.DataSetMetaDataType(Name="D", Fields=[field]))
    reader = pubsub.DataSetReader.new_json(
        ua.Variant("Pub", ua.VariantType.String), ua.UInt16(1), meta=metadata, subscribed=sink
    )
    transport = pubsub.MqttJsonTransport(FakeMqttClient(FakeBroker()), MqttSettings(), "Sub")
    incoming = MqttMessage(
        "opcua/json/data/Pub/G",
        to_bytes(
            {
                "MessageId": "id",
                "MessageType": "ua-data",
                "Messages": [{"DataSetWriterId": 1, "MessageType": "ua-keyframe", "Payload": {}}],
            }
        ),
        content_type=CONTENT_TYPE_JSON,
        user_properties={"UAMessageType": "ua-data", "Count": json.dumps({"UaType": 6, "Value": 42})},
    )
    decoded = transport.decode(incoming)

    assert isinstance(decoded, JsonNetworkMsg)
    await reader.handle_json_message(decoded)

    assert sink.values["Count"].Value == ua.Variant(42, ua.VariantType.Int32)


async def test_mqtt5_maps_promoted_fields_to_user_properties() -> None:
    broker = FakeBroker()
    transport = pubsub.MqttJsonTransport(FakeMqttClient(broker), MqttSettings(), "Pub")
    group = pubsub.WriterGroup.new_json("G", ua.UInt16(1))
    writer = pubsub.DataSetWriter.new_json("W", "D", ua.UInt16(1))
    promoted = {
        "StringValue": (
            ua.Variant("text", ua.VariantType.String),
            ua.FieldMetaData(Name="StringValue", BuiltInType=int(ua.VariantType.String), ValueRank=-1),
        ),
        "NumberValue": (
            ua.Variant(42, ua.VariantType.Int32),
            ua.FieldMetaData(Name="NumberValue", BuiltInType=int(ua.VariantType.Int32), ValueRank=-1),
        ),
    }

    await transport.send_json_data(group._cfg, writer._cfg, {"MessageType": "ua-data"}, promoted)

    published = broker.published[-1]
    assert published.user_properties["UAMessageType"] == "ua-data"
    assert published.user_properties["StringValue"] == "text"
    assert json.loads(published.user_properties["NumberValue"]) == {"UaType": 6, "Value": 42}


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


async def test_application_and_endpoint_announcements_are_retained() -> None:
    broker = FakeBroker()
    client = FakeMqttClient(broker)
    description = ua.ApplicationDescription(
        ApplicationUri="urn:example:publisher",
        ProductUri="urn:example:product",
        ApplicationName=ua.LocalizedText("Publisher"),
    )
    endpoint = ua.EndpointDescription(EndpointUrl="opc.tcp://localhost:4840", Server=description)
    transport = pubsub.MqttJsonTransport(client, MqttSettings(), "Pub")

    await transport.start(application=description, endpoints=[endpoint])

    application = broker.retained["opcua/json/application/Pub"]
    endpoints = broker.retained["opcua/json/endpoints/Pub"]
    assert application.retain and endpoints.retain
    assert isinstance(decode_message(application.payload), JsonApplicationMsg)
    assert isinstance(decode_message(endpoints.payload), JsonEndpointsMsg)
    await transport.stop()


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
        "pub", "PubA", client, settings=MqttSettings(announce_connection=True, mqtt_version="3.1.1")
    )
    publisher = pubsub.PubSub.new(connections=[connection])

    async with publisher:
        pass

    assert broker.retained == {}


async def test_persistent_topic_registry_clears_stale_custom_metadata_topic(tmp_path) -> None:
    store = JsonFileRetainedTopicStore(tmp_path)
    key = "mqtt://localhost:1883\0PubA"
    stale_topic = "legacy/custom/metadata"
    await store.save(key, {stale_topic})
    broker = FakeBroker()
    broker.retained[stale_topic] = MqttMessage(stale_topic, b"{}", retain=True)
    client = FakeMqttClient(broker)
    settings = MqttSettings(retained_topic_store=store)
    transport = pubsub.MqttJsonTransport(client, settings, "PubA")

    await transport.start()

    assert stale_topic not in broker.retained
    await transport.stop()
    assert stale_topic not in await store.load(key)


async def test_custom_mqtt5_expiry_is_refreshed_before_it_expires() -> None:
    broker = FakeBroker()
    transport = pubsub.MqttJsonTransport(FakeMqttClient(broker), MqttSettings(metadata_expiry=30), "Pub")
    group = pubsub.WriterGroup.new_json("G", ua.UInt16(1))
    writer = pubsub.DataSetWriter.new_json("W", "D", ua.UInt16(1))
    writer._cfg.DataSetWriterProperties = [
        ua.KeyValuePair(ua.QualifiedName("message-MessageExpiryInterval", 0), ua.Variant(1, ua.VariantType.UInt32))
    ]
    metadata = JsonMetaDataMsg("Pub", 1, "G", "W", ua.DataSetMetaDataType(Name="D"))

    await transport.start(retained_topics={"opcua/json/metadata/Pub/G/W"})
    await transport.send_json_metadata(group._cfg, writer._cfg, metadata)
    await asyncio.sleep(0.6)

    retained_metadata = [message for message in broker.published if message.topic.endswith("/metadata/Pub/G/W")]
    assert len(retained_metadata) >= 2
    assert [(message.topic, message.message_expiry) for message in retained_metadata] == [
        ("opcua/json/metadata/Pub/G/W", 1)
    ] * len(retained_metadata)
    assert all(message.retain for message in retained_metadata)
    await transport.stop()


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
    assert client.will is not None
    assert json.loads(client.will.payload)["Status"] == ua.PubSubState.Error
    assert json.loads(client.will.payload)["IsCyclic"] is False
    assert client.will.retain
    assert cyclic
    assert "Timestamp" in cyclic[0]
    assert "NextReportTime" in cyclic[0]


async def test_connection_registers_error_will_without_cyclic_status() -> None:
    broker = FakeBroker()
    client = FakeMqttClient(broker)
    connection = pubsub.PubSubConnection.mqtt_json("pub", "PubA", client)
    publisher = pubsub.PubSub.new(connections=[connection])

    async with publisher:
        await asyncio.sleep(0.01)

    assert client.will is not None
    assert client.will.topic == "opcua/json/status/PubA"
    assert client.will.retain
    assert json.loads(client.will.payload)["Status"] == ua.PubSubState.Error
    assert json.loads(client.will.payload)["IsCyclic"] is False


async def test_start_without_client_fails() -> None:
    cfg = ua.PubSubConnectionDataType(
        Name="c",
        PublisherId=ua.Variant("p", ua.VariantType.String),
        TransportProfileUri="http://opcfoundation.org/UA-Profile/Transport/pubsub-mqtt-json",
    )
    con = pubsub.PubSubConnection(cfg)
    with pytest.raises(UaError):
        await con.start()


class _CountingSink:
    def __init__(self) -> None:
        self.deliveries = 0

    async def on_dataset_received(self, meta: pubsub.DataSetMeta, fields: list[pubsub.DataSetValue]) -> None:
        self.deliveries += 1

    async def on_state_change(self, meta: pubsub.DataSetMeta, state: ua.PubSubState) -> None:
        pass


def _seq_reader(sink: _CountingSink, dataset_writer_id: int = 1, publisher: str | None = "Pub") -> pubsub.DataSetReader:
    publisher_id = (
        ua.Variant(publisher, ua.VariantType.String)
        if publisher is not None
        else ua.Variant(None, ua.VariantType.String)
    )
    return pubsub.DataSetReader.new_json(
        publisher_id,
        ua.UInt16(dataset_writer_id),
        meta=pubsub.DataSetMeta(ua.DataSetMetaDataType(Name="D")),
        subscribed=sink,
    )


def _seq_message(
    writer_id: int | None, sequence: int | None, publisher: str = "Pub", keepalive: bool = False
) -> JsonNetworkMsg:
    return JsonNetworkMsg(
        PublisherId=publisher,
        Messages=[
            JsonDataSetMsg(
                DataSetWriterId=writer_id,
                SequenceNumber=sequence,
                RawPayload=None if keepalive else {},
            )
        ],
    )


def test_classify_sequence_follows_the_newness_rule() -> None:
    assert classify_sequence(0, None, 0x10000) == "new"
    assert classify_sequence(7, 7, 0x10000) == "duplicate"
    assert classify_sequence(8, 7, 0x10000) == "new"
    assert classify_sequence(9, 7, 0x10000) == "new"
    # Table 152: newer up to 2^(N-2) ahead, beyond that invalid, behind is old
    assert classify_sequence(7 + 0x4000, 7, 0x10000) == "new"
    assert classify_sequence(7 + 0x4001, 7, 0x10000) == "invalid"
    assert classify_sequence(6, 7, 0x10000) == "old"
    assert classify_sequence(7 - 0x3FFE, 7, 0x10000) == "old"
    assert classify_sequence(7 - 0x3FFF, 7, 0x10000) == "invalid"
    # rollover: 0 follows 0xFFFF, stale messages stay stale across it
    assert classify_sequence(1, 0xFFFF, 0x10000) == "new"
    assert classify_sequence(0, 0xFFFF, 0x10000) == "new"
    assert classify_sequence(0xFFFD, 0, 0x10000) == "old"
    assert classify_sequence(2**32 - 1, 2**32 - 2, 0x100000000) == "new"
    assert classify_sequence(0, 1, 0x100000000) == "old"


async def test_json_reader_drops_duplicate_and_stale_messages() -> None:
    sink = _CountingSink()
    reader = _seq_reader(sink)
    for sequence in (0, 1, 1, 2, 1, 3):
        await reader.handle_json_message(_seq_message(1, sequence))
    assert sink.deliveries == 4


async def test_json_reader_accepts_uint32_sequence_rollover() -> None:
    sink = _CountingSink()
    reader = _seq_reader(sink)
    for sequence in (2**32 - 2, 2**32 - 1, 0, 2**32 - 2):
        await reader.handle_json_message(_seq_message(1, sequence))
    assert sink.deliveries == 3


async def test_json_reader_ignores_messages_beyond_the_newness_window() -> None:
    sink = _CountingSink()
    reader = _seq_reader(sink)
    await reader.handle_json_message(_seq_message(1, 0))
    await reader.handle_json_message(_seq_message(1, 2**30 + 1))
    await reader.handle_json_message(_seq_message(1, 1))
    assert sink.deliveries == 2


async def test_json_reader_discards_sequence_records_after_two_timeouts() -> None:
    sink = _CountingSink()
    reader = _seq_reader(sink)
    reader._cfg.MessageReceiveTimeout = 30
    await reader.start()
    try:
        await reader.handle_json_message(_seq_message(1, 5))
        assert sink.deliveries == 1
        # wait for the two missed receive timeouts to discard the records
        deadline = asyncio.get_running_loop().time() + 2
        while reader._seq_state and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        assert not reader._seq_state
        # the records are discarded, the message is new again
        await reader.handle_json_message(_seq_message(1, 5))
        assert sink.deliveries == 2
    finally:
        await reader.stop()


async def test_json_reader_tracks_dataset_writers_separately() -> None:
    sink = _CountingSink()
    reader = _seq_reader(sink, dataset_writer_id=0)
    await reader.handle_json_message(_seq_message(1, 0))
    await reader.handle_json_message(_seq_message(2, 0))
    await reader.handle_json_message(_seq_message(1, 1))
    await reader.handle_json_message(_seq_message(1, 1))
    await reader.handle_json_message(_seq_message(2, 1))
    assert sink.deliveries == 4


async def test_json_reader_tracks_publishers_separately() -> None:
    sink = _CountingSink()
    reader = _seq_reader(sink, publisher=None)
    await reader.handle_json_message(_seq_message(1, 0, publisher="PubA"))
    await reader.handle_json_message(_seq_message(1, 0, publisher="PubB"))
    await reader.handle_json_message(_seq_message(1, 0, publisher="PubA"))
    await reader.handle_json_message(_seq_message(1, 1, publisher="PubA"))
    assert sink.deliveries == 3


async def test_json_reader_passes_through_messages_without_sequence_number() -> None:
    sink = _CountingSink()
    reader = _seq_reader(sink)
    for _ in range(3):
        await reader.handle_json_message(_seq_message(1, None))
    assert sink.deliveries == 3


async def test_json_reader_passes_through_messages_without_writer_id() -> None:
    sink = _CountingSink()
    reader = _seq_reader(sink)
    for _ in range(3):
        await reader.handle_json_message(_seq_message(None, 5))
    assert sink.deliveries == 3


async def test_json_reader_keepalives_do_not_affect_sequence_state() -> None:
    sink = _CountingSink()
    reader = _seq_reader(sink)
    await reader.handle_json_message(_seq_message(1, 0))
    await reader.handle_json_message(_seq_message(1, 1, keepalive=True))
    await reader.handle_json_message(_seq_message(1, 1))
    assert sink.deliveries == 2


async def test_json_reader_timeout_event_is_only_set_for_accepted_messages() -> None:
    sink = _CountingSink()
    reader = _seq_reader(sink)
    reader._cfg.MessageReceiveTimeout = 100
    await reader.start()
    try:
        await reader.handle_json_message(_seq_message(1, 5))
        assert reader.timeout_ev is not None
        assert reader.timeout_ev.is_set()
        # let the timeout task consume the event
        await asyncio.sleep(0)
        assert not reader.timeout_ev.is_set()
        # a dropped duplicate must not reset the receive timeout
        await reader.handle_json_message(_seq_message(1, 5))
        assert not reader.timeout_ev.is_set()
    finally:
        await reader.stop()


async def test_json_reader_resyncs_the_sequence_record_on_an_invalid_message() -> None:
    sink = _CountingSink()
    reader = _seq_reader(sink)
    await reader.handle_json_message(_seq_message(1, 5))
    # beyond the newness window but inside the modulus: invalid (Table 152)
    await reader.handle_json_message(_seq_message(1, 5 + 2**30 + 1))
    assert sink.deliveries == 1
    # the record was discarded, so the repeated sequence number is accepted again
    await reader.handle_json_message(_seq_message(1, 5))
    assert sink.deliveries == 2


async def test_json_reader_keepalives_reset_the_receive_timeout() -> None:
    sink = _CountingSink()
    reader = _seq_reader(sink)
    reader._cfg.MessageReceiveTimeout = 100
    await reader.start()
    try:
        await reader.handle_json_message(_seq_message(1, 1, keepalive=True))
        assert reader.timeout_ev is not None
        assert reader.timeout_ev.is_set()
        assert sink.deliveries == 0
    finally:
        await reader.stop()


async def test_json_reader_start_resets_sequence_state() -> None:
    sink = _CountingSink()
    reader = _seq_reader(sink)
    await reader.handle_json_message(_seq_message(1, 0))
    await reader.start()
    try:
        await reader.handle_json_message(_seq_message(1, 0))
        assert sink.deliveries == 2
    finally:
        await reader.stop()


async def test_json_reader_resets_the_sequence_record_after_repeated_rejects() -> None:
    sink = _CountingSink()
    reader = _seq_reader(sink)
    await reader.handle_json_message(_seq_message(1, 100))
    # a restarted publisher that restarts below the stale record is dropped until the
    # consecutive-reject heuristic resets the record (a publisher restarting at 0
    # with MessageReceiveTimeout == 0 never reaches the two-timeout discard)
    for sequence in range(16):
        await reader.handle_json_message(_seq_message(1, sequence))
    assert sink.deliveries == 1
    # the record was discarded, so the next message is accepted again
    await reader.handle_json_message(_seq_message(1, 16))
    assert sink.deliveries == 2


def _action_metadata() -> JsonActionMetaDataMsg:
    request_field = ua.FieldMetaData(
        Name="Value", BuiltInType=int(ua.VariantType.Int32), DataType=ua.NodeId(ua.ObjectIds.Int32), ValueRank=-1
    )
    response_field = ua.FieldMetaData(
        Name="Result", BuiltInType=int(ua.VariantType.Int32), DataType=ua.NodeId(ua.ObjectIds.Int32), ValueRank=-1
    )
    return JsonActionMetaDataMsg(
        PublisherId="Responder",
        DataSetWriterId=2,
        DataSetWriterName="ActionWriter",
        ActionTargets=[ua.ActionTargetDataType(ActionTargetId=3, Name="Double")],
        Request=ua.DataSetMetaDataType(Name="Action", Fields=[request_field]),
        Response=ua.DataSetMetaDataType(Name="Action", Fields=[response_field]),
    )


async def _double_action(_network: JsonActionNetworkMsg, request: JsonActionRequestMsg) -> JsonActionResponseMsg:
    value = request.Payload["Value"]
    assert isinstance(value, ua.Variant)
    return JsonActionResponseMsg(
        DataSetWriterId=2,
        ActionTargetId=request.ActionTargetId,
        RequestId=request.RequestId,
        ActionState=ua.ActionState.Done,
        Payload={"Result": ua.Variant(value.Value * 2, ua.VariantType.Int32)},
        Status=ua.StatusCode(),
    )


async def _wait_action_responder_idle(responder: pubsub.MqttActionResponder, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while responder._request_tasks and loop.time() < deadline:
        await asyncio.sleep(0.01)
    assert not responder._request_tasks


def test_action_request_and_response_message_mappings_roundtrip() -> None:
    fields = {
        "Setpoint": ua.FieldMetaData(
            Name="Setpoint",
            BuiltInType=int(ua.VariantType.Double),
            DataType=ua.NodeId(ua.ObjectIds.Double),
            ValueRank=-1,
        )
    }
    mask = DS.FieldEncoding1 | DS.FieldEncoding2 | DS.DataSetWriterName | DS.MessageType
    request = JsonActionNetworkMsg(
        PublisherId="Responder",
        RequestorId="Requestor",
        ResponseAddress="plant/json/action-response/Responder/Actions",
        TimeoutHint=5000.0,
        CorrelationData=b"correlation",
        Messages=[
            JsonActionRequestMsg(
                DataSetWriterId=12,
                ActionTargetId=3,
                RequestId=9,
                ActionState=ua.ActionState.Executing,
                Payload={"Setpoint": ua.Variant(12.5, ua.VariantType.Double)},
                fields=fields,
                DataSetWriterName="ActionsWriter",
            )
        ],
    )
    encoded_request = encode_action_network_message(request, mask)
    decoded_request = decode_message(to_bytes(encoded_request))

    assert isinstance(decoded_request, JsonActionNetworkMsg)
    assert decoded_request.PublisherId == "Responder"
    assert decoded_request.RequestorId == "Requestor"
    assert decoded_request.ResponseAddress == request.ResponseAddress
    assert decoded_request.CorrelationData == b"correlation"
    assert decoded_request.Messages[0].Payload["Setpoint"] == 12.5

    response = JsonActionNetworkMsg(
        PublisherId="Responder",
        RequestorId="Requestor",
        CorrelationData=b"correlation",
        Messages=[
            JsonActionResponseMsg(
                DataSetWriterId=12,
                ActionTargetId=3,
                RequestId=9,
                ActionState=ua.ActionState.Done,
                Payload={"Setpoint": ua.Variant(12.5, ua.VariantType.Double)},
                fields=fields,
                Status=ua.StatusCode(),
            )
        ],
    )
    encoded_response = encode_action_network_message(response, mask)
    decoded_response = decode_message(to_bytes(encoded_response))
    assert isinstance(decoded_response, JsonActionNetworkMsg)
    assert isinstance(decoded_response.Messages[0], JsonActionResponseMsg)
    assert decoded_response.Messages[0].Status == ua.StatusCode()
    assert "ResponseAddress" not in encoded_response


def test_action_discovery_messages_roundtrip_and_sanitize_configuration() -> None:
    metadata = ua.DataSetMetaDataType(Name="Action", Fields=[])
    action_metadata = JsonActionMetaDataMsg(
        PublisherId="Responder",
        DataSetWriterId=12,
        DataSetWriterName="ActionsWriter",
        ActionTargets=[ua.ActionTargetDataType(ActionTargetId=3, Name="Reset")],
        Request=metadata,
        Response=metadata,
    )
    decoded_metadata = decode_message(to_bytes(encode_action_metadata_message(action_metadata)))

    assert isinstance(decoded_metadata, JsonActionMetaDataMsg)
    assert decoded_metadata.ActionTargets == action_metadata.ActionTargets
    assert decoded_metadata.Request == metadata

    connection = ua.PubSubConnectionDataType(
        Name="ResponderConnection",
        PublisherId=ua.Variant("Responder", ua.VariantType.String),
        ConnectionProperties=[
            ua.KeyValuePair(ua.QualifiedName("secret", 0), ua.Variant("ignored", ua.VariantType.String))
        ],
        ReaderGroups=[ua.ReaderGroupDataType(Name="IgnoredReaderGroup")],
        WriterGroups=[
            ua.WriterGroupDataType(
                Name="Actions",
                GroupProperties=[
                    ua.KeyValuePair(ua.QualifiedName("secret", 0), ua.Variant("ignored", ua.VariantType.String))
                ],
                DataSetWriters=[
                    ua.DataSetWriterDataType(
                        Name="ActionsWriter",
                        DataSetWriterProperties=[
                            ua.KeyValuePair(ua.QualifiedName("secret", 0), ua.Variant("ignored", ua.VariantType.String))
                        ],
                    )
                ],
            )
        ],
    )
    encoded_responder = encode_action_responder_message(JsonActionResponderMsg("Responder", connection))
    decoded_responder = decode_message(to_bytes(encoded_responder))

    assert isinstance(decoded_responder, JsonActionResponderMsg)
    assert decoded_responder.Connection.ReaderGroups == []
    assert decoded_responder.Connection.ConnectionProperties == []
    assert decoded_responder.Connection.WriterGroups[0].GroupProperties == []
    assert decoded_responder.Connection.WriterGroups[0].DataSetWriters[0].DataSetWriterProperties == []


def test_action_wire_vectors_match_spec_tables() -> None:
    # Table 195: the request NetworkMessage carries ResponseAddress, TimeoutHint and
    # CorrelationData; PublisherId is the Responder and RequestorId the Requestor.
    request = JsonActionNetworkMsg(
        PublisherId="Responder",
        RequestorId="Requestor",
        ResponseAddress="plant/json/action-response/Responder/Actions",
        TimeoutHint=250.0,
        CorrelationData=b"\x01\x02",
        Messages=[
            JsonActionRequestMsg(
                DataSetWriterId=7,
                ActionTargetId=3,
                RequestId=42,
                ActionState=ua.ActionState.Executing,
                Payload={},
            )
        ],
    )
    encoded = encode_action_network_message(request, DS.MessageType)
    assert encoded["MessageType"] == "ua-action-request"
    assert encoded["PublisherId"] == "Responder"
    assert encoded["RequestorId"] == "Requestor"
    assert encoded["ResponseAddress"] == "plant/json/action-response/Responder/Actions"
    assert encoded["TimeoutHint"] == 250.0
    assert encoded["CorrelationData"] == "AQI="
    message = encoded["Message"][0]
    assert message["MessageType"] == "ua-action-request"
    assert message["DataSetWriterId"] == 7
    assert message["ActionTargetId"] == 3
    assert message["RequestId"] == 42
    assert message["ActionState"] == int(ua.ActionState.Executing)
    assert message["Payload"] == {}

    response = JsonActionNetworkMsg(
        PublisherId="Responder",
        RequestorId="Requestor",
        CorrelationData=b"\x01\x02",
        Messages=[
            JsonActionResponseMsg(
                DataSetWriterId=7,
                ActionTargetId=3,
                RequestId=42,
                ActionState=ua.ActionState.Done,
                Payload={},
                Status=ua.StatusCode(),
            )
        ],
    )
    encoded_response = encode_action_network_message(response, DS.MessageType)
    assert encoded_response["MessageType"] == "ua-action-response"
    assert "ResponseAddress" not in encoded_response
    assert "TimeoutHint" not in encoded_response
    assert encoded_response["Message"][0]["MessageType"] == "ua-action-response"
    assert encoded_response["Message"][0]["Status"] == {}

    with pytest.raises(UaError):
        encode_action_network_message(
            JsonActionNetworkMsg(
                PublisherId="Responder",
                RequestorId="Requestor",
                Messages=[
                    JsonActionRequestMsg(
                        DataSetWriterId=7,
                        ActionTargetId=3,
                        RequestId=1,
                        ActionState=ua.ActionState.Executing,
                        Payload={},
                    )
                ],
            ),
            DS.MessageType,
        )
    with pytest.raises(UaError):
        encode_action_network_message(
            JsonActionNetworkMsg(
                PublisherId="Responder",
                RequestorId="Requestor",
                Messages=[
                    JsonActionRequestMsg(
                        DataSetWriterId=7,
                        ActionTargetId=3,
                        RequestId=1,
                        ActionState=ua.ActionState.Executing,
                        Payload={},
                    ),
                    JsonActionResponseMsg(
                        DataSetWriterId=7,
                        ActionTargetId=3,
                        RequestId=1,
                        ActionState=ua.ActionState.Done,
                        Payload={},
                        Status=ua.StatusCode(),
                    ),
                ],
            ),
            DS.MessageType,
        )


def test_action_metadata_wire_vector_and_validation() -> None:
    # Table 193: ActionMetaData announces targets and the Request/Response DataSetMetaData.
    request_metadata = ua.DataSetMetaDataType(Name="Action")
    encoded = encode_action_metadata_message(
        JsonActionMetaDataMsg(
            PublisherId="Responder",
            DataSetWriterId=7,
            DataSetWriterName="ActionWriter",
            ActionTargets=[ua.ActionTargetDataType(ActionTargetId=3, Name="Reset")],
            Request=request_metadata,
            Response=request_metadata,
        )
    )
    assert encoded["MessageType"] == "ua-action-metadata"
    assert encoded["PublisherId"] == "Responder"
    assert encoded["DataSetWriterId"] == 7
    assert encoded["DataSetWriterName"] == "ActionWriter"
    assert [target["ActionTargetId"] for target in encoded["ActionTargets"]] == [3]
    # Table 193: ActionMethods is optional and omitted when no Action sources are configured
    assert "ActionMethods" not in encoded
    with_methods = encode_action_metadata_message(
        JsonActionMetaDataMsg(
            PublisherId="Responder",
            DataSetWriterId=7,
            ActionTargets=[ua.ActionTargetDataType(ActionTargetId=3, Name="Reset")],
            Request=request_metadata,
            Response=request_metadata,
            ActionMethods=[ua.ActionMethodDataType(ObjectId=ua.NodeId(1001), MethodId=ua.NodeId(1002))],
        )
    )
    decoded_methods = decode_message(to_bytes(with_methods))
    assert isinstance(decoded_methods, JsonActionMetaDataMsg)
    assert len(decoded_methods.ActionMethods) == 1
    assert decoded_methods.ActionMethods[0].ObjectId == ua.NodeId(1001)
    assert decoded_methods.ActionMethods[0].MethodId == ua.NodeId(1002)

    with pytest.raises(UaError):
        encode_action_metadata_message(
            JsonActionMetaDataMsg(
                PublisherId="Responder",
                DataSetWriterId=7,
                ActionTargets=[],
                Request=ua.DataSetMetaDataType(Name="Action"),
                Response=ua.DataSetMetaDataType(Name="Other"),
            )
        )
    with pytest.raises(UaError):
        encode_action_metadata_message(
            JsonActionMetaDataMsg(
                PublisherId="Responder",
                DataSetWriterId=7,
                ActionTargets=[ua.ActionTargetDataType(ActionTargetId=3, Name="Reset")],
                Request=ua.DataSetMetaDataType(Name="Action"),
                Response=ua.DataSetMetaDataType(Name="Action", ConfigurationVersion=ua.ConfigurationVersionDataType(9)),
            )
        )


def test_decode_connection_preserves_broker_queue_names() -> None:
    connection = ua.PubSubConnectionDataType(
        Name="c",
        PublisherId=ua.Variant("Pub", ua.VariantType.String),
        WriterGroups=[
            ua.WriterGroupDataType(
                Name="G",
                TransportSettings=ua.BrokerWriterGroupTransportDataType(QueueName="custom/request"),
                DataSetWriters=[
                    ua.DataSetWriterDataType(
                        Name="W",
                        TransportSettings=ua.BrokerDataSetWriterTransportDataType(MetaDataQueueName="custom/meta"),
                    )
                ],
            )
        ],
    )
    decoded = decode_message(to_bytes(encode_connection_message(JsonConnectionMsg("Pub", connection))))

    assert isinstance(decoded, JsonConnectionMsg)
    group = decoded.Connection.WriterGroups[0]
    assert isinstance(group.TransportSettings, ua.BrokerWriterGroupTransportDataType)
    assert group.TransportSettings.QueueName == "custom/request"
    writer = group.DataSetWriters[0]
    assert isinstance(writer.TransportSettings, ua.BrokerDataSetWriterTransportDataType)
    assert writer.TransportSettings.MetaDataQueueName == "custom/meta"


async def test_mqtt_action_requestor_and_responder_roundtrip() -> None:
    broker = FakeBroker()
    settings = MqttSettings(prefix="plant")
    responder_transport = pubsub.MqttJsonTransport(FakeMqttClient(broker), settings, "Responder")
    requestor_transport = pubsub.MqttJsonTransport(FakeMqttClient(broker), settings, "Requestor")
    action_metadata = _action_metadata()

    responder = pubsub.MqttActionResponder(
        responder_transport,
        "Responder",
        "Actions",
        action_metadata,
        _double_action,
        DS.FieldEncoding1 | DS.FieldEncoding2,
    )
    requestor = pubsub.MqttActionRequestor(
        requestor_transport,
        "Requestor",
        action_metadata,
        DS.FieldEncoding1 | DS.FieldEncoding2,
    )

    await responder_transport.start()
    await requestor_transport.start()
    await responder.start()
    try:
        response = await requestor.request(
            "Responder",
            "Actions",
            JsonActionRequestMsg(
                DataSetWriterId=2,
                ActionTargetId=3,
                RequestId=0,
                ActionState=ua.ActionState.Executing,
                Payload={"Value": ua.Variant(21, ua.VariantType.Int32)},
            ),
            timeout=1,
        )
        assert response.Payload["Result"] == ua.Variant(42, ua.VariantType.Int32)
    finally:
        await responder.stop()
        await requestor_transport.stop()
        await responder_transport.stop()


async def test_mqtt_transport_routes_action_request_and_response_topics() -> None:
    broker = FakeBroker()
    transport = pubsub.MqttJsonTransport(FakeMqttClient(broker), MqttSettings(prefix="plant"), "Requestor")
    request = JsonActionNetworkMsg(
        PublisherId="Responder",
        RequestorId="Requestor",
        ResponseAddress="plant/json/action-response/Responder/Actions",
        TimeoutHint=5000.0,
        Messages=[
            JsonActionRequestMsg(
                DataSetWriterId=2,
                ActionTargetId=1,
                RequestId=4,
                ActionState=ua.ActionState.Executing,
                Payload={},
            )
        ],
    )
    response = JsonActionNetworkMsg(
        PublisherId="Responder",
        RequestorId="Requestor",
        CorrelationData=b"corr",
        Messages=[
            JsonActionResponseMsg(
                DataSetWriterId=2,
                ActionTargetId=1,
                RequestId=4,
                ActionState=ua.ActionState.Done,
                Payload={},
            )
        ],
    )

    await transport.send_json_action_request(request, "Responder", "Actions", DS.MessageType)
    await transport.send_json_action_response(response, "Responder", "Actions", request.ResponseAddress, DS.MessageType)

    assert broker.published[0].topic == "plant/json/action-request/Responder/Actions"
    assert broker.published[1].topic == request.ResponseAddress
    assert json.loads(broker.published[0].payload)["MessageType"] == "ua-action-request"
    assert json.loads(broker.published[1].payload)["MessageType"] == "ua-action-response"


async def test_action_topic_overrides_are_resolved_from_responder_announcement() -> None:
    broker = FakeBroker()
    settings = MqttSettings(prefix="plant")
    responder_transport = pubsub.MqttJsonTransport(FakeMqttClient(broker), settings, "Responder")
    requestor_transport = pubsub.MqttJsonTransport(FakeMqttClient(broker), settings, "Requestor")
    group_transport = ua.BrokerWriterGroupTransportDataType(QueueName="custom/request")
    writer_transport = ua.BrokerDataSetWriterTransportDataType(MetaDataQueueName="custom/meta")
    action_metadata = _action_metadata()
    responder_message = JsonActionResponderMsg(
        PublisherId="Responder",
        Connection=ua.PubSubConnectionDataType(
            Name="ResponderConnection",
            PublisherId=ua.Variant("Responder", ua.VariantType.String),
            WriterGroups=[
                ua.WriterGroupDataType(
                    Name="Actions",
                    TransportSettings=group_transport,
                    DataSetWriters=[ua.DataSetWriterDataType(Name="ActionWriter", TransportSettings=writer_transport)],
                )
            ],
        ),
    )

    responder = pubsub.MqttActionResponder(
        responder_transport,
        "Responder",
        "Actions",
        action_metadata,
        _double_action,
        DS.FieldEncoding1 | DS.FieldEncoding2,
        responder_message=responder_message,
        group_transport=group_transport,
        writer_transport=writer_transport,
    )
    requestor = pubsub.MqttActionRequestor(
        requestor_transport,
        "Requestor",
        action_metadata,
        DS.FieldEncoding1 | DS.FieldEncoding2,
    )

    await responder_transport.start()
    await requestor_transport.start()
    await responder.start()
    try:
        connection = await requestor.discover("Responder", timeout=1)
        announced_transport = connection.WriterGroups[0].TransportSettings
        assert isinstance(announced_transport, ua.BrokerWriterGroupTransportDataType)
        assert announced_transport.QueueName == "custom/request"

        metadata = await requestor.discover_metadata("Responder", "Actions", timeout=1)
        assert metadata.DataSetWriterName == "ActionWriter"

        response = await requestor.request(
            "Responder",
            "Actions",
            JsonActionRequestMsg(
                DataSetWriterId=2,
                ActionTargetId=3,
                RequestId=0,
                ActionState=ua.ActionState.Executing,
                Payload={"Value": ua.Variant(21, ua.VariantType.Int32)},
            ),
            timeout=1,
        )
        assert response.Payload["Result"] == ua.Variant(42, ua.VariantType.Int32)
    finally:
        await responder.stop()
        await requestor_transport.stop()
        await responder_transport.stop()

    topics = [message.topic for message in broker.published]
    assert "plant/json/action-responder/Responder" in topics
    assert "custom/request" in topics
    assert "custom/meta" in topics


class _ActionQoSDowngradingClient(FakeMqttClient):
    """Grants QoS 0 only for action topics to exercise the action subscription QoS checks"""

    async def subscribe(self, topic: str, qos: int, handler: MqttHandler) -> int:
        granted = await super().subscribe(topic, qos, handler)
        return 0 if "action-" in topic else granted


async def test_action_request_qos_downgrade_raises() -> None:
    broker = FakeBroker()
    requestor_transport = pubsub.MqttJsonTransport(_ActionQoSDowngradingClient(broker), MqttSettings(), "Requestor")
    requestor = pubsub.MqttActionRequestor(
        requestor_transport, "Requestor", _action_metadata(), DS.FieldEncoding1 | DS.FieldEncoding2
    )
    await requestor_transport.start()
    try:
        with pytest.raises(UaError):
            await requestor.request(
                "Responder",
                "Actions",
                JsonActionRequestMsg(
                    DataSetWriterId=2,
                    ActionTargetId=3,
                    RequestId=0,
                    ActionState=ua.ActionState.Executing,
                    Payload={"Value": ua.Variant(21, ua.VariantType.Int32)},
                ),
                timeout=1,
            )
    finally:
        await requestor_transport.stop()


async def test_action_responder_qos_downgrade_raises() -> None:
    broker = FakeBroker()
    responder_transport = pubsub.MqttJsonTransport(_ActionQoSDowngradingClient(broker), MqttSettings(), "Responder")
    responder = pubsub.MqttActionResponder(
        responder_transport,
        "Responder",
        "Actions",
        _action_metadata(),
        _double_action,
        DS.FieldEncoding1 | DS.FieldEncoding2,
    )
    await responder_transport.start()
    try:
        with pytest.raises(UaError):
            await responder.start()
        assert not [message for message in broker.published if "action-metadata" in message.topic]
    finally:
        await responder_transport.stop()


async def test_action_timeout_hint_expires_without_response() -> None:
    broker = FakeBroker()
    settings = MqttSettings(prefix="plant")
    responder_transport = pubsub.MqttJsonTransport(FakeMqttClient(broker), settings, "Responder")
    requestor_transport = pubsub.MqttJsonTransport(FakeMqttClient(broker), settings, "Requestor")
    handler_started = asyncio.Event()

    async def slow_action(_network: JsonActionNetworkMsg, request: JsonActionRequestMsg) -> JsonActionResponseMsg:
        handler_started.set()
        await asyncio.Event().wait()
        return JsonActionResponseMsg(
            DataSetWriterId=2,
            ActionTargetId=request.ActionTargetId,
            RequestId=request.RequestId,
            ActionState=ua.ActionState.Done,
            Payload={"Result": ua.Variant(42, ua.VariantType.Int32)},
            Status=ua.StatusCode(),
        )

    responder = pubsub.MqttActionResponder(
        responder_transport,
        "Responder",
        "Actions",
        _action_metadata(),
        slow_action,
        DS.FieldEncoding1 | DS.FieldEncoding2,
    )
    requestor = pubsub.MqttActionRequestor(
        requestor_transport, "Requestor", _action_metadata(), DS.FieldEncoding1 | DS.FieldEncoding2
    )

    await responder_transport.start()
    await requestor_transport.start()
    await responder.start()
    try:
        request_task = asyncio.create_task(
            requestor.request(
                "Responder",
                "Actions",
                JsonActionRequestMsg(
                    DataSetWriterId=2,
                    ActionTargetId=3,
                    RequestId=0,
                    ActionState=ua.ActionState.Executing,
                    Payload={"Value": ua.Variant(21, ua.VariantType.Int32)},
                ),
                timeout=0.1,
            )
        )
        await asyncio.wait_for(handler_started.wait(), timeout=2.0)
        with pytest.raises(TimeoutError):
            await request_task
        await _wait_action_responder_idle(responder)
        response_topics = [message.topic for message in broker.published]
        assert "plant/json/action-response/Responder/Actions" not in response_topics
    finally:
        await responder.stop()
        await requestor_transport.stop()
        await responder_transport.stop()


async def test_action_requestor_drops_malformed_response() -> None:
    broker = FakeBroker()
    settings = MqttSettings(prefix="plant")
    requestor_transport = pubsub.MqttJsonTransport(FakeMqttClient(broker), settings, "Requestor")
    requestor = pubsub.MqttActionRequestor(
        requestor_transport, "Requestor", _action_metadata(), DS.FieldEncoding1 | DS.FieldEncoding2
    )

    await requestor_transport.start()
    try:
        request_task = asyncio.create_task(
            requestor.request(
                "Responder",
                "Actions",
                JsonActionRequestMsg(
                    DataSetWriterId=2,
                    ActionTargetId=3,
                    RequestId=0,
                    ActionState=ua.ActionState.Executing,
                    Payload={"Value": ua.Variant(21, ua.VariantType.Int32)},
                ),
                timeout=0.5,
            )
        )
        request_topic = "plant/json/action-request/Responder/Actions"
        deadline = asyncio.get_running_loop().time() + 2
        request_message: MqttMessage | None = None
        while request_message is None and asyncio.get_running_loop().time() < deadline:
            request_message = next((message for message in broker.published if message.topic == request_topic), None)
            if request_message is None:
                await asyncio.sleep(0.01)
        assert request_message is not None
        sent = json.loads(request_message.payload)
        malformed_response = {
            "MessageId": "malformed",
            "MessageType": "ua-action-response",
            "PublisherId": "Responder",
            "Timestamp": sent["Timestamp"],
            "RequestorId": "Requestor",
            "CorrelationData": sent["CorrelationData"],
            "Message": [
                {
                    "MessageType": "ua-action-response",
                    "DataSetWriterId": 2,
                    "ActionTargetId": 3,
                    "RequestId": sent["Message"][0]["RequestId"],
                    "ActionState": int(ua.ActionState.Done),
                    "Payload": {"Result": "not-a-number"},
                    "Status": {},
                }
            ],
        }
        await broker.deliver(
            MqttMessage(
                "plant/json/action-response/Responder/Actions",
                to_bytes(malformed_response),
                content_type=CONTENT_TYPE_JSON,
                user_properties={"UAMessageType": "ua-action-response"},
            )
        )
        with pytest.raises(TimeoutError):
            await request_task
    finally:
        await requestor_transport.stop()


async def test_action_request_rejects_non_finite_timeout() -> None:
    broker = FakeBroker()
    settings = MqttSettings(prefix="plant")
    requestor_transport = pubsub.MqttJsonTransport(FakeMqttClient(broker), settings, "Requestor")
    requestor = pubsub.MqttActionRequestor(requestor_transport, "Requestor", _action_metadata())
    await requestor_transport.start()
    published_after_start = len(broker.published)
    subscriptions_after_start = len(broker.subscriptions)

    def action_request() -> JsonActionRequestMsg:
        return JsonActionRequestMsg(
            DataSetWriterId=2,
            ActionTargetId=3,
            RequestId=0,
            ActionState=ua.ActionState.Executing,
            Payload={"Value": ua.Variant(21, ua.VariantType.Int32)},
        )

    try:
        for bad_timeout in [float("inf"), float("nan")]:
            with pytest.raises(ValueError, match="positive and finite"):
                await asyncio.wait_for(
                    requestor.request("Responder", "Actions", action_request(), timeout=bad_timeout),
                    timeout=2,
                )
            with pytest.raises(ValueError, match="positive and finite"):
                await asyncio.wait_for(requestor.discover("Responder", bad_timeout), timeout=2)
        with pytest.raises(ValueError, match="positive and finite"):
            await asyncio.wait_for(
                requestor.request("Responder", "Actions", action_request(), timeout=1e306),
                timeout=2,
            )
        for bad_timeout in [float("inf"), float("nan")]:
            with pytest.raises(ValueError, match="positive and finite"):
                await asyncio.wait_for(requestor.discover_metadata("Responder", "Actions", bad_timeout), timeout=2)
        assert len(broker.published) == published_after_start
        assert len(broker.subscriptions) == subscriptions_after_start
    finally:
        await requestor_transport.stop()


async def test_action_responder_rejects_invalid_requests() -> None:
    broker = FakeBroker()
    settings = MqttSettings(prefix="plant")
    responder_transport = pubsub.MqttJsonTransport(FakeMqttClient(broker), settings, "Responder")
    executed: list[int] = []

    async def handler(_network: JsonActionNetworkMsg, request: JsonActionRequestMsg) -> JsonActionResponseMsg:
        executed.append(request.RequestId)
        return JsonActionResponseMsg(
            DataSetWriterId=2,
            ActionTargetId=request.ActionTargetId,
            RequestId=999 if request.RequestId == 2 else request.RequestId,
            ActionState=ua.ActionState.Done,
            Payload={},
            Status=ua.StatusCode(),
        )

    responder = pubsub.MqttActionResponder(
        responder_transport, "Responder", "Actions", _action_metadata(), handler, DS.FieldEncoding1 | DS.FieldEncoding2
    )
    await responder_transport.start()
    await responder.start()
    try:
        unknown_target = MqttMessage(
            "plant/json/action-request/Responder/Actions",
            to_bytes(
                encode_action_network_message(
                    JsonActionNetworkMsg(
                        PublisherId="Responder",
                        RequestorId="Requestor",
                        ResponseAddress="plant/json/action-response/Responder/Actions",
                        TimeoutHint=1000.0,
                        Messages=[
                            JsonActionRequestMsg(
                                DataSetWriterId=2,
                                ActionTargetId=99,
                                RequestId=1,
                                ActionState=ua.ActionState.Executing,
                                Payload={},
                            )
                        ],
                    ),
                    DS.MessageType,
                )
            ),
            content_type=CONTENT_TYPE_JSON,
            user_properties={"UAMessageType": "ua-action-request"},
        )
        await broker.deliver(unknown_target)

        mismatched_response = MqttMessage(
            "plant/json/action-request/Responder/Actions",
            to_bytes(
                encode_action_network_message(
                    JsonActionNetworkMsg(
                        PublisherId="Responder",
                        RequestorId="Requestor",
                        ResponseAddress="plant/json/action-response/Responder/Actions",
                        TimeoutHint=1000.0,
                        Messages=[
                            JsonActionRequestMsg(
                                DataSetWriterId=2,
                                ActionTargetId=3,
                                RequestId=2,
                                ActionState=ua.ActionState.Executing,
                                Payload={"Value": ua.Variant(21, ua.VariantType.Int32)},
                            )
                        ],
                    ),
                    DS.FieldEncoding1 | DS.FieldEncoding2 | DS.MessageType,
                )
            ),
            content_type=CONTENT_TYPE_JSON,
            user_properties={"UAMessageType": "ua-action-request"},
        )
        await broker.deliver(mismatched_response)
        await _wait_action_responder_idle(responder)
        assert executed == [2]
        response_topics = [message.topic for message in broker.published]
        assert "plant/json/action-response/Responder/Actions" not in response_topics
    finally:
        await responder.stop()
        await responder_transport.stop()


async def test_action_responder_drops_invalid_timeout_hint() -> None:
    broker = FakeBroker()
    settings = MqttSettings(prefix="plant")
    responder_transport = pubsub.MqttJsonTransport(FakeMqttClient(broker), settings, "Responder")
    executed: list[int] = []

    async def handler(network: JsonActionNetworkMsg, request: JsonActionRequestMsg) -> JsonActionResponseMsg:
        executed.append(request.RequestId)
        return await _double_action(network, request)

    responder = pubsub.MqttActionResponder(
        responder_transport,
        "Responder",
        "Actions",
        _action_metadata(),
        handler,
        DS.FieldEncoding1 | DS.FieldEncoding2,
    )
    await responder_transport.start()
    await responder.start()
    try:
        for timeout_hint in [float("nan"), float("inf"), 0.0, -1.0]:
            await broker.deliver(
                MqttMessage(
                    "plant/json/action-request/Responder/Actions",
                    to_bytes(
                        encode_action_network_message(
                            JsonActionNetworkMsg(
                                PublisherId="Responder",
                                RequestorId="Requestor",
                                ResponseAddress="plant/json/action-response/Responder/Actions",
                                TimeoutHint=timeout_hint,
                                Messages=[
                                    JsonActionRequestMsg(
                                        DataSetWriterId=2,
                                        ActionTargetId=3,
                                        RequestId=1,
                                        ActionState=ua.ActionState.Executing,
                                        Payload={"Value": ua.Variant(21, ua.VariantType.Int32)},
                                    )
                                ],
                            ),
                            DS.FieldEncoding1 | DS.FieldEncoding2 | DS.MessageType,
                        )
                    ),
                    content_type=CONTENT_TYPE_JSON,
                    user_properties={"UAMessageType": "ua-action-request"},
                )
            )
        await _wait_action_responder_idle(responder)
        assert executed == []
        response_topics = [message.topic for message in broker.published]
        assert "plant/json/action-response/Responder/Actions" not in response_topics
    finally:
        await responder.stop()
        await responder_transport.stop()


async def test_action_responder_stop_cleans_up_when_unsubscribe_fails() -> None:
    broker = FakeBroker()
    settings = MqttSettings(prefix="plant")

    class UnsubscribeFailingClient(FakeMqttClient):
        async def unsubscribe(self, topic: str) -> None:
            raise RuntimeError("broker unavailable")

    responder_transport = pubsub.MqttJsonTransport(UnsubscribeFailingClient(broker), settings, "Responder")
    handler_started = asyncio.Event()
    handler_cancelled = asyncio.Event()

    async def handler(_network: JsonActionNetworkMsg, request: JsonActionRequestMsg) -> JsonActionResponseMsg:
        handler_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            handler_cancelled.set()
            raise
        raise AssertionError("handler should not complete")

    responder = pubsub.MqttActionResponder(
        responder_transport,
        "Responder",
        "Actions",
        _action_metadata(),
        handler,
        DS.FieldEncoding1 | DS.FieldEncoding2,
    )
    await responder_transport.start()
    await responder.start()
    try:
        await broker.deliver(
            MqttMessage(
                "plant/json/action-request/Responder/Actions",
                to_bytes(
                    encode_action_network_message(
                        JsonActionNetworkMsg(
                            PublisherId="Responder",
                            RequestorId="Requestor",
                            ResponseAddress="plant/json/action-response/Responder/Actions",
                            TimeoutHint=5000.0,
                            Messages=[
                                JsonActionRequestMsg(
                                    DataSetWriterId=2,
                                    ActionTargetId=3,
                                    RequestId=1,
                                    ActionState=ua.ActionState.Executing,
                                    Payload={"Value": ua.Variant(21, ua.VariantType.Int32)},
                                )
                            ],
                        ),
                        DS.FieldEncoding1 | DS.FieldEncoding2 | DS.MessageType,
                    )
                ),
                content_type=CONTENT_TYPE_JSON,
                user_properties={"UAMessageType": "ua-action-request"},
            )
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 2
        while not handler_started.is_set() and loop.time() < deadline:
            await asyncio.sleep(0.01)
        assert handler_started.is_set()
        with pytest.raises(RuntimeError, match="broker unavailable"):
            await responder.stop()
        deadline = loop.time() + 2
        while not handler_cancelled.is_set() and loop.time() < deadline:
            await asyncio.sleep(0.01)
        assert handler_cancelled.is_set()
        assert not responder._request_tasks
    finally:
        await responder_transport.stop()


def test_action_responder_rejects_mismatched_responder_id() -> None:
    broker = FakeBroker()
    transport = pubsub.MqttJsonTransport(FakeMqttClient(broker), MqttSettings(), "Responder")
    with pytest.raises(UaError):
        pubsub.MqttActionResponder(
            transport,
            "OtherResponder",
            "Actions",
            _action_metadata(),
            _double_action,
            DS.FieldEncoding1 | DS.FieldEncoding2,
        )


async def test_action_metadata_cache_is_per_writer_group() -> None:
    broker = FakeBroker()
    settings = MqttSettings(prefix="plant")
    responder_transport = pubsub.MqttJsonTransport(FakeMqttClient(broker), settings, "Responder")
    requestor_transport = pubsub.MqttJsonTransport(FakeMqttClient(broker), settings, "Requestor")
    announced = JsonActionResponderMsg(
        PublisherId="Responder",
        Connection=ua.PubSubConnectionDataType(
            Name="ResponderConnection",
            PublisherId=ua.Variant("Responder", ua.VariantType.String),
            WriterGroups=[
                ua.WriterGroupDataType(Name="GroupA", DataSetWriters=[ua.DataSetWriterDataType(Name="WriterA")]),
                ua.WriterGroupDataType(Name="GroupB", DataSetWriters=[ua.DataSetWriterDataType(Name="WriterB")]),
            ],
        ),
    )
    seen: list[int] = []

    async def handler(_network: JsonActionNetworkMsg, request: JsonActionRequestMsg) -> JsonActionResponseMsg:
        seen.append(request.DataSetWriterId)
        return JsonActionResponseMsg(
            DataSetWriterId=request.DataSetWriterId,
            ActionTargetId=request.ActionTargetId,
            RequestId=request.RequestId,
            ActionState=ua.ActionState.Done,
            Payload={"Result": ua.Variant(42, ua.VariantType.Int32)},
            Status=ua.StatusCode(),
        )

    metadata_a = _action_metadata()
    metadata_a.DataSetWriterId = 1
    metadata_a.DataSetWriterName = "WriterA"
    metadata_a.ActionTargets = [ua.ActionTargetDataType(ActionTargetId=1, Name="Double")]
    metadata_b = _action_metadata()
    metadata_b.DataSetWriterId = 2
    metadata_b.DataSetWriterName = "WriterB"
    metadata_b.ActionTargets = [ua.ActionTargetDataType(ActionTargetId=2, Name="Double")]
    content_mask = DS.FieldEncoding1 | DS.FieldEncoding2
    responder_a = pubsub.MqttActionResponder(
        responder_transport,
        "Responder",
        "GroupA",
        metadata_a,
        handler,
        content_mask,
        responder_message=announced,
    )
    responder_b = pubsub.MqttActionResponder(
        responder_transport, "Responder", "GroupB", metadata_b, handler, content_mask
    )
    requestor = pubsub.MqttActionRequestor(requestor_transport, "Requestor", content_mask=content_mask)

    await responder_transport.start()
    await requestor_transport.start()
    await responder_a.start()
    await responder_b.start()
    try:
        await requestor.discover("Responder", timeout=1)
        await requestor.discover_metadata("Responder", "GroupA", timeout=1)
        await requestor.discover_metadata("Responder", "GroupB", timeout=1)
        response = await requestor.request(
            "Responder",
            "GroupA",
            JsonActionRequestMsg(
                DataSetWriterId=0,
                ActionTargetId=1,
                RequestId=0,
                ActionState=ua.ActionState.Executing,
                Payload={"Value": ua.Variant(21, ua.VariantType.Int32)},
            ),
            timeout=1,
        )
        assert response.Payload["Result"] == ua.Variant(42, ua.VariantType.Int32)
        # the request must carry GroupA's DataSetWriterId even though GroupB was discovered last
        assert seen == [1]
    finally:
        await responder_a.stop()
        await responder_b.stop()
        await requestor_transport.stop()
        await responder_transport.stop()
