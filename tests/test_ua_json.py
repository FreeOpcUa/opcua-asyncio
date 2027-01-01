"""Tests for the OPC UA JSON data encoding of asyncua.ua.ua_json (OPC 10000-6, 5.4)."""

from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any

import pytest

from asyncua import ua
from asyncua.ua.ua_json import JsonContext, JsonDecoder, JsonEncoder, JsonEncoding
from asyncua.ua.uaerrors import UaError


def _encoder(encoding: JsonEncoding = JsonEncoding.COMPACT) -> JsonEncoder:
    return JsonEncoder(JsonContext(encoding))


def _decoder(encoding: JsonEncoding = JsonEncoding.COMPACT) -> JsonDecoder:
    return JsonDecoder(JsonContext(encoding))


def test_diagnostic_info_has_no_encoding_mask_and_omits_unset_fields() -> None:
    info = ua.DiagnosticInfo(SymbolicId=5)

    compact = _encoder(JsonEncoding.COMPACT).encode_structure(info)
    verbose = _encoder(JsonEncoding.VERBOSE).encode_structure(info)

    assert "EncodingMask" not in compact
    assert "EncodingMask" not in verbose
    assert compact == {"SymbolicId": 5}
    assert verbose == {"SymbolicId": 5}


def test_diagnostic_info_keeps_zero_values() -> None:
    info = ua.DiagnosticInfo(SymbolicId=0, Locale=0, AdditionalInfo="")

    compact = _encoder(JsonEncoding.COMPACT).encode_structure(info)

    assert compact == {"SymbolicId": 0, "Locale": 0, "AdditionalInfo": ""}
    decoded = _decoder().decode_structure(ua.DiagnosticInfo, compact)
    assert decoded.SymbolicId == 0
    assert decoded.Locale == 0
    assert decoded.AdditionalInfo == ""


def test_diagnostic_info_roundtrip_with_nested_inner_info() -> None:
    info = ua.DiagnosticInfo(
        SymbolicId=12,
        AdditionalInfo="more",
        InnerStatusCode=ua.StatusCode(0x40000000),
        InnerDiagnosticInfo=ua.DiagnosticInfo(SymbolicId=34),
    )

    for encoding in (JsonEncoding.COMPACT, JsonEncoding.VERBOSE):
        encoded = _encoder(encoding).encode_structure(info)
        decoded = _decoder(encoding).decode_structure(ua.DiagnosticInfo, encoded)
        assert decoded.SymbolicId == 12
        assert decoded.AdditionalInfo == "more"
        assert decoded.InnerStatusCode == ua.StatusCode(0x40000000)
        assert decoded.InnerDiagnosticInfo is not None
        assert decoded.InnerDiagnosticInfo.SymbolicId == 34
        assert decoded.InnerDiagnosticInfo.AdditionalInfo is None


def test_diagnostic_info_decode_missing_fields_stay_unset() -> None:
    decoded = _decoder().decode_structure(ua.DiagnosticInfo, {"SymbolicId": 5})

    assert decoded.SymbolicId == 5
    assert decoded.NamespaceURI is None
    assert decoded.Locale is None
    assert decoded.AdditionalInfo is None
    assert decoded.InnerDiagnosticInfo is None


def test_diagnostic_info_encode_omits_sentinel_defaults() -> None:
    info = ua.DiagnosticInfo(
        SymbolicId=-1,
        NamespaceURI=-1,
        Locale=-1,
        LocalizedText=-1,
        InnerStatusCode=ua.StatusCode(ua.StatusCodes.Good),
    )

    for encoding in (JsonEncoding.COMPACT, JsonEncoding.VERBOSE):
        encoded = _encoder(encoding).encode_structure(info)

        assert encoded == {}


def test_diagnostic_info_uses_namespace_uri_json_key() -> None:
    info = ua.DiagnosticInfo(NamespaceURI=3, AdditionalInfo="x")

    encoded = _encoder(JsonEncoding.COMPACT).encode_structure(info)

    assert encoded == {"NamespaceUri": 3, "AdditionalInfo": "x"}
    decoded = _decoder().decode_structure(ua.DiagnosticInfo, encoded)
    assert decoded.NamespaceURI == 3
    assert _decoder().decode_structure(ua.DiagnosticInfo, {"NamespaceURI": 4}).NamespaceURI == 4


def test_expanded_nodeid_server_uri_form_keeps_raw_identifier() -> None:
    decoded = _decoder().decode_expanded_nodeid("svu=http://srv.example/x;i=5")

    assert decoded.Identifier == "svu=http://srv.example/x;i=5"
    assert decoded.NodeIdType is ua.NodeIdType.String
    assert decoded.NamespaceIndex == 0
    assert decoded.ServerIndex == 0


def test_expanded_nodeid_invalid_server_index_raises_ua_error() -> None:
    with pytest.raises(UaError):
        _decoder().decode_expanded_nodeid("svr=abc;i=5")


def test_non_reversible_multidimensional_variant_encodes_nested_arrays() -> None:
    variant = ua.Variant([1, 2, 3, 4], ua.VariantType.Int32, [2, 2], True)

    encoded = _encoder(JsonEncoding.NON_REVERSIBLE).encode_variant(variant)

    assert encoded == [[1, 2], [3, 4]]


def test_nested_arrays_decode_into_flat_value_with_dimensions() -> None:
    decoded = _decoder(JsonEncoding.NON_REVERSIBLE).decode_variant([[1, 2], [3, 4]], ua.VariantType.Int32)

    assert decoded.Dimensions == [2, 2]
    assert decoded.Value == [[1, 2], [3, 4]]
    assert decoded.is_array


def test_non_reversible_multidimensional_variant_encodes_nested_values() -> None:
    variant = ua.Variant([[1, 2], [3, 4]], ua.VariantType.Int32, [2, 2], True)

    encoded = _encoder(JsonEncoding.NON_REVERSIBLE).encode_variant(variant)

    assert encoded == [[1, 2], [3, 4]]


def test_missing_nested_structure_does_not_use_python_default_factory() -> None:
    for encoding in (JsonEncoding.COMPACT, JsonEncoding.VERBOSE):
        decoded = _decoder(encoding).decode_structure(ua.ServerStatusDataType, {})

        assert decoded.BuildInfo.BuildDate is None
        assert decoded.StartTime is None
        assert decoded.ShutdownReason == ua.LocalizedText()


@dataclass
class MatrixStructure:
    Items: "list[ua.Int32]" = field(default_factory=list)


@dataclass
class StateMatrixStructure:
    Items: "list[ua.ServerState]" = field(default_factory=list)


def test_multidimensional_array_field_uses_table_44_layout() -> None:
    value = MatrixStructure(Items=[[1, 2], [3, 4]])

    encoded = _encoder(JsonEncoding.COMPACT).encode_structure(value)

    assert encoded == {"Items": {"Array": [1, 2, 3, 4], "Dimensions": [2, 2]}}
    decoded = _decoder().decode_structure(MatrixStructure, encoded)
    assert decoded.Items == [[1, 2], [3, 4]]


def test_multidimensional_array_field_decodes_nested_lists_for_bare_arrays() -> None:
    decoded = _decoder().decode_structure(MatrixStructure, {"Items": [[1, 2], [3, 4]]})

    assert decoded.Items == [[1, 2], [3, 4]]


def test_multidimensional_array_field_rejects_ragged_nested_arrays() -> None:
    with pytest.raises(UaError):
        _decoder().decode_structure(MatrixStructure, {"Items": [[1, 2], [3]]})
    with pytest.raises(UaError):
        _decoder().decode_structure(MatrixStructure, {"Items": [[1, 2], [3], [4, 5, 6]]})


@pytest.mark.parametrize("value", [[[[1, 2], [3, 4]], [[5], [6, 7, 8]]], [[1, 2], [3, [4]]]])
def test_ragged_nested_arrays_in_later_sub_lists_raise_ua_error(value: list[Any]) -> None:
    with pytest.raises(UaError):
        _decoder().decode_structure(MatrixStructure, {"Items": value})
    with pytest.raises(UaError):
        _decoder().decode_variant(value, ua.VariantType.Int32)


def test_multidimensional_array_field_decodes_items() -> None:
    structure = StateMatrixStructure(Items=[[ua.ServerState.Running]])

    decoded = _decoder().decode_structure(
        StateMatrixStructure, {"Items": {"Array": ["Running_0", 0], "Dimensions": [1, 2]}}
    )
    assert decoded.Items == [[ua.ServerState.Running, ua.ServerState(0)]]
    decoded = _decoder().decode_structure(StateMatrixStructure, {"Items": [["Running_0", 0]]})
    assert decoded.Items == [[ua.ServerState.Running, ua.ServerState(0)]]
    assert _encoder(JsonEncoding.COMPACT).encode_structure(structure) == {"Items": {"Array": [0], "Dimensions": [1, 1]}}


def test_multidimensional_array_dimension_mismatch_raises_ua_error() -> None:
    with pytest.raises(UaError):
        _decoder().decode_structure(MatrixStructure, {"Items": {"Array": [1, 2, 3], "Dimensions": [2, 2]}})
    with pytest.raises(UaError):
        _decoder().decode_structure(MatrixStructure, {"Items": {"Dimensions": [2, 2]}})


def test_builtin_scalar_rejects_arrays_with_ua_error() -> None:
    with pytest.raises(UaError):
        _decoder().decode_builtin(ua.VariantType.Int32, [1, 2])


class _Level(IntEnum):
    LOW = 0
    HIGH = 1


@dataclass
class _LevelStructure:
    Level: _Level = _Level.LOW


@pytest.mark.parametrize("bad", ["not-a-number", [1], {"a": 1}])
def test_bad_enum_values_raise_ua_error(bad: object) -> None:
    with pytest.raises(UaError):
        _decoder().decode_structure(_LevelStructure, {"Level": bad})


def test_qualified_name_unmappable_namespace_keeps_raw_text() -> None:
    decoded = _decoder().decode_qualified_name("nsu=http://example.org/unknown;x")
    assert decoded.Name == "nsu=http://example.org/unknown;x"
    assert decoded.NamespaceIndex == 0


def test_qualified_name_bad_namespace_index_raises_ua_error() -> None:
    with pytest.raises(UaError):
        _decoder().decode_qualified_name({"Name": "x", "Uri": "abc"})


def test_raw_data_keeps_uatype_for_abstract_fields() -> None:
    ctx = JsonContext(JsonEncoding.VERBOSE, raw_data=True)
    encoder = JsonEncoder(ctx)
    concrete_meta = ua.FieldMetaData(Name="A", BuiltInType=int(ua.VariantType.Int32), ValueRank=-1)
    abstract_meta = ua.FieldMetaData(Name="B", BuiltInType=int(ua.VariantType.Variant), ValueRank=-1)

    concrete = encoder.encode_field_variant(ua.Variant(1, ua.VariantType.Int32), concrete_meta)
    abstract = encoder.encode_field_variant(
        ua.Variant(ua.Variant(2, ua.VariantType.Int32), ua.VariantType.Variant), abstract_meta
    )

    assert concrete == 1
    assert abstract["UaType"] == int(ua.VariantType.Variant)


def test_verbose_enum_field_uses_verbose_enum_encoding() -> None:
    meta = ua.FieldMetaData(
        Name="State",
        BuiltInType=int(ua.VariantType.Int32),
        DataType=ua.NodeId(ua.ObjectIds.ServerState),
        ValueRank=-1,
    )

    verbose = _encoder(JsonEncoding.VERBOSE).encode_field_variant(ua.Variant(3, ua.VariantType.Int32), meta)
    compact = _encoder(JsonEncoding.COMPACT).encode_field_variant(ua.Variant(3, ua.VariantType.Int32), meta)
    array = _encoder(JsonEncoding.VERBOSE).encode_field_variant(ua.Variant([3, 1], ua.VariantType.Int32), meta)

    assert verbose == "Suspended_3"
    assert compact == 3
    assert array == ["Suspended_3", "Failed_1"]
    decoded = _decoder(JsonEncoding.VERBOSE).decode_field_value("Suspended_3", ua.VariantType.Int32, meta.DataType, -1)
    assert decoded.Value == 3


def test_compact_structure_without_encoding_mask_decodes_empty() -> None:
    decoded = _decoder(JsonEncoding.COMPACT).decode_structure(ua.Argument, {})
    assert decoded.Name is None


@dataclass
class _DefaultsStructure:
    Text: "ua.String" = ""
    Numbers: "list[ua.Int32]" = field(default_factory=list)
    Id: "ua.NodeId" = field(default_factory=ua.NodeId)
    Note: "ua.LocalizedText" = field(default_factory=ua.LocalizedText)
    Key: "ua.Guid" = field(default_factory=lambda: ua.Guid(int=0))


def test_compact_omits_type_defaults() -> None:
    value = _DefaultsStructure()

    encoded = _encoder(JsonEncoding.COMPACT).encode_structure(value)

    assert encoded == {}
    assert _decoder().decode_structure(_DefaultsStructure, {}) == value


def test_compact_keeps_non_default_values_and_verbose_keeps_all() -> None:
    value = _DefaultsStructure(Text="x", Numbers=[0], Id=ua.NodeId(5), Note=ua.LocalizedText("n"), Key=ua.Guid(int=7))

    encoded = _encoder(JsonEncoding.COMPACT).encode_structure(value)
    assert encoded["Text"] == "x"
    assert encoded["Numbers"] == [0]
    assert set(encoded) == {"Text", "Numbers", "Id", "Note", "Key"}

    verbose = _encoder(JsonEncoding.VERBOSE).encode_structure(_DefaultsStructure())
    assert set(verbose) == {"Text", "Numbers", "Id", "Note", "Key"}
    assert verbose["Text"] == ""

    assert _decoder().decode_structure(_DefaultsStructure, encoded) == value


@dataclass
class _ExtensionHolder:
    Body: "ua.ExtensionObject" = field(default_factory=ua.ExtensionObject)


def test_default_extension_object_encoding() -> None:
    assert _encoder(JsonEncoding.VERBOSE).encode_extension_object(ua.ExtensionObject()) == {}
    assert _encoder(JsonEncoding.COMPACT).encode_extension_object(ua.ExtensionObject()) is None

    holder = _ExtensionHolder()
    verbose = _encoder(JsonEncoding.VERBOSE).encode_structure(holder)
    compact = _encoder(JsonEncoding.COMPACT).encode_structure(holder)
    assert verbose == {"Body": {}}
    assert compact == {}
    assert _decoder(JsonEncoding.VERBOSE).decode_structure(_ExtensionHolder, verbose) == holder
    assert _decoder().decode_structure(_ExtensionHolder, compact) == holder


def test_default_extension_object_in_variant() -> None:
    variant = ua.Variant(ua.ExtensionObject(), ua.VariantType.ExtensionObject)
    for encoding in (JsonEncoding.COMPACT, JsonEncoding.VERBOSE):
        encoded = _encoder(encoding).encode_variant(variant)
        decoded = _decoder(encoding).decode_variant(encoded)
        assert decoded.VariantType is ua.VariantType.ExtensionObject
        assert decoded.Value == ua.ExtensionObject()


@pytest.mark.parametrize("encoding", [JsonEncoding.COMPACT, JsonEncoding.VERBOSE])
@pytest.mark.parametrize("variant_type", [ua.VariantType.QualifiedName, ua.VariantType.XmlElement])
def test_null_qualified_name_and_xml_element_are_decoded(encoding: JsonEncoding, variant_type: ua.VariantType) -> None:
    null_value: Any = ua.QualifiedName()
    if variant_type is ua.VariantType.XmlElement:
        null_value = ua.XmlElement()
        null_value.Value = None

    scalar = _encoder(encoding).encode_variant(ua.Variant(null_value, variant_type))
    assert scalar.get("Value") is None
    decoded = _decoder(encoding).decode_variant(scalar)
    assert decoded.VariantType is variant_type
    assert decoded.Value == type(null_value)()

    array = _encoder(encoding).encode_variant(ua.Variant([null_value], variant_type))
    assert array == {"UaType": int(variant_type), "Value": [None]}
    assert _decoder(encoding).decode_variant(array).Value == [type(null_value)()]


def test_qualified_name_without_name_is_not_encoded_as_none_text() -> None:
    assert _encoder().encode_qualified_name(ua.QualifiedName(None, 2)) == "2:"


def _broker_writer_group(queue_name: str | None = None) -> ua.WriterGroupDataType:
    transport = ua.BrokerWriterGroupTransportDataType()
    if queue_name is not None:
        transport.QueueName = queue_name
    return ua.WriterGroupDataType(Name="G", TransportSettings=transport)


def test_allow_subtype_field_encodes_subtype_id_and_roundtrips() -> None:
    broker_id = ua.NodeId(ua.ObjectIds.BrokerWriterGroupTransportDataType).to_string()
    group = _broker_writer_group("custom/request")

    compact = _encoder(JsonEncoding.COMPACT).encode_structure(group)
    assert compact["TransportSettings"] == {"UaTypeId": broker_id, "QueueName": "custom/request"}
    decoded_compact = _decoder(JsonEncoding.COMPACT).decode_structure(ua.WriterGroupDataType, compact)
    assert isinstance(decoded_compact.TransportSettings, ua.BrokerWriterGroupTransportDataType)
    assert decoded_compact.TransportSettings.QueueName == "custom/request"

    verbose = _encoder(JsonEncoding.VERBOSE).encode_structure(group)
    assert verbose["TransportSettings"]["UaTypeId"] == broker_id
    decoded_verbose = _decoder(JsonEncoding.VERBOSE).decode_structure(ua.WriterGroupDataType, verbose)
    assert isinstance(decoded_verbose.TransportSettings, ua.BrokerWriterGroupTransportDataType)
    assert decoded_verbose.TransportSettings.QueueName == "custom/request"


def test_allow_subtype_field_with_declared_type_omits_subtype_id() -> None:
    group = ua.WriterGroupDataType(Name="G", TransportSettings=ua.WriterGroupTransportDataType())
    encoded = _encoder(JsonEncoding.VERBOSE).encode_structure(group)
    assert encoded["TransportSettings"] == {}
    decoded = _decoder(JsonEncoding.VERBOSE).decode_structure(ua.WriterGroupDataType, encoded)
    assert type(decoded.TransportSettings) is ua.WriterGroupTransportDataType


def test_allow_subtype_field_flat_json_decodes_as_declared_base() -> None:
    decoded = _decoder().decode_structure(ua.WriterGroupDataType, {"TransportSettings": {"QueueName": "x"}})
    assert type(decoded.TransportSettings) is ua.WriterGroupTransportDataType


def test_allow_subtype_field_unknown_subtype_id_raises() -> None:
    obj = {"TransportSettings": {"UaTypeId": "s=not_registered"}}
    with pytest.raises(UaError, match="Unknown DataType"):
        _decoder().decode_structure(ua.WriterGroupDataType, obj)


def test_allow_subtype_field_unrelated_subtype_id_raises() -> None:
    unrelated = ua.NodeId(ua.ObjectIds.NetworkAddressUrlDataType).to_string()
    obj = {"TransportSettings": {"UaTypeId": unrelated}}
    with pytest.raises(UaError, match="not a subtype"):
        _decoder().decode_structure(ua.WriterGroupDataType, obj)


def test_non_reversible_allow_subtype_field_omits_subtype_id() -> None:
    encoded = _encoder(JsonEncoding.NON_REVERSIBLE).encode_structure(_broker_writer_group("custom/request"))
    assert "UaTypeId" not in encoded["TransportSettings"]
    decoded = _decoder(JsonEncoding.NON_REVERSIBLE).decode_structure(ua.WriterGroupDataType, encoded)
    assert type(decoded.TransportSettings) is ua.WriterGroupTransportDataType


def test_connection_address_subtype_roundtrips() -> None:
    url_id = ua.NodeId(ua.ObjectIds.NetworkAddressUrlDataType).to_string()
    connection = ua.PubSubConnectionDataType(
        Name="c",
        Address=ua.NetworkAddressUrlDataType(NetworkInterface="eth0", Url="opc.udp://224.0.0.1:4840"),
    )
    encoded = _encoder().encode_structure(connection)
    assert encoded["Address"]["UaTypeId"] == url_id
    decoded = _decoder().decode_structure(ua.PubSubConnectionDataType, encoded)
    assert isinstance(decoded.Address, ua.NetworkAddressUrlDataType)
    assert decoded.Address.Url == "opc.udp://224.0.0.1:4840"
    assert decoded.Address.NetworkInterface == "eth0"


def test_allow_subtype_field_decodes_body_form() -> None:
    broker_id = ua.NodeId(ua.ObjectIds.BrokerWriterGroupTransportDataType).to_string()
    obj = {"TransportSettings": {"TypeId": broker_id, "Body": {"QueueName": "custom/request"}}}
    decoded = _decoder().decode_structure(ua.WriterGroupDataType, obj)
    assert isinstance(decoded.TransportSettings, ua.BrokerWriterGroupTransportDataType)
    assert decoded.TransportSettings.QueueName == "custom/request"


def test_allow_subtype_field_reversible_uses_type_id_and_body() -> None:
    broker_nodeid = ua.NodeId(ua.ObjectIds.BrokerWriterGroupTransportDataType)
    encoded = _encoder(JsonEncoding.REVERSIBLE).encode_structure(_broker_writer_group("custom/request"))
    assert encoded["TransportSettings"]["TypeId"] == {"Id": int(broker_nodeid.Identifier)}
    assert encoded["TransportSettings"]["Body"] == {"QueueName": "custom/request"}
    decoded = _decoder(JsonEncoding.REVERSIBLE).decode_structure(ua.WriterGroupDataType, encoded)
    assert isinstance(decoded.TransportSettings, ua.BrokerWriterGroupTransportDataType)
    assert decoded.TransportSettings.QueueName == "custom/request"


def test_allow_subtype_field_nested_extension_object_keeps_its_subtype() -> None:
    published = ua.PublishedDataSetDataType(
        Name="ds",
        DataSetSource=ua.PublishedDataItemsDataType(
            PublishedData=[
                ua.PublishedVariableDataType(
                    PublishedVariable=ua.NodeId(2, 1234),
                    SubstituteValue=ua.Variant(ua.Range(Low=0.5, High=1.5), ua.VariantType.ExtensionObject),
                )
            ]
        ),
    )

    encoded = _encoder(JsonEncoding.VERBOSE).encode_structure(published)
    range_id = ua.NodeId(ua.ObjectIds.Range).to_string()
    items_id = ua.NodeId(ua.ObjectIds.PublishedDataItemsDataType).to_string()
    assert encoded["DataSetSource"]["UaTypeId"] == items_id
    assert encoded["DataSetSource"]["PublishedData"][0]["SubstituteValue"]["Value"]["UaTypeId"] == range_id

    decoded = _decoder(JsonEncoding.VERBOSE).decode_structure(ua.PublishedDataSetDataType, encoded)
    assert isinstance(decoded.DataSetSource, ua.PublishedDataItemsDataType)
    nested = decoded.DataSetSource.PublishedData[0].SubstituteValue.Value
    assert isinstance(nested, ua.Range)
    assert nested.Low == 0.5
    assert nested.High == 1.5


def test_extension_object_array_field_encodes_uniformly_without_subtype_id() -> None:
    meta = ua.FieldMetaData(
        Name="r",
        BuiltInType=int(ua.VariantType.ExtensionObject),
        DataType=ua.NodeId(ua.ObjectIds.Range),
        ValueRank=-1,
    )
    variant = ua.Variant(
        [ua.Range(Low=0.5, High=1.5), ua.Range(Low=1.0, High=2.0), ua.Range(Low=2.0, High=3.0)],
        ua.VariantType.ExtensionObject,
    )
    expected = [{"Low": 0.5, "High": 1.5}, {"Low": 1.0, "High": 2.0}, {"Low": 2.0, "High": 3.0}]

    for encoding in (JsonEncoding.COMPACT, JsonEncoding.VERBOSE):
        encoded = _encoder(encoding).encode_field_variant(variant, meta)
        assert encoded == expected
        decoded = _decoder(encoding).decode_field_value(encoded, ua.VariantType.ExtensionObject, meta.DataType, -1)
        assert list(decoded.Value) == [
            ua.Range(Low=0.5, High=1.5),
            ua.Range(Low=1.0, High=2.0),
            ua.Range(Low=2.0, High=3.0),
        ]


def test_allow_subtype_list_field_keeps_item_subtypes() -> None:
    transport = ua.DatagramConnectionTransport2DataType(
        DatagramQos=[ua.ReceiveQosPriorityDataType(PriorityLabel="high")],
    )

    encoded = _encoder().encode_structure(transport)
    qos_id = ua.NodeId(ua.ObjectIds.ReceiveQosPriorityDataType).to_string()
    assert encoded["DatagramQos"][0]["UaTypeId"] == qos_id

    decoded = _decoder().decode_structure(ua.DatagramConnectionTransport2DataType, encoded)
    assert isinstance(decoded.DatagramQos[0], ua.ReceiveQosPriorityDataType)
    assert decoded.DatagramQos[0].PriorityLabel == "high"
