"""Tests for the OPC UA JSON data encoding of asyncua.ua.ua_json (OPC 10000-6, 5.4)."""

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