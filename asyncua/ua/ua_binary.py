"""
Binary protocol specific functions and constants
"""

from __future__ import annotations

import contextvars
import functools
import logging
import struct
import sys
import threading
import typing
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import Field, fields, is_dataclass
from datetime import datetime
from enum import Enum, IntFlag
from io import BytesIO
from types import UnionType
from typing import IO, Any, TypeVar, get_args, get_origin

from asyncua import ua

from ..common.utils import Buffer
from .uaerrors import UaError
from .uatypes import (
    _bytestring_identifier,
    type_allow_subclass,
    type_from_list,
    type_from_optional,
    type_is_list,
    type_is_optional,
    type_is_union,
    types_or_list_from_union,
)

_logger = logging.getLogger(__name__)

T = TypeVar("T")

_string_encoding = contextvars.ContextVar("ua_string_encoding", default="utf-8")


def get_string_encoding() -> str:
    return _string_encoding.get()


def set_string_encoding(new_encoding: str) -> None:
    _string_encoding.set(new_encoding)


def get_safe_type_hints(cls: type, extra_ns: dict[str, Any] | None = None) -> dict[str, Any]:
    # Use globalns=None so that get_type_hints automatically resolves the
    # module globals of cls (e.g. bare names like Byte).
    # Pass extra_ns (e.g. {'ua': ua}) as localns so ua.Xxx annotations resolve too.
    # Filter out properties from the class dict to avoid shadowing.
    localns = {k: v for k, v in cls.__dict__.items() if not isinstance(v, property)}
    if extra_ns:
        localns.update(extra_ns)

    return typing.get_type_hints(cls, globalns=None, localns=localns)


def test_bit(data: int, offset: int) -> int:
    mask = 1 << offset
    return data & mask


def set_bit(data: int, offset: int) -> int:
    mask = 1 << offset
    return data | mask


def unset_bit(data: int, offset: int) -> int:
    mask = 1 << offset
    return data & ~mask


class _DateTime:
    @staticmethod
    def pack(dt: datetime) -> bytes:
        epch = ua.datetime_to_win_epoch(dt)
        return Primitives.Int64.pack(epch)

    @staticmethod
    def unpack(data: Buffer | IO[bytes]) -> Any:
        epch = Primitives.Int64.unpack(data)
        return ua.win_epoch_to_datetime(epch)


class _Bytes:
    @staticmethod
    def pack(data: bytes | None) -> bytes:
        if data is None:
            return Primitives.Int32.pack(-1)
        length = len(data)
        return Primitives.Int32.pack(length) + data

    @staticmethod
    def unpack(data: Buffer | IO[bytes]) -> bytes | None:
        length = Primitives.Int32.unpack(data)
        if length == -1:
            return None
        return data.read(length)


class _String:
    @staticmethod
    def pack(string: str | bytes | None) -> bytes:
        if isinstance(string, str):
            string = string.encode(get_string_encoding(), errors="surrogateescape")
        return _Bytes.pack(string)

    @staticmethod
    def unpack(data: Buffer | IO[bytes]) -> str | None:
        b = _Bytes.unpack(data)
        if b is None:
            return b
        return b.decode(
            get_string_encoding(), errors="surrogateescape"
        )  # not need to be strict here, this is user data


class _Null:
    @staticmethod
    def pack(data: Any) -> bytes:
        return b""

    @staticmethod
    def unpack(data: Any) -> None:
        return None


class _Guid:
    @staticmethod
    def pack(guid: uuid.UUID) -> bytes:
        # convert python UUID 6 field format to OPC UA 4 field format
        f1 = Primitives.UInt32.pack(guid.time_low)
        f2 = Primitives.UInt16.pack(guid.time_mid)
        f3 = Primitives.UInt16.pack(guid.time_hi_version)
        f4a = Primitives.Byte.pack(guid.clock_seq_hi_variant)
        f4b = Primitives.Byte.pack(guid.clock_seq_low)
        f4c = struct.pack(">Q", guid.node)[2:8]  # no primitive .pack available for 6 byte int
        f4 = f4a + f4b + f4c
        # concat byte fields
        b = f1 + f2 + f3 + f4

        return b

    @staticmethod
    def unpack(data: Buffer | IO[bytes]) -> uuid.UUID:
        # convert OPC UA 4 field format to python UUID bytes
        f1 = struct.pack(">I", Primitives.UInt32.unpack(data))
        f2 = struct.pack(">H", Primitives.UInt16.unpack(data))
        f3 = struct.pack(">H", Primitives.UInt16.unpack(data))
        f4 = data.read(8)
        # concat byte fields
        b = f1 + f2 + f3 + f4

        return uuid.UUID(bytes=b)


class _Primitive1:
    def __init__(self, fmt: str) -> None:
        self._fmt = fmt
        st = struct.Struct(fmt.format(1))
        self.size = st.size
        self.format = st.format
        self.pack: Callable[[Any], bytes] = st.pack
        size = st.size
        unpack = st.unpack

        def unpack_one(data: Buffer | IO[bytes]) -> Any:
            return unpack(data.read(size))[0]

        self.unpack: Callable[[Buffer | IO[bytes]], Any] = unpack_one

    def pack_array(self, data: Sequence[Any] | None) -> bytes:
        if data is None:
            return Primitives.Int32.pack(-1)
        if not isinstance(data, (tuple, list)):
            _logger.warning('ua_binary.py > _Primitive1 > pack_array > data: %s is not a instance of "list"!', data)
            return Primitives.Int32.pack(-1)  # to prevent crashing while runtime
        size_data = Primitives.Int32.pack(len(data))
        return size_data + struct.pack(self._fmt.format(len(data)), *data)

    def unpack_array(self, data: Buffer | IO[bytes], length: int) -> tuple[Any, ...] | None:
        if length == -1:
            return None
        if length == 0:
            return ()
        return struct.unpack(self._fmt.format(length), data.read(self.size * length))


class Primitives1:
    SByte = _Primitive1("<{:d}b")
    Int16 = _Primitive1("<{:d}h")
    Int32 = _Primitive1("<{:d}i")
    Int64 = _Primitive1("<{:d}q")
    Byte = _Primitive1("<{:d}B")
    Char = Byte
    UInt16 = _Primitive1("<{:d}H")
    UInt32 = _Primitive1("<{:d}I")
    UInt64 = _Primitive1("<{:d}Q")
    Boolean = _Primitive1("<{:d}?")
    Double = _Primitive1("<{:d}d")
    Float = _Primitive1("<{:d}f")


class Primitives(Primitives1):
    Null = _Null()
    String = _String()
    Bytes = _Bytes()
    ByteString = _Bytes()
    CharArray = _String()
    DateTime = _DateTime()
    Guid = _Guid()


@functools.cache
def create_uatype_serializer(vtype: ua.VariantType) -> Callable[[Any], bytes]:
    if hasattr(Primitives, vtype.name):
        return getattr(Primitives, vtype.name).pack
    if vtype.value > 25:
        return Primitives.Bytes.pack
    if vtype == ua.VariantType.ExtensionObject:
        return extensionobject_to_binary
    if vtype in (ua.VariantType.NodeId, ua.VariantType.ExpandedNodeId):
        return nodeid_to_binary
    if vtype == ua.VariantType.Variant:
        return variant_to_binary
    return struct_to_binary


def pack_uatype(vtype: ua.VariantType, value: Any) -> bytes:
    return create_uatype_serializer(vtype)(value)


@functools.cache
def _create_uatype_deserializer(vtype: ua.VariantType) -> Callable[[Any], Any]:
    if hasattr(Primitives, vtype.name):
        return getattr(Primitives, vtype.name).unpack
    if vtype.value > 25:
        return Primitives.Bytes.unpack
    if vtype == ua.VariantType.ExtensionObject:
        return extensionobject_from_binary
    if vtype == ua.VariantType.NodeId:
        return nodeid_from_binary
    if vtype == ua.VariantType.ExpandedNodeId:
        return expandednodeid_from_binary
    if vtype == ua.VariantType.Variant:
        return variant_from_binary
    if hasattr(ua, vtype.name):
        cls = getattr(ua, vtype.name)
        return _create_dataclass_deserializer(cls)
    raise UaError(f"Cannot unpack unknown variant type {vtype}")


def unpack_uatype(vtype: ua.VariantType, data: Buffer | IO[bytes]) -> Any:
    return _create_uatype_deserializer(vtype)(data)


@functools.cache
def create_uatype_array_serializer(vtype: ua.VariantType) -> Callable[[Any], bytes]:
    if hasattr(Primitives1, vtype.name):
        data_type = getattr(Primitives1, vtype.name)
        return data_type.pack_array
    serializer = create_uatype_serializer(vtype)

    def serialize(array: Sequence[Any] | None) -> bytes:
        if array is None:
            return b"\xff\xff\xff\xff"
        length = Primitives.Int32.pack(len(array))
        return length + b"".join(serializer(val) for val in array)

    return serialize


def pack_uatype_array(vtype: ua.VariantType, array: Sequence[Any] | None) -> bytes:
    return create_uatype_array_serializer(vtype)(array)


def unpack_uatype_array(vtype: ua.VariantType, data: Buffer | IO[bytes]) -> list[Any] | None:
    return _create_uatype_array_deserializer(vtype)(data)


@functools.cache
def _create_uatype_array_deserializer(vtype: ua.VariantType) -> Callable[[Any], list[Any] | None]:
    if hasattr(Primitives1, vtype.name):  # Fast primitive array deserializer
        unpack_array = getattr(Primitives1, vtype.name).unpack_array
    else:  # Revert to slow serial unpacking.
        deserialize_element = _create_uatype_deserializer(vtype)

        def unpack_array(data: Buffer | IO[bytes], length: int) -> Iterable[Any]:
            if vtype is ua.VariantType.Null and length > MAX_RESHAPE_ELEMENTS:
                raise UaError(
                    f"Null array declares {length} elements, exceeds MAX_RESHAPE_ELEMENTS={MAX_RESHAPE_ELEMENTS}"
                )
            return (deserialize_element(data) for _ in range(length))

    def deserialize(data: Buffer | IO[bytes]) -> list[Any] | None:
        length = Primitives.Int32.unpack(data)
        if length == -1:
            return None
        # Remark: works without tuple conversion to list.
        return list(unpack_array(data, length))

    return deserialize


@functools.cache
def resolve_uatype(ftype: Any) -> tuple[Any, bool]:
    if isinstance(ftype, str):
        # Resolve string hint
        if ftype.startswith("ua."):
            ftype = getattr(ua, ftype[3:])
        elif hasattr(ua, ftype):
            ftype = getattr(ua, ftype)
        else:
            try:
                ftype = eval(
                    ftype,
                    {
                        "ua": ua,
                        "typing": typing,
                        "list": list,
                        "List": list,
                        "Union": typing.Union,
                        "Optional": typing.Optional,
                        "Dict": dict,
                    },
                )
            except Exception:
                _logger.exception("Failed to resolve type hint: %s", ftype)
    is_optional = type_is_optional(ftype)
    if is_optional:
        ftype = type_from_optional(ftype)
    return ftype, is_optional


def _resolve_type_in_dataclass_context(ftype: Any, dataclazz: type) -> Any:
    # Forward references stored as raw strings (e.g. "OtherDataclass") need to be
    # eval'd against the dataclass's module globals so list element types can be
    # resolved without the eager class lookup breaking on mutually-recursive
    # dataclasses (A has list[B], B has list[A]).
    if not isinstance(ftype, str):
        return ftype
    module = sys.modules.get(getattr(dataclazz, "__module__", "")) if isinstance(dataclazz, type) else None
    namespace: dict[str, Any] = {
        "ua": ua,
        "typing": typing,
        "list": list,
        "List": list,
        "Union": typing.Union,
        "Optional": typing.Optional,
        "Dict": dict,
    }
    if module is not None:
        namespace.update(vars(module))
    if isinstance(dataclazz, type):
        namespace.update({k: v for k, v in dataclazz.__dict__.items() if not isinstance(v, property)})
    try:
        return eval(ftype, namespace)
    except Exception:
        return ftype


def field_serializer(uatype: Any, is_optional: bool, dataclazz: type) -> Callable[[Any], bytes]:
    if type_is_list(uatype):
        ft = type_from_list(uatype)
        ft = _resolve_type_in_dataclass_context(ft, dataclazz)
        if is_optional:
            return lambda val: b"" if val is None else create_list_serializer(ft)(val)
        return create_list_serializer(ft)
    if uatype == dataclazz:
        if is_optional:
            return lambda val: b"" if val is None else create_type_serializer(uatype)(val)
        return lambda x: create_type_serializer(uatype)(x)
    serializer = create_type_serializer(uatype)
    if is_optional:
        return lambda val: b"" if val is None else serializer(val)
    return serializer


_DATAVALUE_BINARY_FIELD_ORDER = (
    "Encoding",
    "Value",
    "StatusCode",
    "SourceTimestamp",
    "SourcePicoseconds",
    "ServerTimestamp",
    "ServerPicoseconds",
)


def _in_binary_order(objtype: type, items: list[T], name: Callable[[T], str]) -> list[T]:
    if objtype is not ua.DataValue:
        return items
    return sorted(items, key=lambda item: _DATAVALUE_BINARY_FIELD_ORDER.index(name(item)))


_ENCODING_BIT_OVERRIDES: dict[type, dict[str, int]] = {
    ua.DiagnosticInfo: {"LocalizedText": 0x04, "Locale": 0x08},
}


def _encoding_bit(dataclazz: type, name: str, enc_count: int) -> int:
    return _ENCODING_BIT_OVERRIDES.get(dataclazz, {}).get(name, 1 << enc_count)


def _has_encoding_mask(data_fields: tuple[Field[Any], ...], has_optional_fields: bool) -> bool:
    return any(f.name == "Encoding" and (has_optional_fields or not f.init) for f in data_fields)


@functools.cache
def create_dataclass_serializer(dataclazz: type) -> Callable[[Any], bytes]:
    """Given a dataclass, return a function that serializes instances of this dataclass"""
    data_fields = fields(dataclazz)
    # The result is cached, so get_type_hints only runs once per class.
    try:
        resolved_fieldtypes = get_safe_type_hints(dataclazz, {"ua": ua})
    except Exception:
        _logger.warning("Failed to resolve type hints for %s", dataclazz)
        resolved_fieldtypes = {f.name: f.type for f in data_fields}

    if issubclass(dataclazz, ua.UaUnion):
        union_clazz: type[ua.UaUnion] = dataclazz
        encoding_funcs = [field_serializer(*resolve_uatype(t), dataclazz) for t in union_clazz._union_types]

        def union_serialize(obj: Any) -> bytes:
            bin = Primitives.UInt32.pack(obj.Encoding)
            # 0 => None
            # 1.. => union fields
            if obj.Encoding > 0 and obj.Encoding <= len(encoding_funcs):
                serialize = encoding_funcs[obj.Encoding - 1]
                return b"".join([bin, serialize(obj.Value)])
            return bin

        return union_serialize
    option_fields_encodings = [  # Name and binary encoding of optional fields
        (field.name, _encoding_bit(dataclazz, field.name, enc_count))
        for enc_count, field in enumerate(filter(lambda f: type_is_optional(resolved_fieldtypes[f.name]), data_fields))
    ]
    encoding_functions = [
        (f.name, field_serializer(*resolve_uatype(resolved_fieldtypes[f.name]), dataclazz)) for f in data_fields
    ]
    encoding_functions = _in_binary_order(dataclazz, encoding_functions, lambda item: item[0])
    has_encoding_mask = _has_encoding_mask(data_fields, bool(option_fields_encodings))
    return _generate_struct_serializer(dataclazz, encoding_functions, option_fields_encodings, has_encoding_mask)


def _compile_function(name: str, lines: list[str], namespace: dict[str, Any], objtype: type) -> Callable[..., Any]:
    exec(compile("\n".join(lines), f"<asyncua {name} {objtype.__name__}>", "exec"), namespace)
    return namespace[name]


def _generate_struct_serializer(
    objtype: type,
    encoding_functions: list[tuple[str, Callable[[Any], bytes]]],
    option_fields_encodings: list[tuple[str, int]],
    has_encoding_mask: bool,
) -> Callable[[Any], bytes]:
    """
    Build a serializer that packs each field in order, with one statement per field instead of a loop.
    """
    namespace: dict[str, Any] = {"_join": b"".join}
    lines = ["def serialize(obj):"]
    if has_encoding_mask:
        lines.append("    enc = 0")
        for name, enc_val in option_fields_encodings:
            lines.append(f"    if obj.{name} is not None:")
            lines.append(f"        enc |= {enc_val}")
    parts = []
    for index, (name, serializer) in enumerate(encoding_functions):
        namespace[f"_s{index}"] = serializer
        if has_encoding_mask and name == "Encoding":
            parts.append(f"_s{index}(enc),")
        else:
            parts.append(f"_s{index}(obj.{name}),")
    lines.append(f"    return _join(({' '.join(parts)}))")
    return _compile_function("serialize", lines, namespace, objtype)


def struct_to_binary(obj: Any) -> bytes:
    serializer = create_dataclass_serializer(obj.__class__)
    return serializer(obj)


@functools.cache
def create_enum_serializer(uatype: type) -> Callable[[Any], bytes]:
    if issubclass(uatype, IntFlag):
        typename = "UInt32"
        if hasattr(uatype, "datatype"):
            typename = uatype.datatype()
        return getattr(Primitives, typename).pack
    if isinstance(uatype, Enum):
        return lambda val: Primitives.Int32.pack(val.value)
    return Primitives.Int32.pack


def strip_optional(tp: Any) -> Any:
    """Return the type with NoneType stripped if tp is Optional."""
    if get_origin(tp) is UnionType:
        args = tuple(a for a in get_args(tp) if a is not type(None))
        if len(args) == 1:
            return args[0]
        return args  # still a union, but without NoneType
    return tp


@functools.cache
def create_type_serializer(uatype: type) -> Callable[[Any], bytes]:
    """Create a binary serialization function for the given UA type"""
    if not type_is_optional(uatype) and type_allow_subclass(uatype):
        return extensionobject_to_binary
    if type_is_list(uatype):
        return create_list_serializer(type_from_list(uatype))
    if issubclass(uatype, Enum):
        return create_enum_serializer(uatype)
    if hasattr(Primitives, uatype.__name__):
        return getattr(Primitives, uatype.__name__).pack
    if uatype is ua.NodeId:
        return nodeid_field_to_binary
    if hasattr(ua.VariantType, uatype.__name__):
        vtype = getattr(ua.VariantType, uatype.__name__)
        return create_uatype_serializer(vtype)
    if issubclass(uatype, ua.NodeId):
        return nodeid_to_binary
    if issubclass(uatype, ua.Variant):
        return variant_to_binary
    if is_dataclass(uatype):
        return create_dataclass_serializer(uatype)
    raise UaError(f"No known way to pack value of type {uatype} to ua binary")


def to_binary(uatype: type, val: Any) -> bytes:
    return create_type_serializer(uatype)(val)


@functools.cache
def create_list_serializer(uatype: Any) -> Callable[[Sequence[Any] | None], bytes]:
    """
    Given a type, return a function that takes a list of instances
    of that type and serializes it.

    The element serializer is resolved on first call, not at construction time,
    so mutually-recursive dataclass lists (A has list[B], B has list[A]) do not
    infinitely re-enter when their codecs are first built.
    """
    if isinstance(uatype, type) and hasattr(Primitives1, uatype.__name__):
        data_type = getattr(Primitives1, uatype.__name__)
        return data_type.pack_array
    none_val = Primitives.Int32.pack(-1)
    type_serializer: Callable[[Any], bytes] | None = None

    def serialize(val: Sequence[Any] | None) -> bytes:
        nonlocal type_serializer
        if val is None:
            return none_val
        if type_serializer is None:
            type_serializer = create_type_serializer(uatype)
        data_size = Primitives.Int32.pack(len(val))
        return data_size + b"".join(type_serializer(el) for el in val)

    return serialize


def list_to_binary(uatype: type, val: Sequence[Any] | None) -> bytes:
    return create_list_serializer(uatype)(val)


_pack_twobyte_nodeid = struct.Struct("<BB").pack
_pack_fourbyte_nodeid = struct.Struct("<BBH").pack
_pack_numeric_nodeid = struct.Struct("<BHI").pack
_pack_nodeid_namespace = struct.Struct("<BH").pack
_unpack_fourbyte_nodeid = struct.Struct("<BH").unpack
_unpack_numeric_nodeid = struct.Struct("<HI").unpack


def _create_nodeid_serializer(accept_expanded: bool) -> Callable[[ua.NodeId], bytes]:
    def serialize(nodeid: ua.NodeId) -> bytes:
        nidtype = nodeid.NodeIdType
        if nidtype == ua.NodeIdType.TwoByte:
            packed = _pack_twobyte_nodeid(nidtype.value, nodeid.Identifier)
        elif nidtype == ua.NodeIdType.FourByte:
            packed = _pack_fourbyte_nodeid(nidtype.value, nodeid.NamespaceIndex, nodeid.Identifier)
        elif nidtype == ua.NodeIdType.Numeric:
            packed = _pack_numeric_nodeid(nidtype.value, nodeid.NamespaceIndex, nodeid.Identifier)
        elif nidtype == ua.NodeIdType.String:
            packed = _pack_nodeid_namespace(nidtype.value, nodeid.NamespaceIndex) + Primitives.String.pack(
                nodeid.Identifier
            )
        elif nidtype == ua.NodeIdType.ByteString:
            packed = _pack_nodeid_namespace(nidtype.value, nodeid.NamespaceIndex) + Primitives.Bytes.pack(
                _bytestring_identifier(nodeid.Identifier)
            )
        elif nidtype == ua.NodeIdType.Guid:
            packed = _pack_nodeid_namespace(nidtype.value, nodeid.NamespaceIndex) + Primitives.Guid.pack(
                nodeid.Identifier
            )
        else:
            raise UaError(f"Unknown NodeIdType: {nodeid.NodeIdType} for NodeId: {nodeid}")
        if not isinstance(nodeid, ua.ExpandedNodeId):
            return packed
        if not nodeid.NamespaceUri and not nodeid.ServerIndex:
            return packed
        if not accept_expanded:
            raise UaError(f"A NodeId field cannot hold an ExpandedNodeId with a NamespaceUri or ServerIndex: {nodeid}")
        data = bytearray(packed)
        if nodeid.NamespaceUri:
            data[0] = set_bit(data[0], 7)
            data.extend(Primitives.String.pack(nodeid.NamespaceUri))
        if nodeid.ServerIndex:
            data[0] = set_bit(data[0], 6)
            data.extend(Primitives.UInt32.pack(nodeid.ServerIndex))
        return bytes(data)

    return serialize


nodeid_to_binary = _create_nodeid_serializer(accept_expanded=True)
nodeid_field_to_binary = _create_nodeid_serializer(accept_expanded=False)


_NODEID_TYPES = tuple(ua.NodeIdType(value) for value in range(6))


_set_nodeid_identifier = ua.NodeId.__dict__["Identifier"].__set__
_set_nodeid_namespace_index = ua.NodeId.__dict__["NamespaceIndex"].__set__
_set_nodeid_type = ua.NodeId.__dict__["NodeIdType"].__set__


def _nodeid_without_checks(identifier: int | str | bytes | uuid.UUID, nidx: int, nidtype: ua.NodeIdType) -> ua.NodeId:
    nodeid = ua.NodeId.__new__(ua.NodeId)
    _set_nodeid_identifier(nodeid, identifier)
    _set_nodeid_namespace_index(nodeid, nidx)
    _set_nodeid_type(nodeid, nidtype)
    return nodeid


def nodeid_from_binary(data: BytesIO | Buffer) -> ua.NodeId | ua.ExpandedNodeId:
    encoding = ord(data.read(1))
    type_bits = encoding & 0b00111111
    nidtype = _NODEID_TYPES[type_bits] if type_bits < 6 else ua.NodeIdType(type_bits)
    uri = None
    server_idx = None
    identifier: int | str | bytes | uuid.UUID | None

    if nidtype == ua.NodeIdType.TwoByte:
        identifier = ord(data.read(1))
        nidx = 0
    elif nidtype == ua.NodeIdType.FourByte:
        nidx, identifier = _unpack_fourbyte_nodeid(data.read(3))
    elif nidtype == ua.NodeIdType.Numeric:
        nidx, identifier = _unpack_numeric_nodeid(data.read(6))
    elif nidtype == ua.NodeIdType.String:
        nidx = Primitives.UInt16.unpack(data)
        identifier = Primitives.String.unpack(data)
    elif nidtype == ua.NodeIdType.ByteString:
        nidx = Primitives.UInt16.unpack(data)
        identifier = Primitives.Bytes.unpack(data)
    elif nidtype == ua.NodeIdType.Guid:
        nidx = Primitives.UInt16.unpack(data)
        identifier = Primitives.Guid.unpack(data)
    else:
        raise UaError(f"Unknown NodeId encoding: {nidtype}")

    if test_bit(encoding, 7):
        uri = Primitives.String.unpack(data)
    if test_bit(encoding, 6):
        server_idx = Primitives.UInt32.unpack(data)

    if uri is not None or server_idx is not None:
        return ua.ExpandedNodeId(identifier, nidx, nidtype, uri, server_idx or 0)
    if identifier is None:
        return ua.NodeId(identifier, nidx, nidtype)
    return _nodeid_without_checks(identifier, nidx, nidtype)


def expandednodeid_from_binary(data: BytesIO | Buffer) -> ua.ExpandedNodeId:
    nodeid = nodeid_from_binary(data)
    if isinstance(nodeid, ua.ExpandedNodeId):
        return nodeid
    return ua.ExpandedNodeId(nodeid.Identifier, nodeid.NamespaceIndex, nodeid.NodeIdType)


def variant_to_binary(var: ua.Variant) -> bytes:
    encoding = var.VariantType.value & 0b0011_1111
    try:
        if var.is_array or isinstance(var.Value, (list, tuple)):
            body = pack_uatype_array(var.VariantType, ua.flatten(var.Value))
            if var.Dimensions is None:
                encoding |= 0b1000_0000
            else:
                encoding |= 0b1100_0000
                body += pack_uatype_array(ua.VariantType.Int32, var.Dimensions)
        else:
            body = pack_uatype(var.VariantType, var.Value)
    except (struct.error, TypeError, OverflowError) as ex:
        # Common when a Python value does not match VariantType (e.g. float written as Int32).
        # Include VariantType and Python type so callers can find the offender (#1614).
        raise UaError(
            f"Cannot pack VariantType.{getattr(var.VariantType, 'name', var.VariantType)} "
            f"with value {var.Value!r} (python type {type(var.Value).__name__}): {ex}"
        ) from ex
    return Primitives.Byte.pack(encoding) + body


_VARIANT_TYPES = tuple(ua.VariantType(value) for value in range(26))


def _scalar_variant_without_checks(value: Any, vtype: ua.VariantType | ua.VariantTypeCustom) -> ua.Variant:
    variant = ua.Variant.__new__(ua.Variant)
    variant.Value = value
    variant.VariantType = vtype
    variant.Dimensions = None
    variant.is_array = False
    return variant


MAX_DECODE_NESTING_DEPTH: int = 100
"""Upper bound on how deep decoded values may nest.

A Variant can hold a Variant or a DataValue, an ExtensionObject body can hold a
Variant, and a DiagnosticInfo can hold an InnerDiagnosticInfo. Each level costs
only a few bytes, so without a bound a small message raises RecursionError deep
inside decoding. Override at import time if you legitimately exchange more deeply
nested values.
"""


class _DecodeDepth(threading.local):
    # Per thread is enough: decoding never awaits, so tasks cannot interleave inside it.
    value = 0


_decode_depth = _DecodeDepth()


def _nested_decode(deserialize: Callable[..., T], *args: Any) -> T:
    # Only the decode steps that can nest call this; scalars and primitive arrays never touch the counter.
    depth = _decode_depth.value
    if depth >= MAX_DECODE_NESTING_DEPTH:
        raise UaError(f"Decoded value nests deeper than MAX_DECODE_NESTING_DEPTH={MAX_DECODE_NESTING_DEPTH}")
    _decode_depth.value = depth + 1
    try:
        return deserialize(*args)
    finally:
        _decode_depth.value = depth


def variant_from_binary(data: Buffer | IO[bytes]) -> ua.Variant:
    dimensions = None
    array = False
    encoding = ord(data.read(1))
    int_type = encoding & 0b00111111
    vtype = _VARIANT_TYPES[int_type] if int_type <= 25 else ua.datatype_to_varianttype(int_type)
    if test_bit(encoding, 7):
        unpack = unpack_uatype_array
        array = True
    else:
        unpack = unpack_uatype
    if int_type == 23 or int_type == 24:  # DataValue or Variant: the value holds a Variant
        value = _nested_decode(unpack, vtype, data)
    else:
        value = unpack(vtype, data)
    if test_bit(encoding, 6):
        dimensions = unpack_uatype_array(ua.VariantType.Int32, data)
        if value is not None:
            value = _reshape(value, dimensions)
    if array or dimensions is not None or value is None or isinstance(value, (list, tuple, ua.Variant)):
        return ua.Variant(value, vtype, dimensions, is_array=array)
    return _scalar_variant_without_checks(value, vtype)


MAX_RESHAPE_ELEMENTS: int = 1_000_000
"""Upper bound on the declared total size of a Variant Dimensions array.

Guards _reshape() against attacker-controlled Dimensions that would otherwise
allocate hundreds of MB of empty lists. Override at import time on a
per-deployment basis if you legitimately exchange larger dense arrays.
"""


def _reshape(flat: list[Any], dims: list[int]) -> list[Any]:
    subdims = dims[1:]
    subsize = 1
    for i in subdims:
        if i == 0:
            i = 1
        subsize *= i
    declared = dims[0] * subsize
    if declared > MAX_RESHAPE_ELEMENTS:
        raise UaError(
            f"Variant Dimensions declare {declared} elements, exceeds MAX_RESHAPE_ELEMENTS={MAX_RESHAPE_ELEMENTS}"
        )
    while declared > len(flat):
        flat.append([])
    if not subdims or subdims == [0]:
        return flat
    return [_reshape(flat[i : i + subsize], subdims) for i in range(0, len(flat), subsize)]


def extensionobject_from_binary(data: Buffer) -> Any:
    """
    Convert binary-coded ExtensionObject to a Python object.
    Returns an object, or None if TypeId is zero
    """
    typeid = nodeid_from_binary(data)
    encoding = ord(data.read(1))
    body = None
    if encoding & 0b11:
        length = Primitives.Int32.unpack(data)
        if length == -1:
            # Interop fix for old OPC/UA implementations that fail to fill in the length
            body = data
        elif length < 1:
            body = Buffer(b"")
        else:
            body = data.copy(length)
            data.skip(length)
    if typeid.Identifier == 0:
        return ua.ExtensionObject()
    if typeid in ua.extension_objects_by_typeid:
        cls = ua.extension_objects_by_typeid[typeid]
        if body is None:
            raise UaError(f"parsing ExtensionObject {cls.__name__} without data")
        return _nested_decode(from_binary, cls, body)
    if body is not None:
        body_data = body.read(len(body))
    else:
        body_data = None
    e = ua.ExtensionObject(
        TypeId=typeid,
        Body=body_data,
    )
    return e


def _encoding_for_class_via_mro(cls: type) -> Any:
    # Slow path for the first encode of a hand-written subclass in uaprotocol_hand
    # (e.g. ObjectAttributes): walk the MRO to find an ancestor registered in
    # typeid_by_extension_objects, then cache the hit on the subclass so subsequent
    # encodes go through the dict-get fast path.
    for base in cls.__mro__[1:]:
        type_id = ua.typeid_by_extension_objects.get(base)
        if type_id is not None:
            ua.typeid_by_extension_objects[cls] = type_id
            return type_id
    raise KeyError(f"No registered encoding for class {cls}")


@functools.cache
def _encoding_id(cls: type) -> ua.NodeId:
    type_id = ua.typeid_by_extension_objects.get(cls)
    if type_id is None:
        type_id = _encoding_for_class_via_mro(cls)
    return type_id


def extensionobject_to_binary(obj: Any) -> bytes:
    """
    Convert Python object to binary-coded ExtensionObject.
    If obj is None, convert to empty ExtensionObject (TypeId=0, no Body).
    Returns a binary string
    """
    if isinstance(obj, ua.ExtensionObject):
        return struct_to_binary(obj)
    if obj is None:
        type_id = ua.NodeId()
        encoding = 0
        body = None
    else:
        type_id = _encoding_id(obj.__class__)
        encoding = 0x01
        body = struct_to_binary(obj)
    packet = [
        nodeid_to_binary(type_id),
        Primitives.Byte.pack(encoding),
    ]
    if body is not None:
        packet.append(Primitives.Bytes.pack(body))
    return b"".join(packet)


@functools.cache
def _create_list_deserializer(uatype: Any) -> Callable[[Buffer | IO[bytes]], list[Any]]:
    # Resolve the element deserializer lazily so mutually-recursive dataclass
    # lists don't infinitely re-enter during codec construction.
    element_deserializer: Callable[[Any], Any] | None = None

    def _deserialize(data: Buffer | IO[bytes]) -> list[Any]:
        nonlocal element_deserializer
        size = Primitives.Int32.unpack(data)
        if element_deserializer is None:
            element_deserializer = _create_type_deserializer(uatype, type(None))
        return [element_deserializer(data) for _ in range(size)]

    return _deserialize


@functools.cache
def _create_type_deserializer(uatype: Any, dataclazz: type) -> Callable[[Buffer | IO[bytes]], Any]:
    uatype, is_optional = resolve_uatype(uatype)

    if not is_optional and type_is_union(uatype):
        array, uatype = types_or_list_from_union(uatype)
        if not array:
            return _create_type_deserializer(uatype, uatype)
    if type_allow_subclass(uatype):
        return _create_uatype_deserializer(ua.VariantType.ExtensionObject)
    if type_is_list(uatype):
        utype = type_from_list(uatype)
        utype = _resolve_type_in_dataclass_context(utype, dataclazz)
        if isinstance(utype, type) and hasattr(ua.VariantType, utype.__name__):
            vtype = getattr(ua.VariantType, utype.__name__)
            return _create_uatype_array_deserializer(vtype)
        return _create_list_deserializer(utype)
    if uatype is dataclazz and is_dataclass(uatype):
        # Self-recursive scalar field (e.g. DiagnosticInfo.InnerDiagnosticInfo): defer the
        # inner deserializer lookup until decode time so building the outer deserializer
        # doesn't infinitely re-enter.
        return lambda data: _nested_decode(_create_dataclass_deserializer(uatype), data)
    if hasattr(ua.VariantType, uatype.__name__):
        vtype = getattr(ua.VariantType, uatype.__name__)
        return _create_uatype_deserializer(vtype)
    if hasattr(Primitives, uatype.__name__):
        return getattr(Primitives, uatype.__name__).unpack
    return _create_dataclass_deserializer(uatype)


def create_enum_deserializer(uatype: type[IntFlag] | type[Enum]) -> Callable[[Any], Any]:
    if issubclass(uatype, IntFlag):
        typename = "UInt32"
        if hasattr(uatype, "datatype"):
            typename = uatype.datatype()
        unpack = getattr(Primitives, typename).unpack
        return lambda val: uatype(unpack(val))
    return lambda val: uatype(Primitives.Int32.unpack(val))


def from_binary(uatype: type[T] | str, data: Buffer | IO[bytes]) -> T:
    """
    unpack data given an uatype as a string or a python dataclass using ua types
    """
    return _create_type_deserializer(uatype, type(None))(data)


@functools.cache
def _create_dataclass_deserializer(objtype: type | str) -> Callable[[Buffer | IO[bytes]], Any]:
    if isinstance(objtype, str):
        objtype = getattr(ua, objtype)
    assert isinstance(objtype, type)
    if issubclass(objtype, Enum):
        return create_enum_deserializer(objtype)
    if issubclass(objtype, ua.UaUnion):
        union_type: type[ua.UaUnion] = objtype
        typefields = fields(union_type)
        union_field_deserializers = [_create_type_deserializer(t, union_type) for t in union_type._union_types]
        byte_decode = next(_create_type_deserializer(f.type, type(None)) for f in typefields if f.name == "Encoding")

        def decode_union(data: Buffer | IO[bytes]) -> Any:
            enc = byte_decode(data)
            obj: Any = objtype()
            obj.Encoding = enc
            # encoding value
            # 0 => empty union
            # 1..union_fiels => index of the
            if enc > 0 and enc <= len(union_field_deserializers):
                obj.Value = union_field_deserializers[enc - 1](data)
            else:
                obj.Value = None
            return obj

        return decode_union
    enc_count = 0
    dc_field_deserializers: _FieldDeserializers = []
    resolved_fieldtypes = get_safe_type_hints(objtype, {"ua": ua})
    for field in fields(objtype):
        optional_enc_bit = 0
        field_type = resolved_fieldtypes[field.name]
        # if our member has a switch and it is not set we will need to skip it
        if type_is_optional(field_type):
            optional_enc_bit = _encoding_bit(objtype, field.name, enc_count)
            enc_count += 1
            field_type = type_from_optional(field_type)
        subtypes = type_allow_subclass(field_type)
        if subtypes:
            deserialize_field = extensionobject_from_binary
        else:
            deserialize_field = _create_type_deserializer(field_type, objtype)
        dc_field_deserializers.append((field, optional_enc_bit, deserialize_field))
    dc_field_deserializers = _in_binary_order(objtype, dc_field_deserializers, lambda item: item[0].name)
    has_encoding_mask = _has_encoding_mask(fields(objtype), enc_count > 0)
    return _generate_struct_deserializer(objtype, dc_field_deserializers, has_encoding_mask)


_FieldDeserializers = list[tuple[Field[Any], int, Callable[[Buffer | IO[bytes]], Any]]]


def _generate_struct_deserializer(
    objtype: type, dc_field_deserializers: _FieldDeserializers, has_encoding_mask: bool
) -> Callable[[Buffer | IO[bytes]], Any]:
    """
    Build a deserializer that reads each field in order, with one statement per field instead of a loop.
    """
    namespace: dict[str, Any] = {"_objtype": objtype}
    for index, (_, _, deserialize_field) in enumerate(dc_field_deserializers):
        namespace[f"_d{index}"] = deserialize_field
    if any(optional_enc_bit for _, optional_enc_bit, _ in dc_field_deserializers):
        lines = _decode_lines_with_optional_fields(dc_field_deserializers, has_encoding_mask)
    else:
        lines = _decode_lines_without_optional_fields(dc_field_deserializers, has_encoding_mask)
    return _compile_function("decode", lines, namespace, objtype)


def _decode_lines_without_optional_fields(
    dc_field_deserializers: _FieldDeserializers, has_encoding_mask: bool
) -> list[str]:
    lines = ["def decode(data):"]
    arguments = []
    for index, (field, _, _) in enumerate(dc_field_deserializers):
        if has_encoding_mask and field.name == "Encoding":
            lines.append(f"    _d{index}(data)")
        else:
            lines.append(f"    _v{index} = _d{index}(data)")
            arguments.append(f"{field.name}=_v{index},")
    lines.append(f"    return _objtype({' '.join(arguments)})")
    return lines


def _decode_lines_with_optional_fields(
    dc_field_deserializers: _FieldDeserializers, has_encoding_mask: bool
) -> list[str]:
    lines = ["def decode(data):", "    kwargs = {}", "    enc = 0"]
    for index, (field, optional_enc_bit, _) in enumerate(dc_field_deserializers):
        if has_encoding_mask and field.name == "Encoding":
            lines.append(f"    enc = _d{index}(data)")
        elif optional_enc_bit == 0:
            lines.append(f"    kwargs[{field.name!r}] = _d{index}(data)")
        else:
            lines.append(f"    if enc & {optional_enc_bit}:")
            lines.append(f"        kwargs[{field.name!r}] = _d{index}(data)")
    lines.append("    return _objtype(**kwargs)")
    return lines


def struct_from_binary(objtype: type[T] | str, data: IO[bytes] | Buffer) -> T:
    """
    unpack an ua struct. Arguments are an objtype as Python dataclass or string
    """
    return _create_dataclass_deserializer(objtype)(data)


def header_to_binary(hdr: ua.Header) -> bytes:
    b = [struct.pack("<3ss", hdr.MessageType, hdr.ChunkType)]
    size = hdr.body_size + 8
    if hdr.MessageType in (ua.MessageType.SecureOpen, ua.MessageType.SecureClose, ua.MessageType.SecureMessage):
        size += 4
    b.append(Primitives.UInt32.pack(size))
    if hdr.MessageType in (ua.MessageType.SecureOpen, ua.MessageType.SecureClose, ua.MessageType.SecureMessage):
        b.append(Primitives.UInt32.pack(hdr.ChannelId))
    return b"".join(b)


def header_from_binary(data: Buffer | IO[bytes]) -> ua.Header:
    hdr = ua.Header()
    msg_type, hdr.ChunkType, hdr.packet_size = struct.unpack("<3scI", data.read(8))
    hdr.MessageType = ua.MessageType(msg_type)
    hdr.body_size = hdr.packet_size - 8
    if hdr.MessageType in (ua.MessageType.SecureOpen, ua.MessageType.SecureClose, ua.MessageType.SecureMessage):
        hdr.body_size -= 4
        hdr.ChannelId = Primitives.UInt32.unpack(data)
        hdr.header_size = 12
    return hdr


def uatcp_to_binary(
    message_type: ua.MessageType, message: ua.Hello | ua.ReverseHello | ua.Acknowledge | ua.ErrorMessage
) -> bytes:
    """
    Convert OPC UA TCP message (see OPC UA specs Part 6, 7.1) to binary.
    The only supported types are Hello, Acknowledge and ErrorMessage
    """
    header = ua.Header(message_type, ua.ChunkType.Single)
    binmsg = struct_to_binary(message)
    header.body_size = len(binmsg)
    return header_to_binary(header) + binmsg


def clear_type_caches() -> None:
    """Drop the cached serializers so that replaced classes can be freed."""
    for cached in (
        resolve_uatype,
        create_dataclass_serializer,
        create_enum_serializer,
        create_type_serializer,
        create_list_serializer,
        _create_list_deserializer,
        _create_type_deserializer,
        _create_dataclass_deserializer,
        _encoding_id,
    ):
        cached.cache_clear()
