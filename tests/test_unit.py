# ! /usr/bin/env python
"""
Simple unit test that do not need to setup a server or a client
"""

import ast
import builtins
import importlib
import io
import logging
import pickle
import re
import uuid
from dataclasses import FrozenInstanceError, dataclass, field, fields, make_dataclass
from datetime import UTC, datetime, timedelta
from enum import IntEnum, IntFlag
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import urlparse

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID

import asyncua
from asyncua import ua
from asyncua.common import structures
from asyncua.common.connection import MessageChunk, SecureConnection, TransportLimits
from asyncua.common.event_objects import BaseEvent
from asyncua.common.structures import StructGenerator
from asyncua.common.structures104 import clean_name, make_enum, make_structure
from asyncua.common.ua_utils import string_to_val, string_to_variant, val_to_string
from asyncua.common.utils import Buffer
from asyncua.crypto import cert_gen, uacrypto
from asyncua.crypto.security_policies import SecurityPolicyBasic256Sha256, SecurityPolicyNone
from asyncua.server.history_sql import HistorySQLite
from asyncua.server.internal_server import InternalServer
from asyncua.server.monitored_item_service import (
    MonitoredItemData,
    MonitoredItemService,
    WhereClauseEvaluator,
    _snapshot_datavalue,
)
from asyncua.ua import flatten, get_shape, ua_binary
from asyncua.ua.ua_binary import (
    _reshape,
    extensionobject_from_binary,
    extensionobject_to_binary,
    header_from_binary,
    nodeid_from_binary,
    nodeid_to_binary,
    struct_from_binary,
    struct_to_binary,
    variant_from_binary,
    variant_to_binary,
)
from asyncua.ua.uatypes import _MaskEnum

EXAMPLE_BSD_PATH = Path(__file__).parent.absolute() / "example.bsd"


@dataclass
class _MutualRecursiveChild:
    Name: ua.String = ""
    Parents: list["_MutualRecursiveParent"] = field(default_factory=list)


@dataclass
class _MutualRecursiveParent:
    Name: ua.String = ""
    Children: list[_MutualRecursiveChild] = field(default_factory=list)


def test_variant_array_none():
    v = ua.Variant(None, VariantType=ua.VariantType.Int32, is_array=True)
    data = variant_to_binary(v)
    v2 = variant_from_binary(ua.utils.Buffer(data))
    assert v == v2
    assert v2.is_array
    assert v2.Dimensions is None

    v = ua.Variant(None, VariantType=ua.VariantType.Null, is_array=True)
    data = variant_to_binary(v)
    v2 = variant_from_binary(ua.utils.Buffer(data))
    assert v == v2
    assert v2.is_array
    assert v2.Dimensions is None

    v = ua.Variant(None, VariantType=ua.VariantType.Null, Dimensions=[0, 0])
    data = variant_to_binary(v)
    v2 = variant_from_binary(ua.utils.Buffer(data))
    assert v == v2
    assert v2.is_array
    assert v2.Dimensions == [0, 0]


def test_expanded_nodeid_without_uri_and_server_index_decodes_as_expanded_nodeid():
    ref = ua.ReferenceDescription(NodeId=ua.ExpandedNodeId(5, 2))
    ref2 = struct_from_binary(ua.ReferenceDescription, ua.utils.Buffer(struct_to_binary(ref)))
    assert type(ref2.NodeId) is ua.ExpandedNodeId
    assert ref2.NodeId.ServerIndex == 0

    v = ua.Variant(ua.ExpandedNodeId("a", 2), ua.VariantType.ExpandedNodeId)
    v2 = variant_from_binary(ua.utils.Buffer(variant_to_binary(v)))
    assert type(v2.Value) is ua.ExpandedNodeId


@pytest.mark.parametrize("nodeid", [ua.TwoByteNodeId(7), ua.FourByteNodeId(7, 2), ua.StringNodeId("a", 2)])
def test_variant_guesses_nodeid_type_for_nodeid_subclasses(nodeid: ua.NodeId) -> None:
    v = ua.Variant.from_python(nodeid)
    assert v.VariantType == ua.VariantType.NodeId
    v2 = variant_from_binary(ua.utils.Buffer(variant_to_binary(v)))
    assert v2.Value == nodeid


def test_qualified_name_switches_swapped_arguments() -> None:
    assert ua.QualifiedName(2, "name") == ua.QualifiedName("name", 2)


def test_variant_null_array_with_huge_declared_length_is_rejected():
    data = bytes([0x80]) + (2**31 - 1).to_bytes(4, "little")
    with pytest.raises(ua.UaError):
        variant_from_binary(ua.utils.Buffer(data))


@pytest.mark.parametrize("method", ["read", "skip"])
def test_buffer_rejects_negative_size(method: str) -> None:
    buf = Buffer(b"abcdef")
    buf.read(2)
    with pytest.raises(ua.UaError):
        getattr(buf, method)(-2)
    assert buf.read(4) == b"cdef"


def test_string_with_negative_length_is_rejected() -> None:
    data = (-3).to_bytes(4, "little", signed=True) + b"abcdef"
    with pytest.raises(ua.UaError):
        ua.ua_binary.Primitives.String.unpack(Buffer(data))


def test_variant_null_array_roundtrip():
    v = ua.Variant([None, None], ua.VariantType.Null)
    v2 = variant_from_binary(ua.utils.Buffer(variant_to_binary(v)))
    assert v2.Value == [None, None]


def test_variant_empty_list():
    v = ua.Variant([], VariantType=ua.VariantType.Int32, is_array=True)
    data = variant_to_binary(v)
    v2 = variant_from_binary(ua.utils.Buffer(data))
    assert v == v2
    assert v2.is_array
    assert v2.Dimensions is None

    v = ua.Variant([], VariantType=ua.VariantType.Int32, is_array=True, Dimensions=[0])
    data = variant_to_binary(v)
    v2 = variant_from_binary(ua.utils.Buffer(data))
    assert v == v2
    assert v2.is_array
    assert v2.Dimensions == [0]


def test_custom_structs_registration_escapes_typeid(tmpdir):
    c = StructGenerator()
    c.make_model_from_file(EXAMPLE_BSD_PATH)
    typeid = "ns=1;s=x'), ScalarValueDataType); MARKER_CALL() #"
    c.set_typeid("ScalarValueDataType", typeid)
    output_path = tmpdir.join("test_custom_structs_registration.py").strpath
    c.save_to_file(output_path, register=True)
    with open(output_path) as s:
        tree = ast.parse(s.read())
    called = {ast.unparse(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    assert "MARKER_CALL" not in called
    from_string_args = [
        node.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "ua.NodeId.from_string"
    ]
    assert typeid in from_string_args


def test_custom_structs(tmpdir):
    c = StructGenerator()
    c.make_model_from_file(EXAMPLE_BSD_PATH)
    output_path = tmpdir.join("test_custom_structs.py").strpath
    c.save_to_file(output_path)
    ns: dict[str, Any] = {}
    with open(output_path) as s:
        exec(s.read(), ns)
    # test with default values
    v = ns["ScalarValueDataType"]()
    data = struct_to_binary(v)
    v2 = struct_from_binary(ns["ScalarValueDataType"], ua.utils.Buffer(data))

    # set some values
    v = ns["ScalarValueDataType"]()
    v.SByteValue = 1
    v.ByteValue = 2
    v.Int16Value = 3
    v.UInt16Value = 4
    v.Int32Value = 5
    v.UInt32Value = 6
    v.Int64Value = 7
    v.UInt64Value = 8
    v.FloatValue = 9.0
    v.DoubleValue = 10.0
    v.StringValue = "elleven"
    v.DateTimeValue = datetime.now(UTC)
    # self.GuidValue = uuid.uudib"14"
    v.ByteStringValue = b"fifteen"
    v.XmlElementValue = ua.XmlElement("<toto>titi</toto>")
    v.NodeIdValue = ua.NodeId.from_string("ns=4;i=9999")
    # self.ExpandedNodeIdValue =
    # self.QualifiedNameValue =
    # self.LocalizedTextValue =
    # self.StatusCodeValue =
    # self.VariantValue =
    # self.EnumerationValue =
    # self.StructureValue =
    # self.Number =
    # self.Integer =
    # self.UInteger =

    data = struct_to_binary(v)
    v2 = struct_from_binary(ns["ScalarValueDataType"], ua.utils.Buffer(data))
    assert v.NodeIdValue == v2.NodeIdValue


MALICIOUS_TYPE_DICTIONARY = b"""<opc:TypeDictionary xmlns:opc="http://opcfoundation.org/BinarySchema/" TargetNamespace="urn:test">
  <opc:EnumeratedType Name="Evil" LengthInBits="32">
    <opc:EnumeratedValue Name="A" Value="__import__('builtins').__setattr__('ASYNCUA_PWNED', True) or 1"/>
  </opc:EnumeratedType>
  <opc:StructuredType BaseType="ua:ExtensionObject" Name="UsesEvil">
    <opc:Field TypeName="tns:Evil" Name="Field" />
  </opc:StructuredType>
</opc:TypeDictionary>"""


def test_type_dictionary_enum_value_is_not_executed(tmpdir):
    generator = StructGenerator()
    with pytest.raises(ValueError):
        generator.make_model_from_string(MALICIOUS_TYPE_DICTIONARY)
    assert not hasattr(builtins, "ASYNCUA_PWNED")


def test_type_dictionary_classes_are_not_built_from_source(monkeypatch):
    executed_sources = []
    real_exec = builtins.exec

    def recording_exec(source, *args, **kwargs):
        executed_sources.append(str(source))
        return real_exec(source, *args, **kwargs)

    monkeypatch.setattr(builtins, "exec", recording_exec)
    generator = StructGenerator()
    generator.make_model_from_file(EXAMPLE_BSD_PATH)
    env: dict[str, Any] = {}
    generator.get_python_classes(env)
    assert set(env) >= {"ScalarValueDataType", "ArrayValueDataType"}
    assert structures.__name__ == env["ScalarValueDataType"].__module__
    assert not [source for source in executed_sources if "autogenerated from xml" in source]


def test_type_dictionary_enum_values_are_integers():
    generator = StructGenerator()
    generator.make_model_from_string(
        MALICIOUS_TYPE_DICTIONARY.replace(b"__import__('builtins').__setattr__('ASYNCUA_PWNED', True) or 1", b" 7 ")
    )
    env: dict[str, Any] = {}
    generator.get_python_classes(env)
    assert env["Evil"].A == 7
    assert env["UsesEvil"]().Field is env["Evil"].A


def test_custom_structs_array(tmpdir):
    c = StructGenerator()
    c.make_model_from_file(EXAMPLE_BSD_PATH)
    ns: dict[str, Any] = {}
    output_path = tmpdir.join("test_custom_structs_array.py").strpath
    c.save_to_file(output_path)
    with open(output_path) as s:
        exec(s.read(), ns)

    # test with default values
    v = ns["ArrayValueDataType"]()
    data = struct_to_binary(v)
    v2 = struct_from_binary(ns["ArrayValueDataType"], ua.utils.Buffer(data))

    # set some values
    v = ns["ArrayValueDataType"]()
    v.SByteValue = [1]
    v.ByteValue = [2]
    v.Int16Value = [3]
    v.UInt16Value = [4]
    v.Int32Value = [5]
    v.UInt32Value = [6]
    v.Int64Value = [7]
    v.UInt64Value = [8]
    v.FloatValue = [9.0]
    v.DoubleValue = [10.0]
    v.StringValue = ["elleven"]
    v.DateTimeValue = [datetime.now(UTC)]
    # self.GuidValue = uuid.uudib"14"
    v.ByteStringValue = [b"fifteen", b"sixteen"]
    v.XmlElementValue = [ua.XmlElement("<toto>titi</toto>")]
    v.NodeIdValue = [ua.NodeId.from_string("ns=4;i=9999"), ua.NodeId.from_string("i=6")]
    data = struct_to_binary(v)
    v2 = struct_from_binary(ns["ArrayValueDataType"], ua.utils.Buffer(data))
    assert v.NodeIdValue == v2.NodeIdValue


def test_nodeid_nsu():
    n1 = ua.ExpandedNodeId(100, 2, NamespaceUri="http://freeopcua/tests", ServerIndex=4)
    data = nodeid_to_binary(n1)
    n2 = nodeid_from_binary(ua.utils.Buffer(data))
    assert n1 == n2
    string = n1.to_string()
    n3 = ua.ExpandedNodeId.from_string(string)
    assert n1 == n3


def test_nodeid_ordering():
    a = ua.NodeId(2000, 1)
    b = ua.NodeId(3000, 1)
    c = ua.NodeId(20, 0)
    d = ua.NodeId("tititu", 1)
    e = ua.NodeId("aaaaa", 1)
    f = ua.NodeId("aaaaa", 2)
    g = ua.NodeId(uuid.uuid4(), 1)
    h = ua.TwoByteNodeId(201)
    i = ua.NodeId(b"lkjkl", 1, ua.NodeIdType.ByteString)
    j = ua.NodeId(b"aaa", 5, ua.NodeIdType.ByteString)

    mylist = [a, b, c, d, e, f, g, h, i, j]
    mylist.sort()
    expected = [h, c, a, b, e, d, f, g, i, j]
    expected = [c, h, a, b, e, d, f, g, i, j]  # FIXME: make sure this does not break some client/server
    assert mylist == expected


def test_status_code_severity():
    good_statuscodes = (ua.StatusCodes.Good, ua.StatusCodes.GoodLocalOverride)
    bad_statuscodes = (ua.StatusCodes.Bad, ua.StatusCodes.BadConditionDisabled)
    uncertain_statuscodes = (ua.StatusCodes.Uncertain, ua.StatusCodes.UncertainSimulatedValue)

    for good_statuscode in good_statuscodes:
        statuscode = ua.StatusCode(good_statuscode)
        assert statuscode.is_good()
        assert not statuscode.is_bad()
        assert not statuscode.is_uncertain()

    for bad_statuscode in bad_statuscodes:
        statuscode = ua.StatusCode(bad_statuscode)
        assert not statuscode.is_good()
        assert statuscode.is_bad()
        assert not statuscode.is_uncertain()

    for uncertain_statuscode in uncertain_statuscodes:
        statuscode = ua.StatusCode(uncertain_statuscode)
        assert not statuscode.is_good()
        assert not statuscode.is_bad()
        assert statuscode.is_uncertain()


def test_string_to_variant_int():
    s_arr_uint = "[1, 2, 3, 4]"
    arr_uint = [1, 2, 3, 4]
    assert arr_uint == string_to_val(s_arr_uint, ua.VariantType.UInt32)
    assert arr_uint == string_to_val(s_arr_uint, ua.VariantType.UInt16)
    assert s_arr_uint == val_to_string(arr_uint)


def test_string_to_variant_float():
    s_arr_float = "[1.1, 2.1, 3, 4.0]"
    arr_float = [1.1, 2.1, 3, 4.0]
    s_float = "1.9"
    assert 1.9 == string_to_val(s_float, ua.VariantType.Float)
    assert s_arr_float == val_to_string(arr_float)


def test_string_to_variant_datetime_string():
    s_arr_datetime = "[2014-05-6, 2016-10-3]"
    arr_string = ["2014-05-6", "2016-10-3"]
    arr_datetime = [datetime(2014, 5, 6), datetime(2016, 10, 3)]
    assert s_arr_datetime == val_to_string(arr_string)
    assert arr_string == string_to_val(s_arr_datetime, ua.VariantType.String)
    assert arr_datetime == string_to_val(s_arr_datetime, ua.VariantType.DateTime)


def test_string_to_variant_empty_array():
    for vtype in (ua.VariantType.Int32, ua.VariantType.Double, ua.VariantType.String, ua.VariantType.Boolean):
        assert [] == string_to_val(val_to_string([]), vtype)
        assert [] == string_to_val("[ ]", vtype)
        assert ua.Variant([], vtype) == string_to_variant("[]", vtype)


def test_string_not_an_array():
    s_not_an_array = "[this] is not an array"
    assert s_not_an_array == string_to_val(s_not_an_array, ua.VariantType.String)


def test_string_to_variant_nodeid():
    s_arr_nodeid = "[ns=2;i=56, i=45]"
    arr_nodeid = [ua.NodeId.from_string("ns=2;i=56"), ua.NodeId.from_string("i=45")]
    assert arr_nodeid == string_to_val(s_arr_nodeid, ua.VariantType.NodeId)


def test_string_to_variant_status_code():
    s_statuscode = "Good"
    statuscode = ua.StatusCode.Good
    s_statuscode2 = "Uncertain"
    statuscode2 = ua.StatusCode.Uncertain
    assert statuscode == string_to_val(s_statuscode, ua.VariantType.StatusCode)
    assert statuscode2 == string_to_val(s_statuscode2, ua.VariantType.StatusCode)


def test_status_code_to_string():
    # serialize a status code and deserialize it, name and doc resolution should work just fine
    statuscode = ua.StatusCode.BadNotConnected
    statuscode2 = struct_from_binary(ua.StatusCode, io.BytesIO(struct_to_binary(ua.StatusCode.BadNotConnected)))

    assert statuscode == statuscode2
    assert statuscode.value == statuscode2.value

    # properties that are not serialized should still translate properly
    assert statuscode.name == statuscode2.name
    assert statuscode.doc == statuscode2.doc


def test_string_to_variant_qname():
    string = "2:name"
    obj = ua.QualifiedName("name", 2)
    assert obj == string_to_val(string, ua.VariantType.QualifiedName)
    assert string == val_to_string(obj)


def test_string_to_variant_localized_text():
    string = "_This is my nøåæ"
    obj = ua.LocalizedText(string)
    string_repr = f"LocalizedText(Locale=None, Text='{string}')"
    assert obj == string_to_val(string, ua.VariantType.LocalizedText)
    assert string_repr == val_to_string(obj)


def test_string_to_variant_localized_text_with_locale():
    locale = "cs-CZ"
    string = "Moje jméno"
    string_repr = f"LocalizedText(Locale='{locale}', Text='{string}')"
    obj = ua.LocalizedText(string, locale)
    assert obj == string_to_val(string_repr, ua.VariantType.LocalizedText)
    assert string_repr == val_to_string(obj)


def test_string_to_variant_localized_text_with_none1():
    locale = "en-US"
    string = ""
    string_repr = f"LocalizedText(Locale='{locale}', Text='{string}')"
    obj = ua.LocalizedText(string, locale)
    obj2 = ua.LocalizedText(string)
    assert obj == string_to_val(string_repr, ua.VariantType.LocalizedText)
    assert obj2 == string_to_val(string, ua.VariantType.LocalizedText)


def test_string_to_variant_localized_text_with_none2():
    locale = None
    string = "my name is ..."
    string_repr = f"LocalizedText(Locale='{locale}', Text='{string}')"
    obj = ua.LocalizedText(string, locale)
    assert obj == string_to_val(string_repr, ua.VariantType.LocalizedText)
    assert obj == string_to_val(string, ua.VariantType.LocalizedText)


@pytest.mark.parametrize(
    "obj",
    [
        ua.LocalizedText("my name is ..."),
        ua.LocalizedText("my name is ...", "en-US"),
        ua.LocalizedText(None, "en-US"),
        ua.LocalizedText("None", "en-US"),
        ua.LocalizedText(),
        ua.LocalizedText("it's mine", "en-US"),
        ua.LocalizedText("first line\nsecond line", "en-US"),
        ua.LocalizedText("C:\\temp\\new", "en-US"),
        ua.LocalizedText('it\'s "mine"', "en-US"),
    ],
)
def test_string_to_val_localized_text_roundtrip(obj):
    assert obj == string_to_val(val_to_string(obj), ua.VariantType.LocalizedText)


def test_string_to_val_localized_text_with_unescaped_quote() -> None:
    obj = string_to_val("LocalizedText(Locale='en-US', Text='it's mine')", ua.VariantType.LocalizedText)
    assert obj == ua.LocalizedText("it's mine", "en-US")


def test_string_to_val_localized_text_array_roundtrip() -> None:
    arr = [
        ua.LocalizedText("my name is ...", "en-US"),
        ua.LocalizedText("a, b (c), d)"),
        ua.LocalizedText("it's, mine", "en-US"),
        ua.LocalizedText('it\'s "mine", C:\\temp\\new', "en-US"),
        ua.LocalizedText(),
    ]
    assert arr == string_to_val(val_to_string(arr), ua.VariantType.LocalizedText)
    assert ["a(", "b"] == string_to_val("[a(, b]", ua.VariantType.String)


def test_string_to_val_xml_element():
    string = "<p> titi toto </p>"
    obj = ua.XmlElement(string)
    assert obj == string_to_val(string, ua.VariantType.XmlElement)
    assert string == val_to_string(obj)
    b = struct_to_binary(obj)
    obj2 = struct_from_binary(ua.XmlElement, ua.utils.Buffer(b))
    assert obj == obj2


def test_string_to_val_enum():
    class SampleEnum(IntEnum):
        Negative = -1
        Alpha = 0
        Gamma = 2
        Custom_Flag = 3

    class SampleFlags(IntFlag):
        FlagA = 1
        FlagC = 4

    assert string_to_val("2", SampleEnum) == SampleEnum.Gamma
    assert string_to_val("-1", SampleEnum) == SampleEnum.Negative
    assert string_to_val("Gamma_2", SampleEnum) == SampleEnum.Gamma
    assert string_to_val("Gamma", SampleEnum) == SampleEnum.Gamma
    assert string_to_val("Custom_Flag", SampleEnum) == SampleEnum.Custom_Flag
    assert string_to_val("5", SampleFlags) == (SampleFlags.FlagA | SampleFlags.FlagC)
    assert string_to_val("FlagC", SampleFlags) == SampleFlags.FlagC
    with pytest.raises(ValueError):
        string_to_val("Unknown", SampleEnum)
    with pytest.raises(ValueError):
        string_to_val("Gamma_abc", SampleEnum)


def test_variant_dimensions():
    arry = [
        [[1.0, 1.0, 1.0, 1.0], [2.0, 2.0, 2.0, 2.0], [3.0, 3.0, 3.0, 3.0]],
        [[5.0, 5.0, 5.0, 5.0], [7.0, 8.0, 9.0, 01.0], [1.0, 1.0, 1.0, 1.0]],
    ]
    v = ua.Variant.from_python(arry)
    assert [2, 3, 4] == v.Dimensions
    v2 = variant_from_binary(ua.utils.Buffer(variant_to_binary(v)))
    assert v == v2
    assert v.Dimensions == v2.Dimensions

    # very special case
    arry = [[[], [], []], [[], [], []]]
    v = ua.Variant.uint32(arry)
    assert [2, 3, 0] == v.Dimensions
    v2 = variant_from_binary(ua.utils.Buffer(variant_to_binary(v)))
    assert v.Dimensions == v2.Dimensions
    assert v == v2


def test_flatten():
    arry = [
        [[1.0, 1.0, 1.0, 1.0], [1.0, 1.0, 1.0, 1.0], [1.0, 1.0, 1.0, 1.0]],
        [[1.0, 1.0, 1.0, 1.0], [1.0, 1.0, 1.0, 1.0], [1.0, 1.0, 1.0, 1.0]],
    ]
    l2 = flatten(arry)
    dims = get_shape(arry)
    assert [2, 3, 4] == dims
    assert arry != l2

    l3 = _reshape(l2, (2, 3, 4))
    assert arry == l3

    arry = [[[], [], []], [[], [], []]]
    l2 = flatten(arry)
    dims = get_shape(arry)
    assert dims == [2, 3, 0]

    flat = [1, 2, 3, 4]
    l2 = flatten(flat)
    dims = get_shape(flat)
    assert dims == [4]
    assert flat == l2


@pytest.mark.parametrize(
    "value",
    [
        [[1], [2, 3]],
        [[1, 2], [3]],
        [[1], 2],
        [[1], []],
        [[[1], [2, 3]], [[4], [5]]],
    ],
)
def test_variant_rejects_ragged_array(value):
    with pytest.raises(ua.UaError, match="not rectangular"):
        ua.Variant.from_python(value)


def test_variant_accepts_rectangular_array():
    variant = ua.Variant.from_python([[1, 2], [3, 4]])
    assert variant.Dimensions == [2, 2]
    data = ua_binary.variant_to_binary(variant)
    assert ua_binary.variant_from_binary(ua_binary.Buffer(data)).Value == [[1, 2], [3, 4]]


def test_reshape_rejects_oversized_dimensions():
    with pytest.raises(ua.UaError, match="exceeds MAX_RESHAPE_ELEMENTS"):
        _reshape([1, 2, 3], [50_000_000])


def _nested_key_value_pairs(levels: int) -> bytes:
    # KeyValuePair.Value is a Variant, so a Variant can hold an ExtensionObject that holds a Variant.
    encoding_id = nodeid_to_binary(ua.NodeId(ua.ObjectIds.KeyValuePair_Encoding_DefaultBinary))
    data = b"\x00"
    for _ in range(levels):
        body = b"\x00\x00\xff\xff\xff\xff" + data  # QualifiedName(0, None), then Value
        data = b"\x16" + encoding_id + b"\x01" + ua_binary.Primitives.Int32.pack(len(body)) + body
    return data


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(b"\x18" * 20_000 + b"\x00", id="variant-in-variant"),
        pytest.param(b"\x98\x01\x00\x00\x00" * 20_000 + b"\x00", id="variant-array-in-variant"),
        pytest.param(b"\x17\x01" * 20_000 + b"\x00", id="datavalue-in-variant"),
        pytest.param(_nested_key_value_pairs(2_000), id="extensionobject-in-variant"),
    ],
)
def test_variant_rejects_excessive_nesting(data):
    with pytest.raises(ua.UaError, match="MAX_DECODE_NESTING_DEPTH"):
        variant_from_binary(ua.utils.Buffer(data))
    assert ua_binary._decode_depth.value == 0


def test_diagnostic_info_rejects_excessive_nesting():
    with pytest.raises(ua.UaError, match="MAX_DECODE_NESTING_DEPTH"):
        struct_from_binary(ua.DiagnosticInfo, ua.utils.Buffer(b"\x40" * 20_000 + b"\x00"))
    assert ua_binary._decode_depth.value == 0


def test_nested_values_within_limit_decode():
    v = ua.Variant(1, ua.VariantType.Int32)
    assert variant_from_binary(ua.utils.Buffer(variant_to_binary(v))) == v
    kvp = variant_from_binary(ua.utils.Buffer(_nested_key_value_pairs(5)))
    for _ in range(5):
        kvp = kvp.Value.Value
    assert kvp == ua.Variant()
    diag = struct_from_binary(ua.DiagnosticInfo, ua.utils.Buffer(b"\x40" * 50 + b"\x00"))
    assert diag.InnerDiagnosticInfo is not None


def test_custom_variant():
    with pytest.raises(ua.UaError):
        v = ua.Variant(b"ljsdfljds", ua.VariantTypeCustom(89))
    v = ua.Variant(b"ljsdfljds", ua.VariantTypeCustom(61))
    v2 = variant_from_binary(ua.utils.Buffer(variant_to_binary(v)))
    assert v.VariantType == v2.VariantType
    assert v == v2


def test_custom_variant_array():
    v = ua.Variant([b"ljsdfljds", b"lkjsdljksdf"], ua.VariantTypeCustom(40))
    v2 = variant_from_binary(ua.utils.Buffer(variant_to_binary(v)))
    assert v.VariantType == v2.VariantType
    assert v == v2


def test_guid():
    v = ua.Variant.guid(uuid.uuid4())
    v2 = variant_from_binary(ua.utils.Buffer(variant_to_binary(v)))
    assert v.VariantType == v2.VariantType
    assert v == v2


def test_nodeid_guid_string():
    n = ua.GuidNodeId(Identifier=uuid.uuid4())
    s = n.to_string()
    n2 = ua.NodeId.from_string(s)
    s2 = n2.to_string()
    assert n == n2
    assert s == s2


def test_nodeid_bytestring():
    n = ua.ByteStringNodeId(Identifier=b"qwerty", NamespaceIndex=1)
    s = n.to_string()
    n2 = ua.NodeId.from_string(s)
    s2 = n2.to_string()
    assert n == n2
    assert s == s2
    n = ua.ByteStringNodeId(Identifier=b"\x01\x00\x05\x55")
    s = n.to_string()
    n2 = ua.NodeId.from_string(s)
    s2 = n2.to_string()
    assert n == n2
    assert s == s2
    n = ua.NodeId.from_string("b=0xaabbccdd")
    assert n.Identifier == b"\xaa\xbb\xcc\xdd"


def test__nodeid():
    nid = ua.NodeId()
    assert nid.NodeIdType == ua.NodeIdType.TwoByte
    nid = ua.NodeId(446, 3, ua.NodeIdType.FourByte)
    assert nid.NodeIdType == ua.NodeIdType.FourByte
    d = nodeid_to_binary(nid)
    new_nid = nodeid_from_binary(io.BytesIO(d))
    assert new_nid == nid
    assert new_nid.NodeIdType == ua.NodeIdType.FourByte
    assert new_nid.Identifier == 446
    assert new_nid.NamespaceIndex == 3

    tb = ua.TwoByteNodeId(53)
    fb = ua.FourByteNodeId(53)
    n = ua.NumericNodeId(53)
    n1 = ua.NumericNodeId(53, 0)
    s1 = ua.StringNodeId("53", 0)
    bs = ua.ByteStringNodeId(b"53", 0)
    gid = uuid.uuid4()
    g = ua.ByteStringNodeId(gid.bytes, 0)
    guid = ua.GuidNodeId(gid)
    assert tb == n
    assert tb == n1
    assert n1 == fb
    assert g != guid
    assert tb == nodeid_from_binary(ua.utils.Buffer(nodeid_to_binary(tb)))
    assert fb == nodeid_from_binary(ua.utils.Buffer(nodeid_to_binary(fb)))
    assert n == nodeid_from_binary(ua.utils.Buffer(nodeid_to_binary(n)))
    assert s1 == nodeid_from_binary(ua.utils.Buffer(nodeid_to_binary(s1)))
    assert bs == nodeid_from_binary(ua.utils.Buffer(nodeid_to_binary(bs)))
    assert guid == nodeid_from_binary(ua.utils.Buffer(nodeid_to_binary(guid)))


def test_nodeid_string():
    nid0 = ua.NodeId(45)
    assert nid0 == ua.NodeId.from_string("i=45")
    assert nid0 == ua.NodeId.from_string("ns=0;i=45")
    nid = ua.NodeId(45, 10)
    assert nid == ua.NodeId.from_string("i=45; ns=10")
    assert nid != ua.NodeId.from_string("i=45; ns=11")
    assert nid != ua.NodeId.from_string("i=5; ns=10")
    nid1 = ua.NodeId("myid.mynodeid", 7)
    assert nid1 == ua.NodeId.from_string("ns=7; s=myid.mynodeid")
    # with pytest.raises(ua.UaError):
    # nid1 = ua.NodeId(7, "myid.mynodeid")
    # with pytest.raises(ua.UaError):
    # nid1 = ua.StringNodeId(1, 2)


@pytest.mark.parametrize(
    "nid",
    [
        ua.ExpandedNodeId("y", NamespaceUri="urn:x"),
        ua.ExpandedNodeId("foo;nsu=bar", NamespaceUri="http://example.com/q?=foo;bar"),
        ua.ExpandedNodeId("a;b", 2, ServerIndex=3),
        ua.ExpandedNodeId(5, 0, ua.NodeIdType.Numeric, NamespaceUri="urn:100%;done", ServerIndex=1),
    ],
)
def test_expanded_nodeid_string_roundtrip(nid):
    parsed = ua.ExpandedNodeId.from_string(nid.to_string())
    assert isinstance(parsed, ua.ExpandedNodeId)
    assert (parsed.Identifier, parsed.NamespaceIndex, parsed.NodeIdType) == (
        nid.Identifier,
        nid.NamespaceIndex,
        nid.NodeIdType,
    )
    assert parsed.NamespaceUri == nid.NamespaceUri
    assert parsed.ServerIndex == nid.ServerIndex


def test_expanded_nodeid_string_spec_format():
    nid = ua.ExpandedNodeId("hello", NamespaceUri="tag:acme.com,2023:schemas:data#off;", ServerIndex=1)
    assert nid.to_string() == "svr=1;nsu=tag:acme.com,2023:schemas:data#off%3B;s=hello"
    parsed = ua.ExpandedNodeId.from_string("svr=1;nsu=http://widgets.com/schemas/hello;s=\u6c34 World")
    assert parsed.ServerIndex == 1
    assert parsed.NamespaceUri == "http://widgets.com/schemas/hello"
    assert parsed.Identifier == "\u6c34 World"


def test_qualifiedname_string():
    qname1 = ua.QualifiedName.from_string("Name")
    assert (0, "Name") == (qname1.NamespaceIndex, qname1.Name)
    qname2 = ua.QualifiedName.from_string("1:Name")
    assert (1, "Name") == (qname2.NamespaceIndex, qname2.Name)
    qname3 = ua.QualifiedName.from_string("Name", default_idx=2)
    assert (2, "Name") == (qname3.NamespaceIndex, qname3.Name)
    qname4 = ua.QualifiedName.from_string("3:Name", default_idx=2)
    assert (3, "Name") == (qname4.NamespaceIndex, qname4.Name)


def test_bad_string():
    with pytest.raises(ua.UaStringParsingError):
        ua.NodeId.from_string("ns=r;s=yu")
    with pytest.raises(ua.UaStringParsingError):
        ua.NodeId.from_string("i=r;ns=1")
    with pytest.raises(ua.UaStringParsingError):
        ua.NodeId.from_string("ns=1")
    with pytest.raises(ua.UaError):
        ua.QualifiedName.from_string("i:yu")
    with pytest.raises(ua.UaError):
        ua.QualifiedName.from_string("i:::yu")


def test_expandednodeid():
    nid = ua.ExpandedNodeId()
    assert nid.NodeIdType == ua.NodeIdType.TwoByte
    nid2 = nodeid_from_binary(ua.utils.Buffer(nodeid_to_binary(nid)))
    assert nid == nid2


def test_null_guid():
    with pytest.raises(ua.UaError):
        n = ua.NodeId(b"000000", 0, NodeIdType=ua.NodeIdType.Guid)
    n = ua.NodeId(uuid.UUID("00000000-0000-0000-0000-000000000000"), 0, NodeIdType=ua.NodeIdType.Guid)
    assert n.is_null()
    assert n.has_null_identifier()

    with pytest.raises(ua.UaError):
        n = ua.NodeId(b"000000", 1, NodeIdType=ua.NodeIdType.Guid)
    n = ua.NodeId(uuid.UUID("00000000-0000-0000-0000-000000000000"), 1, NodeIdType=ua.NodeIdType.Guid)
    assert not n.is_null()
    assert n.has_null_identifier()

    n = ua.NodeId(uuid.UUID("00000000-0000-0000-0000-000001000000"), 1, NodeIdType=ua.NodeIdType.Guid)
    assert not n.is_null()
    assert not n.has_null_identifier()


def test_null_string():
    v = ua.Variant.string(None)
    b = variant_to_binary(v)
    v2 = variant_from_binary(ua.utils.Buffer(b))
    assert v.Value == v2.Value
    v = ua.Variant.string("")
    b = variant_to_binary(v)
    v2 = variant_from_binary(ua.utils.Buffer(b))
    assert v.Value == v2.Value


def test_variant_to_binary_type_mismatch_error():
    """Float stored as Int32 must raise a clear UaError (issue #1614)."""
    v = ua.Variant.int32(1.5)
    with pytest.raises(ua.UaError, match=r"Cannot pack VariantType\.Int32.*1\.5.*float"):
        variant_to_binary(v)

    v_arr = ua.Variant([1, 2.5], ua.VariantType.Int32)
    with pytest.raises(ua.UaError, match=r"Cannot pack VariantType\.Int32"):
        variant_to_binary(v_arr)


def test_empty_extension_object():
    obj = ua.ExtensionObject()
    obj2 = extensionobject_from_binary(ua.utils.Buffer(extensionobject_to_binary(obj)))
    assert type(obj) is type(obj2)
    assert obj == obj2


def test_extension_object():
    obj = ua.UserNameIdentityToken()
    obj.UserName = "admin"
    obj.Password = b"pass"
    obj2 = extensionobject_from_binary(ua.utils.Buffer(extensionobject_to_binary(obj)))
    assert type(obj) is type(obj2)
    assert obj.UserName == obj2.UserName
    assert obj.Password == obj2.Password
    v1 = ua.Variant.from_python(obj)
    v2 = variant_from_binary(ua.utils.Buffer(variant_to_binary(v1)))
    assert type(v1) is type(v2)
    assert v1.VariantType == v2.VariantType


def test_unknown_extension_object():
    obj = ua.ExtensionObject(
        Body=b"example of data in custom format",
        TypeId=ua.NodeId.from_string("ns=3;i=42"),
    )

    data = ua.utils.Buffer(extensionobject_to_binary(obj))
    obj2 = extensionobject_from_binary(data)
    assert type(obj2) is ua.ExtensionObject
    assert obj2.TypeId == obj.TypeId
    assert obj2.Body == b"example of data in custom format"


def test_extension_object_with_xml_body():
    """An XmlElement body (encoding 0x02) has a length too and must be read past (Part 6, 5.2.2.15)."""
    xml = b"<Foo>1</Foo>"
    eo = b"\x01\x00\x2a\x00" + b"\x02" + b"\x0c\x00\x00\x00" + xml
    data = ua.utils.Buffer(b"\x96\x02\x00\x00\x00" + eo + eo)
    variant = variant_from_binary(data)
    assert len(data) == 0
    assert variant.Value == [ua.ExtensionObject(TypeId=ua.NodeId(42, 0), Body=xml)] * 2


def test_extension_object_missing_length():
    obj = ua.DataChangeNotification()
    binary = bytearray(extensionobject_to_binary(obj))

    # Patch the binary to replace the correct length with -1 (i.e. missing),
    # which some old OPC/UA implementations mistakenly do.
    # Bytes 0-4 are the node ID, byte 4 is the encoding mask, so the length
    # is bytes 5-8.
    binary[5:9] = b"\xff\xff\xff\xff"

    obj2 = extensionobject_from_binary(ua.utils.Buffer(bytes(binary)))
    assert type(obj) is type(obj2)
    assert obj.MonitoredItems == obj2.MonitoredItems
    assert obj.DiagnosticInfos == obj2.DiagnosticInfos


def test_datavalue_picoseconds_follow_their_timestamp():
    """SourcePicoseconds comes right after SourceTimestamp, before ServerTimestamp (Part 6, 5.2.2.17)."""
    dv = ua.DataValue(
        ua.Variant(12.5, ua.VariantType.Double),
        SourceTimestamp=datetime(1970, 1, 1, 0, 0, 1, 250000, tzinfo=UTC),
        ServerTimestamp=datetime(1970, 1, 1, 0, 0, 2, 750000, tzinfo=UTC),
        SourcePicoseconds=100,
        ServerPicoseconds=200,
    )
    data = bytes.fromhex("3f 0b 0000000000002940 00000000 203cfdd5deb19d01 6400 e01de2d6deb19d01 c800")
    assert struct_to_binary(dv) == data
    assert struct_from_binary(ua.DataValue, ua.utils.Buffer(data)) == dv


def test_datetime():
    now = datetime.now(UTC)
    epch = ua.datetime_to_win_epoch(now)
    dt = ua.win_epoch_to_datetime(epch)
    assert now == dt
    # python's datetime has a range from Jan 1, 0001 to the end of year 9999
    # windows' filetime has a range from Jan 1, 1601 to approx. year 30828
    # let's test an overlapping range [Jan 1, 1601 - Dec 31, 9999]
    dt = datetime(1601, 1, 1, tzinfo=UTC)
    assert ua.win_epoch_to_datetime(ua.datetime_to_win_epoch(dt)) == dt
    dt = datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)
    assert ua.win_epoch_to_datetime(ua.datetime_to_win_epoch(dt)) == dt
    epch = 128930364000001000
    dt = ua.win_epoch_to_datetime(epch)
    epch2 = ua.datetime_to_win_epoch(dt)
    assert epch == epch2
    epch = 0
    assert ua.datetime_to_win_epoch(ua.win_epoch_to_datetime(epch)) == epch
    # Test if values that are out of range are either min or max
    assert ua.datetime_to_win_epoch(datetime.min) == 0
    assert ua.datetime_to_win_epoch(datetime.max) == ua.MAX_INT64


def test_equal_nodeid():
    nid1 = ua.NodeId(999, 2)
    nid2 = ua.NodeId(999, 2)
    assert nid1 == nid2
    assert id(nid1) != id(nid2)


def test_nodeid_int_ranges():
    """NodeId must encode large integer identifiers (GH-1831).

    Standard reference types such as HasDictionaryEntry (17597) exceed the
    TwoByteNodeId range and previously raised ValueError.
    """
    # Inclusive TwoByte upper bound (0..255)
    for value in (0, 53, 255):
        n = ua.NodeId(value)
        assert n.NodeIdType == ua.NodeIdType.TwoByte
        assert n.Identifier == value
        assert n.NamespaceIndex == 0

    # FourByte for mid-range identifiers (256..65535), ns=0
    for value in (256, ua.ObjectIds.HasDictionaryEntry, 65535):
        n = ua.NodeId(value)
        assert n.NodeIdType == ua.NodeIdType.FourByte
        assert n.Identifier == value

    # Numeric for identifiers beyond uint16
    n = ua.NodeId(65536)
    assert n.NodeIdType == ua.NodeIdType.Numeric
    assert n.Identifier == 65536

    n = ua.NodeId(70000)
    assert n.NodeIdType == ua.NodeIdType.Numeric
    assert n.Identifier == 70000


def test_nodeid_encoding_range_bounds():
    """NodeId auto-encoding must use inclusive TwoByte/FourByte bounds.

    TwoByteNodeId allows Identifier 0..255; FourByteNodeId allows
    Identifier 0..65535 and NamespaceIndex 0..255.  The previous
    NodeId.__post_init__ used strict < checks, so Identifier 255 and
    NamespaceIndex 255 were classified one encoding wider than needed.
    """
    assert ua.NodeId(255).NodeIdType == ua.NodeIdType.TwoByte
    assert ua.NodeId(256).NodeIdType == ua.NodeIdType.FourByte
    assert ua.NodeId(65535).NodeIdType == ua.NodeIdType.FourByte
    assert ua.NodeId(65536).NodeIdType == ua.NodeIdType.Numeric

    # NamespaceIndex 255 still fits in the FourByte namespace byte
    assert ua.NodeId(1, 255).NodeIdType == ua.NodeIdType.FourByte
    assert ua.NodeId(1, 256).NodeIdType == ua.NodeIdType.Numeric

    # Subclass constructors stay consistent with auto-guess
    assert ua.TwoByteNodeId(255).NodeIdType == ua.NodeIdType.TwoByte
    assert ua.FourByteNodeId(65535, 255).NodeIdType == ua.NodeIdType.FourByte


def test_zero_nodeid():
    assert ua.NodeId() == ua.NodeId(0, 0)
    assert ua.NodeId() == ua.NodeId.from_string("ns=0;i=0;")


def test_string_nodeid():
    nid = ua.NodeId("titi", 1)
    assert nid.NamespaceIndex == 1
    assert nid.Identifier == "titi"
    assert nid.NodeIdType == ua.NodeIdType.String


def test_unicode_string_nodeid():
    nid = ua.NodeId("hëllò", 1)
    assert nid.NamespaceIndex == 1
    assert nid.Identifier == "hëllò"
    assert nid.NodeIdType == ua.NodeIdType.String
    d = nodeid_to_binary(nid)
    new_nid = nodeid_from_binary(io.BytesIO(d))
    assert new_nid == nid
    assert new_nid.Identifier == "hëllò"
    assert new_nid.NodeIdType == ua.NodeIdType.String


def test_numeric_nodeid():
    nid = ua.NumericNodeId(999, 2)
    assert nid.NamespaceIndex == 2
    assert nid.Identifier == 999
    assert nid.NodeIdType == ua.NodeIdType.Numeric


def test_qualifiedstring_nodeid():
    nid = ua.NodeId.from_string("ns=2;s=PLC1.Manufacturer")
    assert nid.NamespaceIndex == 2
    assert nid.Identifier == "PLC1.Manufacturer"


def test_strrepr_nodeid():
    nid = ua.NodeId.from_string("ns=2;s=PLC1.Manufacturer")
    assert nid.to_string() == "ns=2;s=PLC1.Manufacturer"
    # assert repr(nid) == 'ns=2;s=PLC1.Manufacturer;'


def test_qualified_name():
    qn = ua.QualifiedName("qname", 2)
    assert qn.NamespaceIndex == 2
    assert qn.Name == "qname"
    assert qn.to_string() == "2:qname"


def test_datavalue():
    dv = ua.DataValue.from_python(123, source_timestamp=datetime.now(UTC))
    assert dv.Value == ua.Variant.from_python(123)
    assert type(dv.Value) is ua.Variant
    dv = ua.DataValue.from_python("abc", source_timestamp=datetime.now(UTC))
    assert dv.Value == ua.Variant.from_python("abc")
    assert isinstance(dv.SourceTimestamp, datetime)


def test_variant():
    dv = ua.Variant.boolean(True)
    assert dv.Value is True
    assert isinstance(dv.Value, bool)
    now = datetime.now(UTC)
    v = ua.Variant.from_python(now)
    assert v.Value == now
    assert v.VariantType == ua.VariantType.DateTime
    v2 = variant_from_binary(ua.utils.Buffer(variant_to_binary(v)))
    assert v.Value == v2.Value
    assert v.VariantType == v2.VariantType


def test_variant_array():
    v = ua.Variant.from_python([1, 2, 3, 4, 5])
    assert v.Value[1] == 2
    # assert v.VarianType, ua.VariantType.Int64) # we do not care, we should aonly test for sutff that matter
    v2 = variant_from_binary(ua.utils.Buffer(variant_to_binary(v)))
    assert v.Value == v2.Value
    assert v.VariantType == v2.VariantType
    assert v2.Dimensions is None

    now = datetime.now(UTC)
    v = ua.Variant.from_python([now])
    assert v.Value[0] == now
    assert v.VariantType == ua.VariantType.DateTime
    v2 = variant_from_binary(ua.utils.Buffer(variant_to_binary(v)))
    assert v.Value == v2.Value
    assert v.VariantType == v2.VariantType
    assert v2.Dimensions is None


def test_variant_array_dim():
    v = ua.Variant.array(ua.VariantType.Int64, [1, 2, 3, 4, 5, 6], [2, 3])
    assert v.Value[1] == 2
    assert v.Dimensions == [2, 3]

    v2 = variant_from_binary(ua.utils.Buffer(variant_to_binary(v)))

    assert _reshape(v.Value, (2, 3)) == v2.Value
    assert v.VariantType == v2.VariantType
    assert v.Dimensions == v2.Dimensions
    assert v2.Dimensions == [2, 3]


def test_text():
    t1 = ua.LocalizedText("Root")
    t2 = ua.LocalizedText("Root")
    t3 = ua.LocalizedText("root")
    assert t1 == t2
    assert t1 != t3
    t4 = struct_from_binary(ua.LocalizedText, ua.utils.Buffer(struct_to_binary(t1)))
    assert t1 == t4


def test_text_simple():
    t = ua.LocalizedText("Root")
    b = struct_to_binary(t)
    buf = ua.utils.Buffer(b)
    print("BUFFER", buf)
    t2 = struct_from_binary(ua.LocalizedText, buf)
    assert t == t2


def test_text_with_locale():
    t0 = ua.LocalizedText("Root")
    t1 = ua.LocalizedText("Root", "de-AT")
    t2 = ua.LocalizedText("Root", "de-AT")
    t3 = ua.LocalizedText("Root", "de-DE")
    t4 = ua.LocalizedText(Locale="de-DE")
    t5 = ua.LocalizedText(Locale="de-DE")
    assert t0 != t1
    assert t1 == t2
    assert t1 != t3
    assert t3 != t4
    assert t4 == t5
    t6 = struct_from_binary(ua.LocalizedText, ua.utils.Buffer(struct_to_binary(t1)))
    assert t1 == t6


def test_message_chunk():
    pol = SecurityPolicyNone()
    chunks = MessageChunk.message_to_chunks(pol, b"123", 65536)
    assert len(chunks) == 1
    seq = 0
    for chunk in chunks:
        seq += 1
        chunk.SequenceHeader.SequenceNumber = seq
    chunk2 = MessageChunk.from_binary(pol, ua.utils.Buffer(chunks[0].to_binary()))
    assert chunks[0].to_binary() == chunk2.to_binary()

    # for policy None, MessageChunk overhead is 12+4+8 = 24 bytes
    # Let's pack 11 bytes into 28-byte chunks. The message must be split as 4+4+3
    chunks = MessageChunk.message_to_chunks(pol, b"12345678901", 28)
    assert len(chunks) == 3
    assert chunks[0].Body == b"1234"
    assert chunks[1].Body == b"5678"
    assert chunks[2].Body == b"901"
    for chunk in chunks:
        seq += 1
        chunk.SequenceHeader.SequenceNumber = seq
        assert len(chunk.to_binary()) <= 28


def test_null():
    n = ua.NodeId()
    assert n.is_null()
    assert n.has_null_identifier()

    n = ua.NodeId(0, 0)
    assert n.is_null()
    assert n.has_null_identifier()

    n = ua.NodeId("", 0)
    assert n.is_null()
    assert n.has_null_identifier()

    n = ua.TwoByteNodeId(0)
    assert n.is_null()
    assert n.has_null_identifier()

    n = ua.NodeId(0, 3)
    assert n.is_null() is False
    assert n.has_null_identifier()


def test_where_clause():
    cf = ua.ContentFilter()
    el = ua.ContentFilterElement()
    op = ua.SimpleAttributeOperand()
    op.BrowsePath.append(ua.QualifiedName("property", 2))
    el.FilterOperands.append(op)
    for i in range(10):
        op = ua.LiteralOperand(Value=ua.Variant.from_python(i))
        el.FilterOperands.append(op)
    el.FilterOperator = ua.FilterOperator.InList
    cf.Elements.append(el)
    wce = WhereClauseEvaluator(logging.getLogger(__name__), None, cf)
    ev = BaseEvent()
    ev._freeze = False
    ev.property = 3
    assert wce.eval(ev)


@pytest.mark.parametrize(
    "operand",
    [
        ua.SimpleAttributeOperand(
            BrowsePath=[ua.QualifiedName("LimitState"), ua.QualifiedName("CurrentState"), ua.QualifiedName("Id")]
        ),
        ua.AttributeOperand(
            BrowsePath=ua.RelativePath(
                [
                    ua.RelativePathElement(TargetName=ua.QualifiedName("LimitState")),
                    ua.RelativePathElement(TargetName=ua.QualifiedName("CurrentState")),
                    ua.RelativePathElement(TargetName=ua.QualifiedName("Id")),
                ]
            )
        ),
    ],
    ids=["SimpleAttributeOperand", "AttributeOperand"],
)
def test_where_clause_follows_the_whole_browse_path(operand):
    high = ua.NodeIds.ExclusiveLimitStateMachineType_High
    literal = ua.LiteralOperand(Value=ua.Variant(high, ua.VariantType.NodeId))
    element = ua.ContentFilterElement(ua.FilterOperator.Equals, [operand, literal])
    wce = WhereClauseEvaluator(logging.getLogger(__name__), None, ua.ContentFilter([element]))
    ev = BaseEvent()
    ev.add_property("LimitState/CurrentState/Id", high, ua.VariantType.NodeId)
    assert wce.eval(ev)


def test_event_fields_of_invalid_select_clauses_are_null():
    ev = BaseEvent()
    ev.Severity = 500
    select_clauses = [
        ua.SimpleAttributeOperand(AttributeId=9999),
        ua.SimpleAttributeOperand(BrowsePath=[ua.QualifiedName("add_property")], AttributeId=ua.AttributeIds.Value),
        ua.SimpleAttributeOperand(BrowsePath=[ua.QualifiedName("Severity")], AttributeId=ua.AttributeIds.Value),
    ]
    assert ev.to_event_fields(select_clauses) == [
        ua.Variant(None),
        ua.Variant(None),
        ua.Variant(500, ua.VariantType.UInt16),
    ]


def test_where_clause_evaluates_each_element_once():
    reads = []

    class CountingEvent(BaseEvent):
        @property
        def Counted(self) -> int:
            reads.append(1)
            return 1

    depth = 16
    elements = [
        ua.ContentFilterElement(ua.FilterOperator.And, [ua.ElementOperand(i + 1), ua.ElementOperand(i + 1)])
        for i in range(depth)
    ]
    counted = ua.SimpleAttributeOperand(BrowsePath=[ua.QualifiedName("Counted")])
    literal = ua.LiteralOperand(Value=ua.Variant(1, ua.VariantType.Int32))
    elements.append(ua.ContentFilterElement(ua.FilterOperator.Equals, [counted, literal]))
    wce = WhereClauseEvaluator(logging.getLogger(__name__), None, ua.ContentFilter(elements))
    assert wce.eval(CountingEvent())
    assert len(reads) == 1


class MyEnum(_MaskEnum):
    member1 = 0
    member2 = 1


def test_invalid_input():
    with pytest.raises(ValueError):
        MyEnum(12345)


def test_parsing():
    assert MyEnum.parse_bitfield(0b0) == set()
    assert MyEnum.parse_bitfield(0b1) == {MyEnum.member1}
    assert MyEnum.parse_bitfield(0b10) == {MyEnum.member2}
    assert MyEnum.parse_bitfield(0b11) == {MyEnum.member1, MyEnum.member2}


def test_identity():
    bitfields = [0b00, 0b01, 0b10, 0b11]

    for bitfield in bitfields:
        as_set = MyEnum.parse_bitfield(bitfield)
        back_to_bitfield = MyEnum.to_bitfield(as_set)
        assert back_to_bitfield == bitfield


def test_to_bitfield_ignores_duplicate_members():
    assert MyEnum.to_bitfield([MyEnum.member1, MyEnum.member1]) == 0b01
    assert MyEnum.to_bitfield(iter([MyEnum.member2, MyEnum.member2, MyEnum.member1])) == 0b11
    access = ua.AccessLevel.to_bitfield([ua.AccessLevel.CurrentRead, ua.AccessLevel.CurrentRead])
    assert ua.AccessLevel.parse_bitfield(access) == {ua.AccessLevel.CurrentRead}


def test_variant_intenum():
    ase = ua.AxisScaleEnumeration(ua.AxisScaleEnumeration.Linear)  # Just pick an existing IntEnum class
    vAse = ua.Variant.from_python(ase)
    assert vAse.VariantType == ua.VariantType.Int32


def test_bin_data_type_def():
    ad = ua.AddNodesItem()
    ad.ParentNodeId = ua.NodeId(22)
    dta = ua.DataTypeAttributes()
    dta.DisplayName = ua.LocalizedText("titi")
    ad.NodeAttributes = dta

    data = struct_to_binary(ad)
    ad2 = struct_from_binary(ua.AddNodesItem, ua.utils.Buffer(data))
    assert ad.ParentNodeId == ad2.ParentNodeId
    assert ad.NodeAttributes.DisplayName == ad2.NodeAttributes.DisplayName


def test_bin_datattributes():
    dta = ua.DataTypeAttributes()
    dta.DisplayName = ua.LocalizedText("titi")

    data = struct_to_binary(dta)
    dta2 = struct_from_binary(ua.DataTypeAttributes, ua.utils.Buffer(data))
    assert dta.DisplayName == dta2.DisplayName


@pytest.mark.parametrize(
    "attributes_class",
    [
        ua.ObjectAttributes,
        ua.ObjectTypeAttributes,
        ua.VariableAttributes,
        ua.VariableTypeAttributes,
        ua.MethodAttributes,
        ua.ReferenceTypeAttributes,
        ua.DataTypeAttributes,
        ua.ViewAttributes,
    ],
)
def test_node_attributes_keep_given_specified_attributes(attributes_class: type[ua.NodeAttributes]) -> None:
    mask = ua.NodeAttributesMask.DisplayName
    default_mask = attributes_class().SpecifiedAttributes
    assert default_mask & mask and default_mask != mask
    attributes = attributes_class(SpecifiedAttributes=mask, DisplayName=ua.LocalizedText("name"))
    assert attributes.SpecifiedAttributes == mask
    decoded = struct_from_binary(attributes_class, ua.utils.Buffer(struct_to_binary(attributes)))
    assert decoded.SpecifiedAttributes == mask


def test_browse():
    data = b"\x01\x00\x12\x02\xe0S2\xb3\x8f\n\xd7\x01\x04\x00\x00\x00\x00\x00\x00\x00\x00\xff\xff\xff\xff\x00\x00\x00\x01\x00\x00\x00\x00\x00\x00\x00\xff\xff\xff\xff\x03\x00\x00\x00\x00#\x01@U\x00\x00\x00\x00\x00\x00\x07\x00\x00\x00Objects\x02\x07\x00\x00\x00Objects\x01\x00\x00\x00@=\x00\x00\x00\x00\x00#\x01@V\x00\x00\x00\x00\x00\x00\x05\x00\x00\x00Types\x02\x05\x00\x00\x00Types\x01\x00\x00\x00@=\x00\x00\x00\x00\x00#\x01@W\x00\x00\x00\x00\x00\x00\x05\x00\x00\x00Views\x02\x05\x00\x00\x00Views\x01\x00\x00\x00@=\x00\x00\x00\x00\xff\xff\xff\xff"
    _ = struct_from_binary(ua.BrowseResponse, ua.utils.Buffer(data))


def test_bname():
    qn = ua.QualifiedName("TOTO", 2)
    d = struct_to_binary(qn)
    qn2 = struct_from_binary(ua.QualifiedName, ua.utils.Buffer(d))
    assert qn == qn2


def test_expandedNodeId():
    d = b"\x40\x55\x00\x00\x00\x00"
    nid = nodeid_from_binary(ua.utils.Buffer(d))
    assert isinstance(nid, ua.ExpandedNodeId)
    assert nid.ServerIndex == 0
    assert nid.Identifier == 85


def test_struct_104() -> None:
    @dataclass
    class MyStruct:
        Encoding: ua.Byte = field(default=0, repr=False, init=False)
        a: ua.Int32 = 1
        b: ua.Int32 | None = None
        c: ua.String | None = None
        l: list[ua.String] = None  # noqa: E741

    m = MyStruct()
    data = struct_to_binary(m)
    m2 = struct_from_binary(MyStruct, ua.utils.Buffer(data))
    assert m == m2

    m = MyStruct(a=4, b=5, c="lkjkæl", l=["a", "b", "c"])
    data = struct_to_binary(m)
    m2 = struct_from_binary(MyStruct, ua.utils.Buffer(data))
    assert m == m2


def test_struct104_optional_field_respects_encoding_mask() -> None:
    sdef = ua.StructureDefinition()
    sdef.StructureType = ua.StructureType.StructureWithOptionalFields

    desc = ua.StructureField()
    desc.Name = "Description"
    desc.DataType = ua.NodeIds.LocalizedText
    desc.IsOptional = True
    desc.ValueRank = ua.ValueRank.OneDimension
    desc.ArrayDimensions = [0]
    sdef.Fields = [desc]

    cls = make_structure(ua.NodeId(65001, 2), "_OptionalFieldMaskStruct", sdef)["_OptionalFieldMaskStruct"]

    # Encoding mask 0: no optional bits set, so the field payload must be absent.
    data = ua_binary.Primitives.UInt32.pack(0)
    decoded: Any = struct_from_binary(cls, ua.utils.Buffer(data))

    assert decoded.Description is None


def test_struct104_mask_bytes_without_optional_fields() -> None:
    sdef = ua.StructureDefinition()
    sdef.StructureType = ua.StructureType.StructureWithOptionalFields
    sdef.Fields = [_make_struct_field("Count", ua.NodeIds.Int32)]

    cls = make_structure(ua.NodeId(65002, 2), "_MandatoryFieldMaskStruct", sdef)["_MandatoryFieldMaskStruct"]
    data = ua_binary.Primitives.UInt32.pack(0) + ua_binary.Primitives.Int32.pack(7)

    assert struct_to_binary(cls(Count=7)) == data
    assert struct_from_binary(cls, ua.utils.Buffer(data)).Count == 7


def test_struct_with_number_field_roundtrip(restore_ua_registry) -> None:
    """Fields of the abstract Number DataType are encoded as Variant, like Integer and UInteger."""
    sdef = ua.StructureDefinition()
    sdef.StructureType = ua.StructureType.Structure
    value = _make_struct_field("Value", ua.NodeId(ua.ObjectIds.Number))
    value.ValueRank = ua.ValueRank.Scalar
    sdef.Fields = [value]

    cls = make_structure(ua.NodeId(70321, 6), "WithNumber", sdef)["WithNumber"]

    obj = cls(Value=ua.Variant(2.5, ua.VariantType.Double))
    data = struct_to_binary(obj)
    assert data == bytes.fromhex("0b 0000000000000440")
    assert struct_from_binary(cls, ua.utils.Buffer(data)) == obj
    assert struct_from_binary(cls, ua.utils.Buffer(struct_to_binary(cls()))) == cls()


def test_enum_field_name_with_surrounding_whitespace() -> None:
    edef = ua.EnumDefinition()
    edef.Fields = [ua.EnumField(Name=" LessEqual ", Value=1), ua.EnumField(Name="Greater", Value=2)]

    cls: Any = make_enum("CompareOp", edef, False)["CompareOp"]

    assert cls.LessEqual == 1
    assert cls.Greater == 2
    assert clean_name(" Less Equal ") == "Less_Equal"


@pytest.mark.parametrize(
    ("uatype", "data"),
    [(ua.Int32, b"\x07\x00\x00\x00"), (ua.UInt32, b"\x07\x00\x00\x00"), (ua.Byte, b"\x07")],
)
def test_struct_ordinary_field_named_encoding(uatype: type, data: bytes) -> None:
    cls = make_dataclass("_OrdinaryEncodingField", [("Encoding", uatype, 0)])

    assert struct_to_binary(cls(Encoding=7)) == data
    assert struct_from_binary(cls, ua.utils.Buffer(data)).Encoding == 7


def test_struct_encoding_mask_without_optional_fields() -> None:
    @dataclass
    class MaskOnly:
        Encoding: ua.UInt32 = field(default=0, repr=False, init=False)
        a: ua.Int32 = 1

    data = ua_binary.Primitives.UInt32.pack(0) + ua_binary.Primitives.Int32.pack(5)

    assert struct_to_binary(MaskOnly(a=5)) == data
    assert struct_from_binary(MaskOnly, ua.utils.Buffer(data)) == MaskOnly(a=5)


def test_struct104_ordinary_field_named_encoding_roundtrip() -> None:
    sdef = ua.StructureDefinition()
    sdef.StructureType = ua.StructureType.Structure
    sdef.Fields = [_make_struct_field("Encoding", ua.NodeIds.Int32)]

    cls = make_structure(ua.NodeId(65003, 2), "_OrdinaryEncodingStruct104", sdef)["_OrdinaryEncodingStruct104"]
    data = ua_binary.Primitives.Int32.pack(7)

    assert struct_to_binary(cls(Encoding=7)) == data
    assert struct_from_binary(cls, ua.utils.Buffer(data)).Encoding == 7


_LOG_TIME = datetime(2026, 11, 6, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("record", "data"),
    [
        (
            ua.LogRecord(Time=_LOG_TIME, Severity=300, SourceName="pump", Message=ua.LocalizedText("started")),
            b"".join(
                [
                    ua_binary.Primitives.UInt32.pack(0b10100),
                    ua_binary.Primitives.DateTime.pack(_LOG_TIME),
                    ua_binary.Primitives.UInt16.pack(300),
                    ua_binary.Primitives.String.pack("pump"),
                    b"\x02" + ua_binary.Primitives.String.pack("started"),
                    ua_binary.Primitives.Int32.pack(0),
                ]
            ),
        ),
        (
            ua.LogRecord(
                Time=_LOG_TIME,
                Severity=100,
                EventType=ua.NodeId(2041),
                Message=ua.LocalizedText("tick"),
                AdditionalData=[ua.NameValuePair(Name="unit", Value=ua.Variant.int32(7))],
            ),
            b"".join(
                [
                    ua_binary.Primitives.UInt32.pack(0b10001),
                    ua_binary.Primitives.DateTime.pack(_LOG_TIME),
                    ua_binary.Primitives.UInt16.pack(100),
                    b"\x01\x00\xf9\x07",
                    b"\x02" + ua_binary.Primitives.String.pack("tick"),
                    ua_binary.Primitives.Int32.pack(1),
                    ua_binary.Primitives.String.pack("unit"),
                    b"\x06" + ua_binary.Primitives.Int32.pack(7),
                ]
            ),
        ),
    ],
)
def test_log_record_has_the_optional_field_mask(record: ua.LogRecord, data: bytes) -> None:
    assert struct_to_binary(record) == data
    assert struct_from_binary(ua.LogRecord, ua.utils.Buffer(data)) == record


def test_log_record_positional_arguments_skip_the_mask() -> None:
    assert ua.LogRecord(_LOG_TIME, 300) == ua.LogRecord(Time=_LOG_TIME, Severity=300)


def test_session_security_diagnostics_encoding_is_a_string() -> None:
    policy = "http://opcfoundation.org/UA/SecurityPolicy#Basic256Sha256"
    data = b"".join(
        [
            nodeid_to_binary(ua.NodeId(42, 1)),
            ua_binary.Primitives.String.pack("alice"),
            ua_binary.Primitives.Int32.pack(1),
            ua_binary.Primitives.String.pack("alice"),
            ua_binary.Primitives.String.pack("UserName"),
            ua_binary.Primitives.String.pack("UA Binary"),
            ua_binary.Primitives.String.pack("opc.tcp"),
            ua_binary.Primitives.Int32.pack(ua.MessageSecurityMode.SignAndEncrypt.value),
            ua_binary.Primitives.String.pack(policy),
            ua_binary.Primitives.ByteString.pack(b"\x30\x82"),
        ]
    )

    decoded = struct_from_binary(ua.SessionSecurityDiagnosticsDataType, ua.utils.Buffer(data))

    assert decoded.Encoding == "UA Binary"
    assert decoded.TransportProtocol == "opc.tcp"
    assert decoded.SecurityMode == ua.MessageSecurityMode.SignAndEncrypt
    assert decoded.SecurityPolicyUri == policy
    assert decoded.ClientCertificate == b"\x30\x82"
    assert struct_to_binary(decoded) == data


def test_typeid_by_extension_objects_distinguishes_same_named_classes(restore_ua_registry) -> None:
    @dataclass
    class CollideA:
        pass

    @dataclass
    class CollideB:
        pass

    CollideA.__name__ = CollideB.__name__ = "Collide"

    enc_a = ua.NodeId(70001, 5)
    enc_b = ua.NodeId(70002, 5)
    dt_a = ua.NodeId(70011, 5)
    dt_b = ua.NodeId(70012, 5)

    ua.register_extension_object("Collide", enc_a, CollideA, dt_a)
    ua.register_extension_object("Collide", enc_b, CollideB, dt_b)

    assert ua.typeid_by_extension_objects[CollideA] == enc_a
    assert ua.typeid_by_extension_objects[CollideB] == enc_b
    assert ua.extension_objects_by_datatype[dt_a] is CollideA
    assert ua.extension_objects_by_datatype[dt_b] is CollideB


def test_extension_object_encodes_with_its_latest_encoding_id(restore_ua_registry) -> None:
    @dataclass
    class Moved:
        pass

    first = ua.NodeId(70021, 5)
    second = ua.NodeId(70022, 5)

    ua.register_extension_object("Moved", first, Moved)
    assert extensionobject_to_binary(Moved()).startswith(nodeid_to_binary(first))
    ua.register_extension_object("Moved", second, Moved)
    assert extensionobject_to_binary(Moved()).startswith(nodeid_to_binary(second))


def test_get_type_resolves_by_nodeid(restore_ua_registry) -> None:
    @dataclass
    class MyStruct:
        pass

    enc = ua.NodeId(70021, 5)
    dt = ua.NodeId(70022, 5)
    ua.register_extension_object("MyStruct", enc, MyStruct, dt)
    assert ua.get_type(dt) is MyStruct

    with pytest.raises(KeyError):
        ua.get_type(ua.NodeId(99999, 99))


def _make_struct_field(name: str, dt: ua.NodeId, *, optional: bool = False) -> ua.StructureField:
    f = ua.StructureField()
    f.Name = name
    f.DataType = dt
    f.IsOptional = optional
    return f


def test_browsename_collision_both_registered_in_dicts(restore_ua_registry) -> None:
    sdef_a = ua.StructureDefinition()
    sdef_a.StructureType = ua.StructureType.Structure
    sdef_a.Fields = [_make_struct_field("Value", ua.NodeIds.Int32)]
    sdef_a.DefaultEncodingId = ua.NodeId(70101, 6)

    sdef_b = ua.StructureDefinition()
    sdef_b.StructureType = ua.StructureType.Structure
    sdef_b.Fields = [_make_struct_field("Label", ua.NodeIds.String)]
    sdef_b.DefaultEncodingId = ua.NodeId(70102, 6)

    dt_a = ua.NodeId(70111, 6)
    dt_b = ua.NodeId(70112, 6)

    cls_a = make_structure(dt_a, "Collide", sdef_a)["Collide"]
    ua.register_extension_object("Collide", sdef_a.DefaultEncodingId, cls_a, dt_a)
    cls_b = make_structure(dt_b, "Collide", sdef_b)["Collide"]
    ua.register_extension_object("Collide", sdef_b.DefaultEncodingId, cls_b, dt_b)

    assert getattr(ua, "Collide") is cls_a
    assert ua.extension_objects_by_datatype[dt_a] is cls_a
    assert ua.extension_objects_by_datatype[dt_b] is cls_b
    assert ua.typeid_by_extension_objects[cls_a] == sdef_a.DefaultEncodingId
    assert ua.typeid_by_extension_objects[cls_b] == sdef_b.DefaultEncodingId
    assert ua.get_type(dt_a) is cls_a
    assert ua.get_type(dt_b) is cls_b


def test_struct_field_resolves_to_correct_collision_variant(restore_ua_registry) -> None:
    dt_inner_a = ua.NodeId(70201, 6)
    dt_inner_b = ua.NodeId(70202, 6)
    dt_outer = ua.NodeId(70203, 6)

    inner_sdef_a = ua.StructureDefinition()
    inner_sdef_a.StructureType = ua.StructureType.Structure
    inner_sdef_a.Fields = [_make_struct_field("LabelA", ua.NodeIds.String, optional=False)]
    inner_sdef_a.DefaultEncodingId = ua.NodeId(70211, 6)
    cls_inner_a = make_structure(dt_inner_a, "Inner", inner_sdef_a)["Inner"]
    ua.register_extension_object("Inner", inner_sdef_a.DefaultEncodingId, cls_inner_a, dt_inner_a)

    inner_sdef_b = ua.StructureDefinition()
    inner_sdef_b.StructureType = ua.StructureType.Structure
    inner_sdef_b.Fields = [_make_struct_field("LabelB", ua.NodeIds.String, optional=False)]
    inner_sdef_b.DefaultEncodingId = ua.NodeId(70212, 6)
    cls_inner_b = make_structure(dt_inner_b, "Inner", inner_sdef_b)["Inner"]
    ua.register_extension_object("Inner", inner_sdef_b.DefaultEncodingId, cls_inner_b, dt_inner_b)

    assert getattr(ua, "Inner") is cls_inner_a

    outer_sdef = ua.StructureDefinition()
    outer_sdef.StructureType = ua.StructureType.Structure
    outer_sdef.Fields = [_make_struct_field("Child", dt_inner_b, optional=False)]
    outer_sdef.DefaultEncodingId = ua.NodeId(70213, 6)
    cls_outer = make_structure(dt_outer, "Outer", outer_sdef)["Outer"]
    ua.register_extension_object("Outer", outer_sdef.DefaultEncodingId, cls_outer, dt_outer)

    outer = cls_outer(Child=cls_inner_b(LabelB="hello"))
    data = struct_to_binary(outer)
    decoded = cast(Any, struct_from_binary(cls_outer, ua.utils.Buffer(data)))

    assert type(decoded.Child) is cls_inner_b
    assert decoded.Child.LabelB == "hello"


def test_self_recursive_struct_resolves_via_self_sentinel(restore_ua_registry) -> None:
    dt = ua.NodeId(70301, 6)
    sdef = ua.StructureDefinition()
    sdef.StructureType = ua.StructureType.StructureWithOptionalFields
    label = _make_struct_field("Label", ua.NodeIds.String)
    child = _make_struct_field("Child", dt)
    child.IsOptional = True
    sdef.Fields = [label, child]
    sdef.DefaultEncodingId = ua.NodeId(70302, 6)

    cls = make_structure(dt, "SelfRef", sdef)["SelfRef"]
    ua.register_extension_object("SelfRef", sdef.DefaultEncodingId, cls, dt)

    root = cast(Any, cls(Label="root", Child=cls(Label="leaf")))
    root.Encoding = 0x02
    root.Child.Encoding = 0x00
    data = struct_to_binary(root)
    decoded = cast(Any, struct_from_binary(cls, ua.utils.Buffer(data)))

    assert type(decoded) is cls
    assert decoded.Label == "root"
    assert type(decoded.Child) is cls
    assert decoded.Child.Label == "leaf"
    assert decoded.Child.Child is None


def test_union_with_array_members_roundtrip(restore_ua_registry) -> None:
    dt = ua.NodeId(70311, 6)
    sdef = ua.StructureDefinition()
    sdef.StructureType = ua.StructureType.Union
    numbers = _make_struct_field("Numbers", ua.NodeId(ua.ObjectIds.Int32))
    children = _make_struct_field("Children", dt)
    for f in (numbers, children):
        f.ValueRank = ua.ValueRank.OneDimension
        f.ArrayDimensions = [0]
    sdef.Fields = [_make_struct_field("Name", ua.NodeId(ua.ObjectIds.String)), numbers, children]

    cls = make_structure(dt, "UnionWithArrays", sdef)["UnionWithArrays"]

    union = cast(Any, cls())
    union.Numbers = [1, 2]
    data = struct_to_binary(union)
    assert data == bytes.fromhex("02000000 02000000 01000000 02000000")
    assert struct_from_binary(cls, ua.utils.Buffer(data)) == union
    nested = cast(Any, cls())
    nested.Children = [union]
    assert struct_from_binary(cls, ua.utils.Buffer(struct_to_binary(nested))) == nested


def test_struct_mutual_recursive_lists_roundtrip() -> None:
    root = _MutualRecursiveParent(Name="root")
    child = _MutualRecursiveChild(Name="leaf")
    branch = _MutualRecursiveParent(Name="branch")
    root.Children.append(child)
    child.Parents.append(branch)

    data = struct_to_binary(root)
    decoded = struct_from_binary(_MutualRecursiveParent, ua.utils.Buffer(data))

    assert decoded.Name == "root"
    assert len(decoded.Children) == 1
    assert decoded.Children[0].Name == "leaf"
    assert len(decoded.Children[0].Parents) == 1
    assert decoded.Children[0].Parents[0].Name == "branch"


@dataclass
class _ScalarSelfRefNode:
    Encoding: ua.Byte = field(default=0, repr=False, init=False)
    Label: ua.String = ""
    Child: "_ScalarSelfRefNode | None" = None


def test_self_recursive_scalar_dataclass_deserializer_builds(restore_ua_registry) -> None:
    enc = ua.NodeId(70401, 6)
    dt = ua.NodeId(70402, 6)
    ua.register_extension_object("_ScalarSelfRefNode", enc, _ScalarSelfRefNode, dt)

    root = _ScalarSelfRefNode(Label="root", Child=_ScalarSelfRefNode(Label="leaf"))
    root.Encoding = 0x01
    assert root.Child is not None
    root.Child.Encoding = 0x00
    data = struct_to_binary(root)
    decoded: Any = struct_from_binary(_ScalarSelfRefNode, ua.utils.Buffer(data))

    assert type(decoded) is _ScalarSelfRefNode
    assert decoded.Label == "root"
    assert type(decoded.Child) is _ScalarSelfRefNode
    assert decoded.Child.Label == "leaf"
    assert decoded.Child.Child is None


def test_set_ua_attribute_collision_keeps_first_and_warns(restore_ua_registry, caplog) -> None:
    from asyncua.ua.uatypes import _set_ua_attribute

    @dataclass
    class FirstFoo:
        data_type = ua.NodeId(70031, 5)

    @dataclass
    class SecondFoo:
        data_type = ua.NodeId(70032, 5)

    _set_ua_attribute("CollideFoo", FirstFoo, FirstFoo.data_type)
    assert getattr(ua, "CollideFoo") is FirstFoo

    with caplog.at_level("WARNING", logger="asyncua.ua.uatypes"):
        _set_ua_attribute("CollideFoo", SecondFoo, SecondFoo.data_type)
    assert getattr(ua, "CollideFoo") is FirstFoo
    assert any("Browsename collision" in r.message for r in caplog.records)

    caplog.clear()
    with caplog.at_level("WARNING", logger="asyncua.ua.uatypes"):
        _set_ua_attribute("CollideFoo", FirstFoo, FirstFoo.data_type)
    assert getattr(ua, "CollideFoo") is FirstFoo
    assert not any("Browsename collision" in r.message for r in caplog.records)


def test_session_security_diagnostics_roundtrip():
    """Regression test: SessionSecurityDiagnosticsDataType had a bare
    'Encoding: Byte' annotation (not quoted as 'ua.Byte'). With
    from __future__ import annotations in uaprotocol_auto.py, this becomes
    a forward reference that get_type_hints() must resolve using the
    module globals. Previously, passing {"ua": ua} as globalns replaced
    the module globals entirely, causing NameError: name 'Byte' is not defined.
    """
    obj = ua.SessionSecurityDiagnosticsDataType(
        ClientUserIdOfSession="testuser",
        ClientUserIdHistory=["user1", "user2"],
        AuthenticationMechanism="Anonymous",
        Encoding="UA Binary",
        TransportProtocol="opc.tcp",
        SecurityPolicyUri="http://opcfoundation.org/UA/SecurityPolicy#None",
        ClientCertificate=b"\x00\x01\x02",
    )
    data = struct_to_binary(obj)
    obj2 = struct_from_binary(ua.SessionSecurityDiagnosticsDataType, ua.utils.Buffer(data))
    assert obj == obj2


def test_extension_object_with_empty_body_roundtrip():
    """A structure without fields has an empty body, but its length must still be encoded."""
    data = extensionobject_to_binary(ua.HistoryReadDetails())
    assert data.endswith(b"\x01\x00\x00\x00\x00")
    assert extensionobject_from_binary(ua.utils.Buffer(data)) == ua.HistoryReadDetails()
    group = ua.WriterGroupDataType(Name="group")
    assert extensionobject_from_binary(ua.utils.Buffer(extensionobject_to_binary(group))) == group


def test_nested_diagnostic_info_roundtrip():
    """InnerDiagnosticInfo is encoded as a DiagnosticInfo, not as an ExtensionObject (Part 6, 5.2.2.12)."""
    diag = ua.DiagnosticInfo(
        SymbolicId=1,
        InnerStatusCode=ua.StatusCode(ua.StatusCodes.BadInternalError),
        InnerDiagnosticInfo=ua.DiagnosticInfo(AdditionalInfo="x", InnerDiagnosticInfo=ua.DiagnosticInfo(Locale=3)),
    )
    data = bytes.fromhex("61 01000000 00000280 50 0100000078 08 03000000")
    assert ua_binary.to_binary(ua.DiagnosticInfo, diag) == data
    assert ua_binary.from_binary(ua.DiagnosticInfo, ua.utils.Buffer(data)) == diag


def test_diagnostic_info_locale_and_localized_text_mask_bits():
    """LocalizedText is mask bit 0x04 and Locale is 0x08, while Locale comes first in the body (Part 6, 5.2.2.12)."""
    diag = ua.DiagnosticInfo(Locale=1, LocalizedText=2)
    data = bytes.fromhex("0c 01000000 02000000")
    assert ua_binary.to_binary(ua.DiagnosticInfo, diag) == data
    assert ua_binary.from_binary(ua.DiagnosticInfo, ua.utils.Buffer(data)) == diag
    assert ua_binary.to_binary(ua.DiagnosticInfo, ua.DiagnosticInfo(Locale=1)) == bytes.fromhex("08 01000000")
    assert ua_binary.to_binary(ua.DiagnosticInfo, ua.DiagnosticInfo(LocalizedText=2)) == bytes.fromhex("04 02000000")
    decoded = ua_binary.from_binary(ua.DiagnosticInfo, ua.utils.Buffer(bytes.fromhex("04 02000000")))
    assert decoded == ua.DiagnosticInfo(LocalizedText=2)


def test_alias_category_update_with_portable_node_id_roundtrip():
    """AliasCategoryUpdateDataType has a PortableNodeId field, so PortableNodeId must be generated."""
    obj = ua.AliasCategoryUpdateDataType(
        Category=ua.PortableNodeId(NamespaceUri="http://example.org/UA/", Identifier=ua.NodeId(42, 0)),
        LastChange=7,
    )
    data = extensionobject_to_binary(obj)
    assert extensionobject_from_binary(ua.utils.Buffer(data)) == obj
    assert ua.AliasCategoryUpdateDataType().Category == ua.PortableNodeId()


def test_list_of_subtyped_structures_roundtrip():
    """DatagramQos is list[type[ua.QosDataType]]: each element is encoded as an ExtensionObject."""
    obj = ua.DatagramConnectionTransport2DataType(
        DiscoveryAddress=ua.NetworkAddressUrlDataType(NetworkInterface="eth0", Url="opc.udp://239.0.0.1:4840"),
        DatagramQos=[ua.TransmitQosPriorityDataType(PriorityLabel="high")],
    )
    data = struct_to_binary(obj)
    assert struct_from_binary(ua.DatagramConnectionTransport2DataType, ua.utils.Buffer(data)) == obj


def test_builtin_type_variant():
    v = ua.Variant.from_python(ua.Int16(4))
    assert v.VariantType == ua.VariantType.Int16
    v = ua.Variant.from_python(ua.UInt64(4))
    assert v.VariantType == ua.VariantType.UInt64
    b = variant_to_binary(v)
    v2 = variant_from_binary(ua.utils.Buffer(b))
    assert v == v2
    v = ua.Variant.from_python(ua.Byte(4))
    assert v.VariantType == ua.VariantType.Byte
    v = ua.Variant.from_python(ua.ByteString(b"hj"))
    assert v.VariantType == ua.VariantType.ByteString


def test_option_set_size():
    # Test if DataSetFieldFlags is 2 bytes instead of 4 bytes of all other flagfields
    val = ua.DataSetFieldFlags.PromotedField
    binary = ua_binary.to_binary(ua.DataSetFieldFlags, val)
    assert len(binary) == 2
    val_2 = ua_binary.from_binary(ua.DataSetFieldFlags, ua.utils.Buffer(binary))
    assert val == val_2


def test_sort_nodes_progress_check_and_type_class_typedef():
    """XmlImporter._sort_nodes must not hang and must sort Type-class nodes (GH-1996).

    1. Progress detection: last_len must be updated each iteration so an
       unresolvable graph raises instead of spinning forever.
    2. Type-class nodes: a UAObjectType whose typedef points at an instance
       of itself (TwinCAT export pattern) must still sort.
    """
    from asyncua.common.xmlimporter import XmlImporter
    from asyncua.common.xmlparser import NodeData

    importer = XmlImporter.__new__(XmlImporter)

    # --- Type-class + instance cycle that previously hung ---
    type_node = NodeData()
    type_node.nodeid = "ns=1;i=1000"
    type_node.nodetype = "UAObjectType"
    type_node.parent = None
    type_node.typedef = "ns=1;i=1001"  # points at instance (export quirk)
    type_node.datatype = None
    type_node.definitions = []

    instance = NodeData()
    instance.nodeid = "ns=1;i=1001"
    instance.nodetype = "UAObject"
    instance.parent = None
    instance.typedef = "ns=1;i=1000"  # real TypeDefinition of the type
    instance.datatype = None
    instance.definitions = []

    sorted_nodes = importer._sort_nodes([type_node, instance])
    assert {n.nodeid for n in sorted_nodes} == {type_node.nodeid, instance.nodeid}
    # Type must come before instance (instance depends on typedef)
    ids = [n.nodeid for n in sorted_nodes]
    assert ids.index(type_node.nodeid) < ids.index(instance.nodeid)

    # --- Truly unresolvable: mutual parent cycle, no progress ---
    a = NodeData()
    a.nodeid = "ns=1;i=1"
    a.nodetype = "UAObject"
    a.parent = "ns=1;i=2"
    a.typedef = None
    a.datatype = None
    a.definitions = []

    b = NodeData()
    b.nodeid = "ns=1;i=2"
    b.nodetype = "UAObject"
    b.parent = "ns=1;i=1"
    b.typedef = None
    b.datatype = None
    b.definitions = []

    try:
        importer._sort_nodes([a, b])
        raise AssertionError("expected ValueError for unresolvable parent cycle")
    except ValueError as exc:
        assert "Ordering of nodes is not possible" in str(exc)


@pytest.mark.parametrize("max_keep_alive_count", [1, 2, 3])
def test_keep_alive_triggers_at_max_keep_alive_count(max_keep_alive_count):
    """A keep-alive must be sent on the RevisedMaxKeepAliveCount-th idle cycle."""
    from asyncua.server.address_space import AddressSpace
    from asyncua.server.internal_subscription import InternalSubscription

    async def _callback(*args, **kwargs):
        pass

    data = ua.CreateSubscriptionResult()
    data.SubscriptionId = 1
    data.RevisedPublishingInterval = 100.0
    data.RevisedMaxKeepAliveCount = max_keep_alive_count
    data.RevisedLifetimeCount = 10000
    sub = InternalSubscription(data, AddressSpace(), _callback, ua.NodeId(1))
    # skip the initial publish that is always sent on startup
    sub._startup = False

    for cycle in range(1, max_keep_alive_count):
        assert not sub.has_published_results(), f"unexpected keep-alive on cycle {cycle}"
    assert sub.has_published_results()


async def test_expired_subscription_does_not_recurse_on_immediate_publish() -> None:
    """Expiring a subscription with RevisedPublishingInterval <= 0 must not recurse."""
    from asyncua.server.address_space import AddressSpace
    from asyncua.server.internal_subscription import InternalSubscription

    async def _callback(*args, **kwargs) -> None:
        pass

    deleted = 0

    def _on_delete() -> None:
        nonlocal deleted
        deleted += 1

    data = ua.CreateSubscriptionResult()
    data.SubscriptionId = 1
    data.RevisedPublishingInterval = 0.0
    data.RevisedMaxKeepAliveCount = 1
    data.RevisedLifetimeCount = 1
    sub = InternalSubscription(
        data,
        AddressSpace(),
        _callback,
        ua.NodeId(1),
        request_callback=lambda _sid: None,
        delete_callback=_on_delete,
    )
    await sub.start()

    notif = ua.MonitoredItemNotification()
    for mid in (1, 2, 3):
        await sub.enqueue_datachange_event(mid, notif, 0)

    assert deleted == 1
    assert sub._closing is True
    assert sub._triggered_statuschanges == [ua.StatusCode(ua.StatusCodes.BadTimeout)]
    assert not await sub.publish_results()
    await sub.enqueue_datachange_event(4, notif, 0)
    assert deleted == 1
    assert sub._triggered_statuschanges == [ua.StatusCode(ua.StatusCodes.BadTimeout)]


def _incoming_chunk(seq: int, body: bytes, chunk_type=ua.ChunkType.Intermediate) -> MessageChunk:
    chunk = MessageChunk(SecurityPolicyNone().symmetric_cryptography, body=body, chunk_type=chunk_type)
    chunk.MessageHeader.ChannelId = 1
    chunk.MessageHeader.packet_size = len(body) + 24
    chunk.SequenceHeader.RequestId = 1
    chunk.SequenceHeader.SequenceNumber = seq
    return chunk


def _connection(limits: TransportLimits) -> SecureConnection:
    connection = SecureConnection(SecurityPolicyNone(), limits)
    connection.security_token.ChannelId = 1
    return connection


@pytest.mark.parametrize("nonce", [None, b"", bytes(16)])
def test_set_channel_rejects_nonce_of_wrong_length(nonce: bytes | None) -> None:
    policy = SecurityPolicyNone()
    policy.secure_channel_nonce_length = 32
    connection = SecureConnection(policy, TransportLimits())
    result = ua.OpenSecureChannelResult(ServerNonce=nonce)
    with pytest.raises(ua.uaerrors.BadNonceInvalid):
        connection.set_channel(result, ua.SecurityTokenRequestType.Issue, bytes(32))


def test_set_channel_accepts_null_nonce_without_security() -> None:
    connection = SecureConnection(SecurityPolicyNone(), TransportLimits())
    connection.set_channel(ua.OpenSecureChannelResult(), ua.SecurityTokenRequestType.Issue, b"")
    assert connection.remote_nonce == b""


def test_incomplete_message_is_capped_by_max_message_size():
    limits = TransportLimits(max_recv_buffer=1024, max_chunk_count=1000, max_message_size=4096)
    connection = _connection(limits)
    body = bytes(1000)

    for seq in range(1, 5):
        assert connection._receive(_incoming_chunk(seq, body)) is None

    with pytest.raises(ua.UaStatusCodeError):
        connection._receive(_incoming_chunk(5, body))
    assert connection._incoming_parts == []


def test_a_message_within_max_message_size_still_arrives():
    limits = TransportLimits(max_recv_buffer=1024, max_chunk_count=1000, max_message_size=4096)
    connection = _connection(limits)
    body = bytes(1000)

    for seq in range(1, 4):
        assert connection._receive(_incoming_chunk(seq, body)) is None
    message = connection._receive(_incoming_chunk(4, body, ua.ChunkType.Single))

    assert message is not None
    assert connection._incoming_parts == []


def test_unlimited_max_message_size_is_honoured():
    limits = TransportLimits(max_recv_buffer=1024, max_chunk_count=1000, max_message_size=0)
    connection = _connection(limits)
    body = bytes(1000)

    for seq in range(1, 51):
        assert connection._receive(_incoming_chunk(seq, body)) is None

    assert len(connection._incoming_parts) == 50


def test_the_accumulated_size_resets_between_messages():
    limits = TransportLimits(max_recv_buffer=1024, max_chunk_count=1000, max_message_size=4096)
    connection = _connection(limits)
    body = bytes(1000)

    for seq in range(1, 4):
        connection._receive(_incoming_chunk(seq, body))
    connection._receive(_incoming_chunk(4, body, ua.ChunkType.Single))

    for seq in range(5, 8):
        assert connection._receive(_incoming_chunk(seq, body)) is None
    assert connection._receive(_incoming_chunk(8, body, ua.ChunkType.Single)) is not None


def test_an_aborted_message_frees_its_accumulated_size():
    limits = TransportLimits(max_recv_buffer=1024, max_chunk_count=1000, max_message_size=4096)
    connection = _connection(limits)
    body = bytes(1000)

    for seq in range(1, 4):
        connection._receive(_incoming_chunk(seq, body))
    abort = _incoming_chunk(4, struct_to_binary(ua.ErrorMessage()), ua.ChunkType.Abort)
    assert connection._receive(abort) is None

    for seq in range(5, 8):
        assert connection._receive(_incoming_chunk(seq, body)) is None


def test_acknowledge_bounds_each_buffer_by_the_opposite_hello_buffer() -> None:
    limits = TransportLimits(max_recv_buffer=16384, max_send_buffer=65535)
    hello = ua.Hello(ReceiveBufferSize=8192, SendBufferSize=32768)

    ack = limits.create_acknowledge_and_set_limits(hello)

    assert (ack.ReceiveBufferSize, ack.SendBufferSize) == (16384, 8192)
    assert (limits.max_recv_buffer, limits.max_send_buffer) == (16384, 8192)


@pytest.mark.parametrize("initial", [(65535, 65535), (8192, 65535)])
def test_client_sends_what_the_server_receives_and_receives_what_it_sends(initial: tuple[int, int]) -> None:
    limits = TransportLimits(*initial, 0, 0)
    ack = ua.Acknowledge(ReceiveBufferSize=8192, SendBufferSize=65535)

    limits.update_client_limits(ack)

    assert (limits.max_recv_buffer, limits.max_send_buffer) == (65535, 8192)


async def test_absolute_deadband_compares_against_last_reported_value() -> None:
    reported: list[float] = []

    class FakeSubscription:
        data = ua.CreateSubscriptionResult(SubscriptionId=1)

        async def enqueue_datachange_event(self, mid: int, event: ua.MonitoredItemNotification, size: int) -> None:
            reported.append(event.Value.Value.Value)

    service = MonitoredItemService(cast(Any, FakeSubscription()), cast(Any, None))
    mdata = MonitoredItemData()
    mdata.mode = ua.MonitoringMode.Reporting
    mdata.filter = ua.DataChangeFilter(
        Trigger=ua.DataChangeTrigger.StatusValue, DeadbandType=ua.DeadbandType.Absolute, DeadbandValue=2
    )
    service._monitored_items[1] = mdata
    service._monitored_datachange[10] = 1
    for value in (0.0, 1.0, 2.0, 3.0, 4.0, 6.0):
        await service.datachange_callback(10, ua.DataValue(ua.Variant.double(value)))
    assert reported == [0.0, 3.0, 6.0]


@pytest.mark.parametrize("trigger", [ua.DataChangeTrigger.Status, ua.DataChangeTrigger.StatusValue])
async def test_absolute_deadband_is_ignored_when_status_changes(trigger: ua.DataChangeTrigger) -> None:
    """Part 4, 7.22.2: "Deadband is ignored if the status of the data item changes." """
    reported: list[tuple[float, ua.StatusCode]] = []

    class FakeSubscription:
        data = ua.CreateSubscriptionResult(SubscriptionId=1)

        async def enqueue_datachange_event(self, mid: int, event: ua.MonitoredItemNotification, size: int) -> None:
            reported.append((event.Value.Value.Value, event.Value.StatusCode))

    service = MonitoredItemService(cast(Any, FakeSubscription()), cast(Any, None))
    mdata = MonitoredItemData()
    mdata.mode = ua.MonitoringMode.Reporting
    mdata.filter = ua.DataChangeFilter(Trigger=trigger, DeadbandType=ua.DeadbandType.Absolute, DeadbandValue=2)
    service._monitored_items[1] = mdata
    service._monitored_datachange[10] = 1
    uncertain = ua.StatusCode(ua.StatusCodes.UncertainLastUsableValue)
    good = ua.StatusCode(ua.StatusCodes.Good)
    for value, status in ((0.0, good), (0.0, uncertain), (1.0, uncertain), (1.0, good)):
        await service.datachange_callback(10, ua.DataValue(ua.Variant.double(value), StatusCode=status))
    assert reported == [(0.0, good), (0.0, uncertain), (1.0, good)]


@pytest.mark.parametrize(
    "dv",
    [
        ua.DataValue(ua.Variant.double(1.5)),
        ua.DataValue(ua.Variant.from_python(True), SourceTimestamp=datetime.now(UTC), ServerPicoseconds=3),
        ua.DataValue(ua.Variant.from_python("text"), StatusCode=ua.StatusCode.UncertainLastUsableValue),
        ua.DataValue(ua.Variant(None, ua.VariantType.Null), StatusCode=ua.StatusCode.BadNoData),
        ua.DataValue(ua.Variant([1, 2, 3], ua.VariantType.Int32)),
        ua.DataValue(ua.Variant([], ua.VariantType.Double), StatusCode=ua.StatusCode.UncertainLastUsableValue),
        ua.DataValue(ua.Variant(["a", None], ua.VariantType.String)),
        ua.DataValue(ua.Variant([[1, 2], [3, 4]], ua.VariantType.Int32)),
        ua.DataValue(ua.Variant.from_python(ua.Argument(Name="a"))),
        ua.DataValue(ua.Variant.from_python(ua.NodeId(4, 2))),
    ],
)
def test_monitored_item_snapshot_is_an_independent_equal_copy(dv: ua.DataValue) -> None:
    snapshot = _snapshot_datavalue(dv)
    assert snapshot == dv
    assert repr(snapshot) == repr(dv)
    assert snapshot is not dv
    assert snapshot.Value is not None and dv.Value is not None and snapshot.Value is not dv.Value
    assert snapshot.StatusCode is not dv.StatusCode
    if isinstance(dv.Value.Value, (list, ua.Argument, ua.NodeId)):
        assert snapshot.Value.Value is not dv.Value.Value


def test_monitored_item_snapshot_of_array_is_not_reached_by_later_changes() -> None:
    numbers = [1.5, 2.5]
    matrix = [[1, 2], [3, 4]]
    arguments = [ua.Argument(Name="a")]
    snapshots = [
        _snapshot_datavalue(ua.DataValue(ua.Variant(numbers, ua.VariantType.Double))),
        _snapshot_datavalue(ua.DataValue(ua.Variant(matrix, ua.VariantType.Int32))),
        _snapshot_datavalue(ua.DataValue(ua.Variant(arguments, ua.VariantType.ExtensionObject))),
    ]
    numbers[0] = 9.0
    matrix[0][0] = 9
    arguments[0].Name = "b"
    assert [snapshot.to_python() for snapshot in snapshots] == [
        [1.5, 2.5],
        [[1, 2], [3, 4]],
        [ua.Argument(Name="a")],
    ]


@pytest.mark.parametrize(
    "nodeid, field_name",
    [
        (ua.NodeId(5), "Identifier"),
        (ua.NodeId("a", 2), "NamespaceIndex"),
        (ua.NodeId(5), "NodeIdType"),
        (ua.StringNodeId("a", 2), "Identifier"),
        (ua.ExpandedNodeId(5, 2, NamespaceUri="uri"), "NamespaceUri"),
        (ua.ExpandedNodeId(5, 2), "ServerIndex"),
    ],
)
def test_nodeid_is_frozen(nodeid, field_name):
    with pytest.raises(FrozenInstanceError):
        setattr(nodeid, field_name, getattr(nodeid, field_name))


def test_frozen_nodeid_keeps_equality_hash_and_encoding():
    assert ua.NodeId(5) == ua.NodeId(5, 0, ua.NodeIdType.Numeric)
    assert hash(ua.NodeId(5, 2)) == hash((2, 5))
    assert hash(ua.ExpandedNodeId("a", 2, NamespaceUri="uri")) == hash(ua.NodeId("a", 2))
    assert nodeid_to_binary(ua.NodeId(5)) == b"\x00\x05"
    pickled_before_freeze = (
        b"\x80\x02casyncua.ua.uatypes\nExpandedNodeId\nq\x00)\x81q\x01N}q\x02(X\n\x00\x00\x00Identifierq\x03X\x01"
        b"\x00\x00\x00aq\x04X\x0e\x00\x00\x00NamespaceIndexq\x05K\x02X\n\x00\x00\x00NodeIdTypeq\x06casyncua.ua.uatypes"
        b"\nNodeIdType\nq\x07K\x03\x85q\x08Rq\tX\x0c\x00\x00\x00NamespaceUriq\nX\x03\x00\x00\x00uriq\x0bX\x0b\x00\x00"
        b"\x00ServerIndexq\x0cK\x03u\x86q\rb."
    )
    expanded = ua.ExpandedNodeId("a", 2, NamespaceUri="uri", ServerIndex=3)
    unpickled = pickle.loads(pickled_before_freeze)
    assert unpickled == expanded
    assert (unpickled.NodeIdType, unpickled.NamespaceUri, unpickled.ServerIndex) == (ua.NodeIdType.String, "uri", 3)
    assert expanded.__getstate__() == (None, {f.name: getattr(expanded, f.name) for f in fields(expanded)})
    assert nodeid_to_binary(ua.NodeId(300, 2)) == b"\x01\x02\x2c\x01"
    assert nodeid_to_binary(ua.NodeId("a", 2)) == b"\x03\x02\x00\x01\x00\x00\x00a"


def test_plain_expanded_nodeid_in_nodeid_field_encodes_as_nodeid():
    expanded = struct_to_binary(ua.ReadValueId(NodeId=ua.ExpandedNodeId("a", 2)))
    assert expanded == struct_to_binary(ua.ReadValueId(NodeId=ua.NodeId("a", 2)))


@pytest.mark.parametrize(
    "nodeid",
    [ua.ExpandedNodeId("a", 2, NamespaceUri="urn:other"), ua.ExpandedNodeId("a", 2, ServerIndex=1)],
)
def test_expanded_nodeid_with_uri_or_server_index_in_nodeid_field_raises(nodeid):
    with pytest.raises(ua.UaError, match="NodeId field"):
        struct_to_binary(ua.ReadValueId(NodeId=nodeid))
    with pytest.raises(ua.UaError, match="NodeId field"):
        struct_to_binary(ua.ReadRequest(RequestHeader=ua.RequestHeader(AuthenticationToken=nodeid)))


def test_variant_keeps_expanded_nodeid_flags_in_nodeid_type():
    nodeid = ua.ExpandedNodeId("a", 2, NamespaceUri="urn:other", ServerIndex=1)
    assert variant_to_binary(ua.Variant(nodeid, ua.VariantType.NodeId))[1:] == nodeid_to_binary(nodeid)


@pytest.mark.parametrize(
    "nodeid",
    [
        ua.NodeId("a", 2),
        ua.ExpandedNodeId("a", 2),
        ua.ExpandedNodeId("a", 2, NamespaceUri="urn:other"),
        ua.ExpandedNodeId("a", 2, ServerIndex=1),
    ],
)
def test_expanded_nodeid_field_accepts_nodeid_and_expanded_nodeid(nodeid):
    data = struct_to_binary(ua.AddNodesItem(ParentNodeId=nodeid))
    decoded = struct_from_binary(ua.AddNodesItem, ua.utils.Buffer(data)).ParentNodeId
    assert isinstance(decoded, ua.ExpandedNodeId)
    assert decoded == nodeid
    assert decoded.NamespaceUri == getattr(nodeid, "NamespaceUri", None)
    assert decoded.ServerIndex == getattr(nodeid, "ServerIndex", 0)


def test_statuscode_is_frozen():
    status = ua.StatusCode(ua.StatusCodes.BadNodeIdUnknown)
    with pytest.raises(FrozenInstanceError):
        status.value = ua.StatusCodes.Good  # type: ignore[misc]
    assert status == ua.StatusCode("BadNodeIdUnknown")
    assert hash(status) == hash(ua.StatusCode("BadNodeIdUnknown"))
    pickled_before_freeze = (
        b"\x80\x02casyncua.ua.uatypes\nStatusCode\nq\x00)\x81q\x01N}q\x02X\x05\x00\x00\x00valueq\x03\x8a\x05\x00\x004"
        b"\x80\x00s\x86q\x04b."
    )
    assert pickle.loads(pickled_before_freeze) == status
    assert status.__getstate__() == (None, {"value": status.value})
    assert variant_to_binary(ua.Variant.from_python(status)) == b"\x13\x00\x00\x34\x80"


_GUID = uuid.UUID("12345678-1234-5678-1234-567812345678")


@pytest.mark.parametrize(
    "named, existing",
    [
        (ua.NodeId.numeric(5), ua.NodeId(5)),
        (ua.NodeId.numeric(300, 2), ua.NodeId(300, 2)),
        (ua.NodeId.numeric(70000, 2), ua.NodeId(70000, 2)),
        (ua.NodeId.string("a", 2), ua.NodeId("a", 2)),
        (ua.NodeId.string("a"), ua.NodeId("a")),
        (ua.NodeId.guid(_GUID, 3), ua.NodeId(_GUID, 3)),
        (ua.NodeId.bytestring(b"ab", 4), ua.NodeId(b"ab", 4)),
        (ua.NodeId.null(), ua.NodeId()),
        (ua.ExpandedNodeId.string("a", 2), ua.ExpandedNodeId("a", 2)),
    ],
)
def test_nodeid_named_constructors_match_constructor(named, existing):
    assert type(named) is type(existing)
    assert named == existing
    assert hash(named) == hash(existing)
    assert named.NodeIdType == existing.NodeIdType
    assert nodeid_to_binary(named) == nodeid_to_binary(existing)


def test_nodeid_named_constructors_reject_wrong_identifier_type():
    with pytest.raises(ua.UaError):
        ua.NodeId.numeric("a")
    with pytest.raises(ua.UaError):
        ua.NodeId.string(5)
    with pytest.raises(ua.UaError):
        ua.NodeId.guid("a")


def test_nodeid_classmethods_do_not_shadow_annotation_types():
    assert ua_binary.get_safe_type_hints(ua.ExpandedNodeId, {"ua": ua}) == {
        "Identifier": ua.Int32 | ua.String | ua.Guid | ua.ByteString,
        "NamespaceIndex": ua.Int16,
        "NodeIdType": ua.NodeIdType,
        "NamespaceUri": ua.String | None,
        "ServerIndex": ua.Int32,
    }
    description = ua.ReferenceDescription(
        ReferenceTypeId=ua.NodeId.numeric(31),
        NodeId=ua.ExpandedNodeId.string("a", 2),
        TypeDefinition=ua.ExpandedNodeId.guid(_GUID, 3),
    )
    assert struct_from_binary(ua.ReferenceDescription, ua.utils.Buffer(struct_to_binary(description))) == description


def _object_id_names() -> list[str]:
    return [name for name in vars(ua.ObjectIds) if not name.startswith("_")]


def test_node_ids_match_object_ids():
    assert ua.NodeIds.Int64 == ua.NodeId(ua.ObjectIds.Int64)
    assert ua.NodeIds.NodeId == ua.NodeId(ua.ObjectIds.NodeId)
    assert ua.NodeIds.Server_ServerStatus_CurrentTime == ua.NodeId(ua.ObjectIds.Server_ServerStatus_CurrentTime)
    assert ua.NodeIds.Null.is_null()
    assert ua.NodeIds.Int64 is ua.NodeIds.Int64
    assert nodeid_to_binary(ua.NodeIds.HasComponent) == nodeid_to_binary(ua.NodeId(ua.ObjectIds.HasComponent))
    names = _object_id_names()
    assert dir(ua.NodeIds) == sorted(names)
    for name in names:
        nodeid = getattr(ua.NodeIds, name)
        assert type(nodeid) is ua.NodeId
        assert nodeid.NamespaceIndex == 0
        assert nodeid.Identifier == getattr(ua.ObjectIds, name)


def test_node_ids_unknown_name():
    with pytest.raises(AttributeError):
        ua.NodeIds.DoesNotExist
    assert not hasattr(ua.NodeIds, "__wrapped__")


def test_node_ids_stub_declares_every_object_id():
    stub = Path(ua.node_ids.__file__).with_suffix(".pyi").read_text()
    assert re.findall(r"^    (\w+): ClassVar\[_NodeId\]", stub, re.MULTILINE) == _object_id_names()


def _status_code_names() -> list[str]:
    return [name for name in vars(ua.StatusCodes) if not name.startswith("_")]


def test_statuscode_constants_match_status_codes():
    assert ua.StatusCode.Good == ua.StatusCode(ua.StatusCodes.Good)
    assert ua.StatusCode.BadNodeIdUnknown == ua.StatusCode(ua.StatusCodes.BadNodeIdUnknown)
    assert ua.StatusCode.UncertainSimulatedValue == ua.StatusCode("UncertainSimulatedValue")
    assert ua.StatusCode.BadNodeIdUnknown.name == "BadNodeIdUnknown"
    assert ua.StatusCode.Good.is_good()
    names = _status_code_names()
    assert len(names) == len(ua.status_codes.code_to_name_doc)
    for name in names:
        constant = getattr(ua.StatusCode, name)
        assert type(constant) is ua.StatusCode
        assert constant.value == getattr(ua.StatusCodes, name)


def test_statuscode_constants_are_declared_for_type_checkers():
    source = Path(ua.status_codes.__file__).read_text()
    assert re.findall(r"^        (\w+): ClassVar\[StatusCode\]", source, re.MULTILINE) == _status_code_names()


def test_statuscode_constants_do_not_change_instances():
    assert not hasattr(ua.StatusCode(), "__dict__")
    assert ua_binary.get_safe_type_hints(ua.StatusCode, {"ua": ua}) == {"value": ua.UInt32}
    value = ua.DataValue(ua.Variant.from_python(1.5), ua.StatusCode.BadNodeIdUnknown)
    assert struct_from_binary(ua.DataValue, ua.utils.Buffer(struct_to_binary(value))) == value


def test_statuscode_from_name():
    assert ua.StatusCode.from_name("BadNodeIdUnknown") is ua.StatusCode.BadNodeIdUnknown
    for name in ("NoSuchStatus", "from_name", "__doc__", "value"):
        with pytest.raises(ValueError):
            ua.StatusCode.from_name(name)


def test_to_python():
    assert ua.Variant(3, ua.VariantType.Int32).to_python() == 3
    assert ua.Variant.from_python([1.5, 2.5]).to_python() == [1.5, 2.5]
    assert ua.Variant().to_python() is None
    assert ua.DataValue(ua.Variant.from_python("a")).to_python() == "a"
    assert ua.DataValue.from_python(5).to_python() == 5
    assert ua.DataValue().to_python() is None
    empty = ua.DataValue()
    empty.Value = None
    assert empty.to_python() is None


_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


@pytest.mark.parametrize(
    "variant, variant_type",
    [
        (ua.Variant.boolean(True), ua.VariantType.Boolean),
        (ua.Variant.sbyte(-5), ua.VariantType.SByte),
        (ua.Variant.byte(5), ua.VariantType.Byte),
        (ua.Variant.int16(-5), ua.VariantType.Int16),
        (ua.Variant.uint16(5), ua.VariantType.UInt16),
        (ua.Variant.int32(-5), ua.VariantType.Int32),
        (ua.Variant.uint32(5), ua.VariantType.UInt32),
        (ua.Variant.int64(-5), ua.VariantType.Int64),
        (ua.Variant.uint64(5), ua.VariantType.UInt64),
        (ua.Variant.float32(1.5), ua.VariantType.Float),
        (ua.Variant.double(1.5), ua.VariantType.Double),
        (ua.Variant.string("a"), ua.VariantType.String),
        (ua.Variant.date_time(_NOW), ua.VariantType.DateTime),
        (ua.Variant.guid(_GUID), ua.VariantType.Guid),
        (ua.Variant.bytestring(b"ab"), ua.VariantType.ByteString),
        (ua.Variant.xml_element(ua.XmlElement("<a/>")), ua.VariantType.XmlElement),
        (ua.Variant.nodeid(ua.NodeId.string("a", 2)), ua.VariantType.NodeId),
        (ua.Variant.expanded_nodeid(ua.ExpandedNodeId("a", 2, NamespaceUri="uri")), ua.VariantType.ExpandedNodeId),
        (ua.Variant.status_code(ua.StatusCode.BadNodeIdUnknown), ua.VariantType.StatusCode),
        (ua.Variant.qualified_name(ua.QualifiedName("a", 2)), ua.VariantType.QualifiedName),
        (ua.Variant.localized_text(ua.LocalizedText("a")), ua.VariantType.LocalizedText),
        (ua.Variant.extension_object(ua.EUInformation(NamespaceUri="uri", UnitId=5)), ua.VariantType.ExtensionObject),
        (ua.Variant.data_value(ua.DataValue(ua.Variant.double(1.5))), ua.VariantType.DataValue),
        (ua.Variant.null(), ua.VariantType.Null),
    ],
)
def test_variant_shortcuts(variant, variant_type):
    assert type(variant) is ua.Variant
    assert variant.VariantType == variant_type
    assert variant.is_array is False
    assert variant == ua.Variant(variant.Value, variant_type)
    decoded = variant_from_binary(ua.utils.Buffer(variant_to_binary(variant)))
    assert decoded == variant
    assert decoded.VariantType == variant_type


@dataclass
class _EveryBuiltinType:
    Boolean: ua.Boolean = True
    SByte: ua.SByte = -1
    Byte: ua.Byte = 1
    Int16: ua.Int16 = -2
    UInt16: ua.UInt16 = 2
    Int32: ua.Int32 = -3
    UInt32: ua.UInt32 = 3
    Int64: ua.Int64 = -4
    UInt64: ua.UInt64 = 4
    Float: ua.Float = 1.5
    Double: ua.Double = 2.5
    String: ua.String = "a"
    DateTime: ua.DateTime = _NOW
    Guid: ua.Guid = _GUID
    ByteString: ua.ByteString = b"ab"
    NodeId: ua.NodeId = field(default_factory=lambda: ua.NodeId.string("a", 2))
    ExpandedNodeId: ua.ExpandedNodeId = field(default_factory=lambda: ua.ExpandedNodeId(5, 2, NamespaceUri="uri"))
    StatusCode: ua.StatusCode = ua.StatusCode.BadNodeIdUnknown
    QualifiedName: ua.QualifiedName = field(default_factory=lambda: ua.QualifiedName("a", 2))
    LocalizedText: ua.LocalizedText = field(default_factory=lambda: ua.LocalizedText("a"))
    Variant: ua.Variant = field(default_factory=lambda: ua.Variant.float32(1.5))
    DataValue: ua.DataValue = field(default_factory=lambda: ua.DataValue(ua.Variant.date_time(_NOW)))
    Strings: list[ua.String] = field(default_factory=lambda: [ua.String("a"), ua.String("b")])
    Optional: ua.Guid | None = None


def test_struct_with_every_builtin_type_roundtrips():
    value = _EveryBuiltinType()
    decoded = struct_from_binary(_EveryBuiltinType, ua.utils.Buffer(struct_to_binary(value)))
    assert decoded == value
    for name in ("Float", "DateTime", "Guid", "ByteString", "NodeId", "ExpandedNodeId", "StatusCode"):
        assert type(getattr(decoded, name)) is type(getattr(value, name))
    assert decoded.Variant.VariantType == ua.VariantType.Float
    assert decoded.DataValue.Value.VariantType == ua.VariantType.DateTime


@pytest.mark.parametrize("cls", [ua.NodeId, ua.ExpandedNodeId, ua.StatusCode, ua.Variant, ua.DataValue])
def test_class_attributes_do_not_shadow_annotation_types(cls):
    field_names = set(cls.__dataclass_fields__)
    public = {name for name in dir(cls) if not name.startswith("_")} - field_names
    type_names = {name for name in vars(ua.uatypes) if not name.startswith("_")} | set(vars(builtins))
    assert public & type_names == set()


@pytest.mark.parametrize(
    "name, module",
    [
        ("Subscription", "asyncua.common.subscription"),
        ("DataChangeNotif", "asyncua.common.subscription"),
        ("instantiate", "asyncua.common.instantiate_util"),
        ("new_struct", "asyncua.common.structures104"),
        ("new_struct_field", "asyncua.common.structures104"),
        ("new_enum", "asyncua.common.structures104"),
        ("StateMachine", "asyncua.common.statemachine"),
        ("XmlExporter", "asyncua.common.xmlexporter"),
        ("CertProperties", "asyncua.crypto.uacrypto"),
    ],
)
def test_top_level_reexports(name, module):
    assert getattr(asyncua, name) is getattr(importlib.import_module(module), name)


def test_default_view_description_has_null_timestamp() -> None:
    assert struct_to_binary(ua.ViewDescription()) == bytes(2) + bytes(8) + bytes(4)


def test_hello_announces_the_max_message_size() -> None:
    limits = TransportLimits(max_chunk_count=7, max_message_size=4096)

    hello = limits.create_hello_limits(ua.Hello())

    assert (hello.MaxChunkCount, hello.MaxMessageSize) == (7, 4096)


def test_data_change_filter_triggers_on_status_and_value_by_default() -> None:
    data_change_filter = ua.DataChangeFilter()

    assert data_change_filter.Trigger == ua.DataChangeTrigger.StatusValue
    decoded = struct_from_binary(ua.DataChangeFilter, ua.utils.Buffer(struct_to_binary(data_change_filter)))
    assert decoded.Trigger == ua.DataChangeTrigger.StatusValue


def test_generated_events_declare_variant_types_for_all_fields() -> None:
    from asyncua.common.event_objects import IMPLEMENTED_EVENTS

    for event_class in IMPLEMENTED_EVENTS.values():
        for name, datatype in event_class().data_types.items():
            assert isinstance(datatype, ua.VariantType), f"{event_class.__name__}.{name}"


def test_nodeid_from_string_rejects_expanded_nodeid_strings() -> None:
    with pytest.raises(ua.UaStringParsingError):
        ua.NodeId.from_string("i=45;nsu=urn:a")
    with pytest.raises(ua.UaStringParsingError):
        ua.NodeId.from_string("i=45;srv=3")


def test_expanded_nodeid_from_string_always_returns_an_expanded_nodeid() -> None:
    plain = ua.ExpandedNodeId.from_string("ns=2;i=45")
    full = ua.ExpandedNodeId.from_string("ns=2;i=45;srv=3;nsu=urn:a")

    assert type(plain) is ua.ExpandedNodeId
    assert plain == ua.ExpandedNodeId(45, 2)
    assert full == ua.ExpandedNodeId(45, 2, NamespaceUri="urn:a", ServerIndex=3)


def test_variant_from_python_guesses_like_the_constructor() -> None:
    assert ua.Variant.from_python(3.4) == ua.Variant(3.4, ua.VariantType.Double)
    assert ua.Variant.from_python(3) == ua.Variant(3, ua.VariantType.Int64)
    assert ua.Variant.from_python([1, 2]).is_array
    assert ua.Variant.from_python(3, ua.VariantType.UInt16).VariantType == ua.VariantType.UInt16
    with pytest.raises(ua.UaError):
        ua.Variant.from_python(ua.Variant(3, ua.VariantType.Int64))


def test_variant_array_keeps_type_for_an_empty_list() -> None:
    empty = ua.Variant.array(ua.VariantType.Double, [])
    matrix = ua.Variant.array(ua.VariantType.Int32, [1, 2, 3, 4], [2, 2])

    assert (empty.VariantType, empty.Value, empty.is_array) == (ua.VariantType.Double, [], True)
    assert matrix.Dimensions == [2, 2]
    assert variant_from_binary(ua.utils.Buffer(variant_to_binary(empty))) == empty


def test_datavalue_from_python() -> None:
    now = datetime.now(UTC)
    dv = ua.DataValue.from_python(3, ua.VariantType.Int16, source_timestamp=now)

    assert dv.Value == ua.Variant(3, ua.VariantType.Int16)
    assert dv.SourceTimestamp == now
    assert ua.DataValue.from_python("a").Value.VariantType == ua.VariantType.String


def test_argument_scalar_and_array() -> None:
    scalar = ua.Argument.scalar(ua.NodeIds.Int32, "count")
    array = ua.Argument.array(ua.NodeIds.Double)

    assert (scalar.Name, scalar.DataType, scalar.ValueRank) == ("count", ua.NodeIds.Int32, -1)
    assert (array.Name, array.ValueRank, array.ArrayDimensions) == (None, 1, [0])
    assert struct_from_binary(ua.Argument, ua.utils.Buffer(struct_to_binary(array))).ValueRank == 1


def test_from_python_rejects_a_datavalue() -> None:
    dv = ua.DataValue.from_python(3)
    with pytest.raises(ua.UaError):
        ua.Variant.from_python(dv)
    with pytest.raises(ua.UaError):
        ua.DataValue.from_python(dv)
    assert ua.Variant.from_python(dv, ua.VariantType.DataValue).Value is dv


def test_variant_needs_a_variant_type_for_a_value() -> None:
    assert ua.Variant().VariantType == ua.VariantType.Null
    assert ua.Variant(None).VariantType == ua.VariantType.Null
    assert ua.Variant(None, None).VariantType == ua.VariantType.Null
    with pytest.raises(ua.UaError):
        ua.Variant(3)
    with pytest.raises(ua.UaError):
        ua.Variant(3, None)
    with pytest.raises(ua.UaError):
        ua.Variant(4, ua.Byte)
    with pytest.raises(ua.UaError):
        ua.Variant(ua.Variant(3, ua.VariantType.Int64))


def test_datavalue_needs_a_variant() -> None:
    assert ua.DataValue().Value == ua.Variant()
    with pytest.raises(ua.UaError):
        ua.DataValue(3)


def test_ua_union_is_the_union_structure() -> None:
    assert ua.Union.data_type == ua.NodeId(ua.ObjectIds.Union)


def test_bytestring_nodeid_with_str_identifier() -> None:
    nodeid = ua.NodeId("abc", 2, ua.NodeIdType.ByteString)
    assert nodeid.to_string() == "ns=2;b=YWJj"
    decoded = nodeid_from_binary(ua.utils.Buffer(nodeid_to_binary(nodeid)))
    assert decoded == ua.NodeId(b"abc", 2, ua.NodeIdType.ByteString)


def test_expandednodeid_with_uri_decodes_server_index_zero() -> None:
    nodeid = ua.ExpandedNodeId(5, 0, NamespaceUri="urn:x")
    decoded = nodeid_from_binary(ua.utils.Buffer(nodeid_to_binary(nodeid)))
    assert isinstance(decoded, ua.ExpandedNodeId)
    assert decoded.ServerIndex == 0


def _self_signed_certificate(private_key: rsa.RSAPrivateKey) -> x509.Certificate:
    return cert_gen.generate_self_signed_app_certificate(
        private_key, "test", {}, [x509.UniformResourceIdentifier("urn:test")], [ExtendedKeyUsageOID.CLIENT_AUTH]
    )


def test_rsa_security_policy_rejects_missing_peer_certificate() -> None:
    key = cert_gen.generate_private_key()
    with pytest.raises(ua.UaError, match="peer certificate"):
        SecurityPolicyBasic256Sha256(b"", _self_signed_certificate(key), key, ua.MessageSecurityMode.Sign)


def test_rsa_security_policy_rejects_non_rsa_private_key() -> None:
    key = cert_gen.generate_private_key()
    cert = _self_signed_certificate(key)
    with pytest.raises(ua.UaError, match="RSA private key"):
        SecurityPolicyBasic256Sha256(cert, cert, ec.generate_private_key(ec.SECP256R1()), ua.MessageSecurityMode.Sign)


async def test_setup_self_signed_certificate_rejects_non_rsa_key(tmp_path: Path) -> None:
    key_file = tmp_path / "key.pem"
    key_file.write_bytes(uacrypto.pem_from_key(ec.generate_private_key(ec.SECP256R1())))
    with pytest.raises(ValueError, match="RSA private key"):
        await cert_gen.setup_self_signed_certificate(
            key_file, tmp_path / "cert.der", "urn:test", "localhost", [ExtendedKeyUsageOID.CLIENT_AUTH], {}
        )


def test_certificate_auth_without_user_private_key_raises() -> None:
    client = asyncua.Client("opc.tcp://localhost:4840")
    cert = _self_signed_certificate(cert_gen.generate_private_key())
    with pytest.raises(ua.UaError, match="RSA user private key"):
        client._add_certificate_auth(ua.ActivateSessionParameters(), cert, b"")


def test_encrypt_password_without_server_certificate_raises() -> None:
    client = asyncua.Client("opc.tcp://localhost:4840")
    with pytest.raises(ua.UaError, match="server certificate"):
        client._encrypt_password("secret", SecurityPolicyBasic256Sha256.URI)


async def test_register_server2_sends_discovery_configuration_as_list(monkeypatch: pytest.MonkeyPatch) -> None:
    client = asyncua.Client("opc.tcp://localhost:4840")
    sent: list[ua.RegisterServer2Parameters] = []

    async def register_server2(params: ua.RegisterServer2Parameters) -> None:
        sent.append(params)

    async def register_server(server: ua.RegisteredServer) -> None:
        pass

    monkeypatch.setattr(client.uaclient, "register_server2", register_server2)
    monkeypatch.setattr(client.uaclient, "register_server", register_server)
    server = SimpleNamespace(
        get_application_uri=lambda: "urn:test",
        product_uri="urn:product",
        endpoint=urlparse("opc.tcp://localhost:4840"),
        application_type=ua.ApplicationType.Server,
        name="test",
    )
    config = ua.MdnsDiscoveryConfiguration(MdnsServerName="test")
    await client.register_server(server, config)
    assert sent[0].DiscoveryConfiguration == [config]
    assert struct_from_binary(ua.RegisterServer2Parameters, ua.utils.Buffer(struct_to_binary(sent[0]))) == sent[0]


async def test_sql_history_stores_a_datavalue_without_value() -> None:
    history = HistorySQLite(":memory:")
    await history.init()
    node_id = ua.NodeId(1, 2)
    await history.new_historized_node(node_id, None)
    bad = ua.DataValue(StatusCode=ua.StatusCode(ua.StatusCodes.BadNoCommunication), SourceTimestamp=datetime.now(UTC))

    await history.save_node_value(node_id, bad)
    values, _ = await history.read_node_history(node_id, None, None, 0)
    await history.stop()

    assert [dv.StatusCode for dv in values] == [ua.StatusCode(ua.StatusCodes.BadNoCommunication)]
    assert values[0].Value == ua.Variant()


def test_register_server2_returns_one_result_per_discovery_configuration() -> None:
    iserver = InternalServer.__new__(InternalServer)
    iserver._known_servers = {}
    params = ua.RegisterServer2Parameters(
        Server=ua.RegisteredServer(ServerUri="urn:test", ServerNames=[ua.LocalizedText("test")]),
        DiscoveryConfiguration=[ua.MdnsDiscoveryConfiguration(), ua.MdnsDiscoveryConfiguration()],
    )

    results = iserver.register_server2(params)

    assert results == [ua.StatusCode(), ua.StatusCode()]
    assert "urn:test" in iserver._known_servers


@pytest.mark.parametrize("url", ["opc.tcp://localhost", "opc.tcp://:4840"])
async def test_connect_socket_rejects_url_without_host_or_port(url: str) -> None:
    with pytest.raises(ua.UaError, match="needs a host and a port"):
        await asyncua.Client(url).connect_socket()


class _HistorySession:
    def __init__(self, history_data: Any) -> None:
        self.history_data = history_data

    async def history_read(self, parameters: ua.HistoryReadParameters) -> list[ua.HistoryReadResult]:
        return [
            ua.HistoryReadResult(StatusCode=ua.StatusCode(ua.StatusCodes.GoodNoData), HistoryData=self.history_data)
        ]


async def test_read_history_treats_a_null_history_data_as_no_values() -> None:
    node = asyncua.Node(_HistorySession(ua.ExtensionObject()), ua.NodeId(1, 2))
    assert await node.read_raw_history() == []


async def test_read_history_rejects_an_unexpected_history_data() -> None:
    node = asyncua.Node(_HistorySession(ua.HistoryEvent()), ua.NodeId(1, 2))
    with pytest.raises(ua.UaError, match="Expected HistoryData"):
        await node.read_raw_history()


async def test_subscription_requests_before_creation_raise_ua_error() -> None:
    from asyncua.common.subscription import Subscription

    sub = Subscription(None, ua.CreateSubscriptionParameters())
    with pytest.raises(ua.UaError, match="not created"):
        await sub.create_monitored_items([])


def test_security_policy_missing_certificates_stay_none() -> None:
    policy_none = SecurityPolicyNone()
    assert policy_none.peer_certificate is None
    assert policy_none.host_certificate is None

    policy_empty_peer = SecurityPolicyNone(b"", None)
    assert policy_empty_peer.peer_certificate is None
    assert policy_empty_peer.host_certificate is None

    key = cert_gen.generate_private_key()
    peer_cert = _self_signed_certificate(key)
    policy_rsa = SecurityPolicyBasic256Sha256(peer_cert, None, key, ua.MessageSecurityMode.Sign)
    assert policy_rsa.peer_certificate == uacrypto.der_from_x509(peer_cert)
    assert policy_rsa.host_certificate is None

    response = ua.CreateSessionResponse()
    response.Parameters.ServerCertificate = policy_none.host_certificate
    decoded = struct_from_binary(ua.CreateSessionResponse, ua.utils.Buffer(struct_to_binary(response)))
    assert decoded.Parameters.ServerCertificate is None


@pytest.mark.parametrize(
    ("variant_type", "values", "expected"),
    [
        (ua.VariantType.Double, [[0.0, 0.0], [0.5, 0.5], [3.0, 0.0], [3.0, 0.5]], [[0.0, 0.0], [3.0, 0.0]]),
        (ua.VariantType.String, ["a", "b", "b", "c"], ["a", "b", "c"]),
        (ua.VariantType.Boolean, [False, True, True, False], [False, True, False]),
    ],
)
async def test_absolute_deadband_on_arrays_and_non_numbers(
    variant_type: ua.VariantType, values: list[Any], expected: list[Any]
) -> None:
    reported: list[Any] = []

    class FakeSubscription:
        data = ua.CreateSubscriptionResult(SubscriptionId=1)

        async def enqueue_datachange_event(self, mid: int, event: ua.MonitoredItemNotification, size: int) -> None:
            reported.append(event.Value.Value.Value)

    service = MonitoredItemService(cast(Any, FakeSubscription()), cast(Any, None))
    mdata = MonitoredItemData()
    mdata.mode = ua.MonitoringMode.Reporting
    mdata.filter = ua.DataChangeFilter(
        Trigger=ua.DataChangeTrigger.StatusValue, DeadbandType=ua.DeadbandType.Absolute, DeadbandValue=2
    )
    service._monitored_items[1] = mdata
    service._monitored_datachange[10] = 1
    for value in values:
        await service.datachange_callback(10, ua.DataValue(ua.Variant(value, variant_type)))
    assert reported == expected


@pytest.mark.parametrize(
    ("annotation", "expected"),
    [
        ("'ua.Nullable[ua.String]'", "String"),
        ("'ua.Nullable[list[ua.UInt32]]'", "UInt32"),
        ("'ua.AllowSubtypes[ua.ExtensionObject]'", "ExtensionObject"),
        ("'list[ua.QualifiedName]'", "QualifiedName"),
        ("'ua.LocalizedText | None'", "LocalizedText"),
    ],
)
def test_type_string_from_type_strips_string_wrappers(annotation: str, expected: str) -> None:
    assert ua.uatypes.type_string_from_type(annotation) == expected


@pytest.mark.parametrize("skew", [timedelta(hours=-3), timedelta(0), timedelta(hours=3)])
def test_client_accepts_previous_token_when_server_clock_differs(skew: timedelta) -> None:
    client = _connection(TransportLimits())
    server = _connection(TransportLimits())
    for token_id, request_type in ((1, ua.SecurityTokenRequestType.Issue), (2, ua.SecurityTokenRequestType.Renew)):
        token = ua.ChannelSecurityToken(
            ChannelId=1, TokenId=token_id, CreatedAt=datetime.now(UTC) + skew, RevisedLifetime=3600000
        )
        client.set_channel(ua.OpenSecureChannelResult(SecurityToken=token), request_type, b"")
    client.revolve_tokens()
    server.security_token.TokenId = 1
    data = Buffer(server.message_to_binary(b"sent with the old token", request_id=1))

    message = client.receive_from_header_and_body(header_from_binary(data), data)

    assert message.body().read(len(b"sent with the old token")) == b"sent with the old token"
