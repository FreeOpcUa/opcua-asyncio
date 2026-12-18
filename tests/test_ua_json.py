"""Tests for the OPC UA JSON data encoding of asyncua.ua.ua_json (OPC 10000-6, 5.4)."""

from dataclasses import dataclass, field
from enum import IntEnum

import pytest

from asyncua import ua
from asyncua.ua.ua_json import JsonContext, JsonDecoder, JsonEncoder, JsonEncoding
from asyncua.ua.uaerrors import UaError


def _encoder(encoding: JsonEncoding = JsonEncoding.COMPACT) -> JsonEncoder:
    return JsonEncoder(JsonContext(encoding))


def _decoder(encoding: JsonEncoding = JsonEncoding.COMPACT) -> JsonDecoder:
    return JsonDecoder(JsonContext(encoding))


def test_diagnostic_info_has_no_encoding_mask_and_omits_unset_fields() -> None:
    # Table 38: DiagnosticInfo is a plain structure without an EncodingMask,
    # fields with the default (-1) are omitted in both encodings
    info = ua.DiagnosticInfo(SymbolicId=5)

    compact = _encoder(JsonEncoding.COMPACT).encode_structure(info)
    verbose = _encoder(JsonEncoding.VERBOSE).encode_structure(info)

    assert "EncodingMask" not in compact
    assert "EncodingMask" not in verbose
    assert compact == {"SymbolicId": 5}
    assert verbose == {"SymbolicId": 5}


def test_diagnostic_info_keeps_zero_values() -> None:
    # 0 is not the type default (-1), so it must survive a CompactEncoding round trip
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


def test_expanded_nodeid_server_uri_form_keeps_raw_identifier() -> None:
    # §5.1.12 Table 6 abnormal state: svu= keeps the remainder as a String identifier
    decoded = _decoder().decode_expanded_nodeid("svu=http://srv.example/x;i=5")

    assert decoded.Identifier == "i=5"
    assert decoded.NodeIdType is ua.NodeIdType.String
    assert decoded.NamespaceIndex == 0
    assert decoded.ServerIndex == 0


def test_expanded_nodeid_invalid_server_index_raises_ua_error() -> None:
    with pytest.raises(UaError):
        _decoder().decode_expanded_nodeid("svr=abc;i=5")


def test_non_reversible_multidimensional_variant_encodes_nested_arrays() -> None:
    # Annex H.8: NonReversible multidimensional arrays are nested JSON arrays
    variant = ua.Variant([1, 2, 3, 4], ua.VariantType.Int32, [2, 2], True)

    encoded = _encoder(JsonEncoding.NON_REVERSIBLE).encode_variant(variant)

    assert encoded == [[1, 2], [3, 4]]


def test_nested_arrays_decode_into_flat_value_with_dimensions() -> None:
    # Annex H.9: nested JSON arrays decode to the flat value plus Dimensions
    decoded = _decoder(JsonEncoding.NON_REVERSIBLE).decode_variant([[1, 2], [3, 4]], ua.VariantType.Int32)

    assert decoded.Dimensions == [2, 2]
    assert decoded.Value == [[1, 2], [3, 4]]
    assert decoded.is_array


@dataclass
class MatrixStructure:
    Items: "list[ua.Int32]" = field(default_factory=list)


def test_multidimensional_array_field_uses_table_44_layout() -> None:
    # Table 44: multidimensional arrays outside Variants are {"Array": ..., "Dimensions": ...}
    value = MatrixStructure(Items=[[1, 2], [3, 4]])  # type: ignore[arg-type]

    encoded = _encoder(JsonEncoding.COMPACT).encode_structure(value)

    assert encoded == {"Items": {"Array": [1, 2, 3, 4], "Dimensions": [2, 2]}}
    decoded = _decoder().decode_structure(MatrixStructure, encoded)
    assert decoded.Items == [1, 2, 3, 4]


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
    # Findings 7/16: malformed input must raise UaError, never ValueError/TypeError
    with pytest.raises(UaError):
        _decoder().decode_structure(_LevelStructure, {"Level": bad})


def test_qualified_name_unmappable_namespace_keeps_raw_text() -> None:
    # 5.4.2.14 abnormal state: an nsu= that is not in the namespace table keeps the raw text
    decoded = _decoder().decode_qualified_name("nsu=http://example.org/unknown;x")
    assert decoded.Name == "nsu=http://example.org/unknown;x"
    assert decoded.NamespaceIndex == 0


def test_qualified_name_bad_namespace_index_raises_ua_error() -> None:
    with pytest.raises(UaError):
        _decoder().decode_qualified_name({"Name": "x", "Uri": "abc"})


def test_raw_data_keeps_uatype_for_abstract_fields() -> None:
    # 5.4.1: in RawData mode UaType is omitted for concrete types but kept for abstract ones
    ctx = JsonContext(JsonEncoding.VERBOSE, raw_data=True)
    encoder = JsonEncoder(ctx)
    concrete_meta = ua.FieldMetaData(Name="A", BuiltInType=int(ua.VariantType.Int32), ValueRank=-1)
    abstract_meta = ua.FieldMetaData(Name="B", BuiltInType=int(ua.VariantType.Variant), ValueRank=-1)

    concrete = encoder.encode_field_variant(ua.Variant(1, ua.VariantType.Int32), concrete_meta)
    abstract = encoder.encode_field_variant(ua.Variant(ua.Variant(2, ua.VariantType.Int32), ua.VariantType.Variant), abstract_meta)

    assert concrete == 1
    assert abstract["UaType"] == int(ua.VariantType.Variant)


def test_compact_structure_without_encoding_mask_decodes_empty() -> None:
    # C6: a missing EncodingMask in CompactEncoding means "all optional fields unset"
    decoded = _decoder(JsonEncoding.COMPACT).decode_structure(ua.Argument, {})
    assert decoded.Name is None