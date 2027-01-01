"""
implement ua datatypes
"""

from __future__ import annotations

import ast
import binascii
import itertools
import logging
import re
import types
import typing
import uuid
import weakref
from base64 import b64decode, b64encode
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import IntEnum
from typing import TYPE_CHECKING, Any, ClassVar, Self, TypeAlias, TypeVar, get_args, get_origin
from urllib.parse import unquote

from asyncua.ua.object_ids import ObjectIds

if TYPE_CHECKING:
    import asyncua.ua as ua


from asyncua.ua import status_codes

from .uaerrors import UaError, UaStatusCodeError, UaStringParsingError

_logger = logging.getLogger(__name__)

EPOCH_AS_FILETIME = 116444736000000000  # January 1, 1970 as MS file time
HUNDREDS_OF_NANOSECONDS = 10000000
FILETIME_EPOCH_AS_DATETIME = datetime(1601, 1, 1)
FILETIME_EPOCH_AS_UTC_DATETIME = FILETIME_EPOCH_AS_DATETIME.replace(tzinfo=UTC)
MAX_FILETIME_EPOCH_DATETIME = datetime(9999, 12, 31, 23, 59, 59)
MAX_FILETIME_EPOCH_AS_UTC_DATETIME = MAX_FILETIME_EPOCH_DATETIME.replace(tzinfo=UTC)
MAX_OPC_FILETIME = (
    int((MAX_FILETIME_EPOCH_DATETIME - FILETIME_EPOCH_AS_DATETIME).total_seconds()) * HUNDREDS_OF_NANOSECONDS
)
MAX_INT64 = 2**63 - 1


def type_is_optional(uatype: Any) -> bool:
    return type_is_union(uatype) and type(None) in get_args(uatype)


def type_is_union(uatype: Any) -> bool:
    return get_origin(uatype) in (typing.Union, types.UnionType)


def type_is_list(uatype: Any) -> bool:
    return get_origin(uatype) is list


def type_allow_subclass(uatype: Any) -> bool:
    return get_origin(uatype) not in [types.UnionType, typing.Union, list, None]


def types_or_list_from_union(uatype: Any) -> tuple[bool, Any]:
    # returns the type of a union or the list of type if a list is inside the union
    types = []
    for subtype in get_args(uatype):
        if hasattr(subtype, "_paramspec_tvars"):
            # @hack how to check if a parameter is a list:
            # check if have _paramspec_tvars works for type[X]
            return True, subtype
        if hasattr(subtype, "_name"):
            # @hack how to check if parameter is union or list
            # if _name is not List, it is Union
            if subtype._name == "List":
                return True, subtype
        elif not isinstance(None, subtype):
            types.append(subtype)
    if not types:
        raise ValueError(f"Union {uatype} does not seem to contain a valid type")
    return False, types[0]


def types_from_union(uatype: Any, origin: Any = None) -> list[Any]:
    if origin is None:
        origin = get_origin(uatype)
    if origin != typing.Union:
        raise ValueError(f"{uatype} is not an Union")
    # need to find out what real type is
    types = list(filter(lambda subtype: not isinstance(None, subtype), get_args(uatype)))
    if not types:
        raise ValueError(f"Union {uatype} does not seem to contain a valid type")
    return types


def type_from_list(uatype: Any) -> Any:
    return get_args(uatype)[0]


def type_from_optional(uatype: Any) -> Any:
    return get_args(uatype)[0]


def type_from_allow_subtype(uatype: Any) -> Any:
    return get_args(uatype)[0]


_TYPE_STRING_WRAPPER = re.compile(r"(?:[\w.]+\.)?(?:Optional|list|List|Nullable|AllowSubtypes)\[")
_TYPE_STRING_NOISE = str.maketrans("", "", "]'\"")


def type_string_from_type(uatype: Any) -> str:
    if isinstance(uatype, str):
        # PEP 563 / Python 3.14: type annotations may surface as strings from
        # dataclasses.fields(). Strip optional/list wrappers, quotes, and module
        # prefixes so callers get the bare class name (e.g. "QualifiedName").
        s = _TYPE_STRING_WRAPPER.sub("", uatype).translate(_TYPE_STRING_NOISE)
        return s.split("|", 1)[0].strip().rsplit(".", 1)[-1]
    if type_is_optional(uatype):
        uatype = type_from_optional(uatype)
    if type_is_union(uatype):
        uatype = types_from_union(uatype)[0]
    elif type_is_list(uatype):
        uatype = type_from_list(uatype)
    elif type_allow_subclass(uatype):
        uatype = type_from_allow_subtype(uatype)
    return uatype.__name__


@dataclass
class UaUnion:
    _union_types: ClassVar[list[Any]] = []


if TYPE_CHECKING:
    SByte = int
    Byte = int
    Bytes = bytes
    ByteString = bytes
    Int16 = int
    Int32 = int
    Int64 = int
    UInt16 = int
    UInt32 = int
    UInt64 = int
    Boolean = bool
    Double = float
    Float = float
    Null = None
    String = str
    CharArray = str
    DateTime = datetime
    Guid = uuid.UUID
else:

    class SByte(int):
        pass

    class Byte(int):
        pass

    class Bytes(bytes):
        pass

    class ByteString(bytes):  # what is the difference between Bytes and ByteString??
        pass

    class Int16(int):
        pass

    class Int32(int):
        pass

    class Int64(int):
        pass

    class UInt16(int):
        pass

    class UInt32(int):
        pass

    class UInt64(int):
        pass

    class Boolean:  # Boolean(bool) is not supported in Python
        pass

    class Double(float):
        pass

    class Float(float):
        pass

    class Null:  # Null(NoneType) is not supported in Python
        pass

    class String(str):
        pass

    class CharArray(str):
        pass

    class DateTime(datetime):
        pass

    class Guid(uuid.UUID):
        pass


_FieldT = TypeVar("_FieldT")

if TYPE_CHECKING:
    AllowSubtypes: TypeAlias = _FieldT
    Nullable: TypeAlias = _FieldT | None
else:
    AllowSubtypes = type

    class Nullable:
        def __class_getitem__(cls, item: Any) -> Any:
            return item


class Enumeration(IntEnum):
    pass


_microsecond = timedelta(microseconds=1)


def datetime_to_win_epoch(dt: datetime) -> int:
    if dt.tzinfo is None:
        ref = FILETIME_EPOCH_AS_DATETIME
        max_ep = MAX_FILETIME_EPOCH_DATETIME
    else:
        ref = FILETIME_EPOCH_AS_UTC_DATETIME
        max_ep = MAX_FILETIME_EPOCH_AS_UTC_DATETIME
    # Python datetime starts from year 1, opc ua only support dates starting 1601-01-01 12:00AM UTC
    # So we need to trunc the value to zero
    if ref >= dt:
        return 0
    # A date/time is encoded as the maximum value for an Int64 if either
    # The value is equal to or greater than 9999-12-31 11:59:59PM UTC,
    if dt >= max_ep:
        return MAX_INT64
    return 10 * ((dt - ref) // _microsecond)


def get_win_epoch() -> datetime:
    return win_epoch_to_datetime(0)


def win_epoch_to_datetime(epch: int) -> datetime:
    if epch >= MAX_OPC_FILETIME:
        # FILETIMEs after 31 Dec 9999 are truncated to max value
        return MAX_FILETIME_EPOCH_AS_UTC_DATETIME
    if epch < 0:
        return FILETIME_EPOCH_AS_UTC_DATETIME
    return FILETIME_EPOCH_AS_UTC_DATETIME + timedelta(microseconds=epch // 10)


_ClassT = TypeVar("_ClassT", bound=type)


def _keep_slots_pickle_state(cls: _ClassT) -> _ClassT:
    """
    Frozen dataclasses pickle their fields as a list; keep the (None, {field: value}) state of the
    former non-frozen classes so that pickles are exchangeable with older versions.
    """

    def getstate(self: Any) -> tuple[None, dict[str, Any]]:
        return None, {name: getattr(self, name) for name in self.__dataclass_fields__}

    def setstate(self: Any, state: tuple[None, dict[str, Any]]) -> None:
        for name, value in state[1].items():
            object.__setattr__(self, name, value)

    setattr(cls, "__getstate__", getstate)
    setattr(cls, "__setstate__", setstate)
    return cls


class ValueRank(IntEnum):
    """
    Defines dimensions of a variable.
    This enum does not support all cases since ValueRank support any n>0
    but since it is an IntEnum it can be replaced by a normal int
    """

    ScalarOrOneDimension = -3
    Any = -2
    Scalar = -1
    OneOrMoreDimensions = 0
    OneDimension = 1
    # the next names are not in spec but so common we express them here
    TwoDimensions = 2
    ThreeDimensions = 3
    FourDimensions = 4


class _MaskEnum(IntEnum):
    @classmethod
    def parse_bitfield(cls, the_int: int) -> set[Self]:
        """Take an integer and interpret it as a set of enum values."""
        if not isinstance(the_int, int):
            raise ValueError(f"Argument should be an int, we received {the_int} fo type {type(the_int)}")
        return {cls(b) for b in cls._bits(the_int) if b in cls._value2member_map_}

    @classmethod
    def to_bitfield(cls, collection: Iterable[Self]) -> int:
        """Takes some enum values and creates an integer from them."""
        # make sure all elements are of the correct type (use itertools.tee in case we get passed an
        # iterator)
        iter1, iter2 = itertools.tee(iter(collection))
        if not all(isinstance(x, cls) for x in iter1):
            raise TypeError(f"All elements have to be of type {cls}")
        bitfield = 0
        for x in iter2:
            bitfield |= x.mask
        return bitfield

    @property
    def mask(self) -> int:
        return 1 << self.value

    @staticmethod
    def _bits(n: int) -> Iterator[int]:
        """Iterate over the bits in n.

        e.g. bits(44) yields at 2, 3, 5
        """
        if not n >= 0:  # avoid infinite recursion
            raise ValueError()
        pos = 0
        while n:
            if n & 0x1:
                yield pos
            n //= 2
            pos += 1


class AccessLevel(_MaskEnum):
    """
    Bit index to indicate what the access level is.

    Spec Part 3, appears multiple times, e.g. paragraph 5.6.2 Variable NodeClass
    """

    CurrentRead = 0
    CurrentWrite = 1
    HistoryRead = 2
    HistoryWrite = 3
    SemanticChange = 4
    StatusWrite = 5
    TimestampWrite = 6


class WriteMask(_MaskEnum):
    """
    Bit index to indicate which attribute of a node is writable

    Spec Part 3, Paragraph 5.2.7 WriteMask
    """

    AccessLevel = 0
    ArrayDimensions = 1
    BrowseName = 2
    ContainsNoLoops = 3
    DataType = 4
    Description = 5
    DisplayName = 6
    EventNotifier = 7
    Executable = 8
    Historizing = 9
    InverseName = 10
    IsAbstract = 11
    MinimumSamplingInterval = 12
    NodeClass = 13
    NodeId = 14
    Symmetric = 15
    UserAccessLevel = 16
    UserExecutable = 17
    UserWriteMask = 18
    ValueRank = 19
    WriteMask = 20
    ValueForVariableType = 21


class EventNotifier(_MaskEnum):
    """
    Bit index to indicate how a node can be used for events.

    Spec Part 3, appears multiple times, e.g. Paragraph 5.4 View NodeClass
    """

    SubscribeToEvents = 0
    # Reserved        = 1
    HistoryRead = 2
    HistoryWrite = 3


_STATUS_CODE_VALUES = {
    name: value for name, value in vars(status_codes.StatusCodes).items() if not name.startswith("_")
}


@_keep_slots_pickle_state
@dataclass(slots=True, frozen=True, init=False)
class StatusCode(status_codes.StatusCodeConstants):
    """
    :ivar value:
    :vartype value: int
    :ivar name():
    :vartype name: string
    :ivar doc():
    :vartype doc: string
    """

    value: "ua.UInt32" = status_codes.StatusCodes.Good

    def __init__(self, value: "ua.UInt32 | str" = status_codes.StatusCodes.Good) -> None:
        if isinstance(value, str):
            value = getattr(status_codes.StatusCodes, value)
        _set_status_code_value(self, value)

    @classmethod
    def from_name(cls, name: str) -> StatusCode:
        if name not in _STATUS_CODE_VALUES:
            raise ValueError(f"Unknown StatusCode name: {name}")
        return getattr(cls, name)

    def check(self) -> None:
        """
        Raises an exception if the status code is anything else than 0 (good).
        """
        if not self.is_good():
            raise UaStatusCodeError(self.value)

    def is_good(self) -> bool:
        """
        return True if status is Good (00).
        """
        mask = 3 << 30
        if mask & self.value == 0x00000000:
            return True
        return False

    def is_bad(self) -> bool:
        """
        https://reference.opcfoundation.org/v104/Core/docs/Part4/7.34.1/
        11   Reserved for future use. All Clients should treat a StatusCode with this severity as “Bad”.

        return True if status is Bad (10) or (11).
        """
        mask = 3 << 30
        if mask & self.value in (0x80000000, 0xC0000000):
            return True
        return False

    def is_uncertain(self) -> bool:
        """
        return True if status is Uncertain (01).
        """
        mask = 3 << 30
        if mask & self.value == 0x40000000:
            return True
        return False

    @property
    def name(self) -> str:
        name, _ = status_codes.get_name_and_doc(self.value)
        return name

    @property
    def doc(self) -> str:
        _, doc = status_codes.get_name_and_doc(self.value)
        return doc


_set_status_code_value = StatusCode.__dict__["value"].__set__

for _name, _value in _STATUS_CODE_VALUES.items():
    setattr(StatusCode, _name, StatusCode(_value))


class NodeIdType(IntEnum):
    TwoByte = 0
    FourByte = 1
    Numeric = 2
    String = 3
    Guid = 4
    ByteString = 5


_TWO_BYTE, _FOUR_BYTE, _NUMERIC, _STRING, _GUID, _BYTESTRING = NodeIdType


_ParsedNodeIdString = tuple[int | str | uuid.UUID | bytes, int, "NodeIdType | None", str | None, int | None]


def _parse_nodeid_string(string: str) -> _ParsedNodeIdString:
    try:
        return _split_nodeid_string(string)
    except ValueError as ex:
        raise UaStringParsingError(f"Error parsing string {string}", ex) from ex


def _split_nodeid_string(string: str) -> _ParsedNodeIdString:
    elements = string.split(";")
    identifier: int | str | uuid.UUID | bytes | None = None
    namespace = 0
    ntype: NodeIdType | None = None
    srv: int | None = None
    nsu: str | None = None
    while elements:
        el = elements.pop(0)  # consume exactly one part of the node name, left-to-right
        if not el:
            continue
        k, v = el.split("=", 1)
        k = k.strip()
        if k == "ns":
            namespace = int(v.strip())
        elif k == "i":
            ntype = NodeIdType.Numeric
            identifier = int(v.strip())
        elif k == "s":
            ntype = NodeIdType.String
            # As per https://reference.opcfoundation.org/Core/Part3/v105/docs/8.2.4 and https://reference.opcfoundation.org/Core/Part3/v104/docs/8.2.4,
            # strings may contain arbitrary non-control unicode characters, even semicolons and equals.
            # We must now consume the whole rest of the identifier.
            identifier = String(";".join((v, *elements)))
            elements = []  # consume everything immediately
        elif k == "g":
            ntype = NodeIdType.Guid
            identifier = uuid.UUID(f"urn:uuid:{v}")
        elif k == "b":
            ntype = NodeIdType.ByteString
            if v[0:2] == "0x":
                # our custom handling, normaly all bytestring nodes are base64
                identifier = bytes.fromhex(v[2:])
            else:
                try:
                    # this should be the default case base64
                    identifier = b64decode(v.encode("ascii"))
                except (binascii.Error, ValueError):
                    # fallback for backwards compatiblity just use the bytestring
                    identifier = v.encode("ascii")
        elif k in ("svr", "srv"):
            srv = int(v.strip())
        elif k == "nsu":
            nsu = unquote(v)
    if identifier is None:
        raise UaStringParsingError(f"Could not find identifier in string: {string}")
    return identifier, namespace, ntype, nsu, srv


def _bytestring_identifier(identifier: int | str | uuid.UUID | bytes) -> bytes:
    if isinstance(identifier, str):
        return identifier.encode("utf-8")
    if isinstance(identifier, bytes):
        return identifier
    raise UaError(f"ByteString NodeId has an identifier of type {type(identifier)}")


@_keep_slots_pickle_state
@dataclass(eq=False, order=False, slots=True, frozen=True, init=False)
class NodeId:
    """
    NodeId Object

    Args:
        identifier: The identifier might be an int, a string, bytes or a Guid
        namespaceidx(int): The index of the namespace
        nodeidtype(NodeIdType): The type of the nodeid if it cannot be guessed, or you want something
        special like twobyte nodeid or fourbytenodeid


    :ivar Identifier:
    :vartype Identifier: NodeId
    :ivar NamespaceIndex:
    :vartype NamespaceIndex: Int
    :ivar NamespaceUri:
    :vartype NamespaceUri: String
    :ivar ServerIndex:
    :vartype ServerIndex: Int
    """

    Identifier: "ua.Int32 | ua.String | ua.Guid | ua.ByteString" = 0
    NamespaceIndex: "ua.Int16" = 0
    NodeIdType: "ua.NodeIdType" = _TWO_BYTE

    def __init__(
        self,
        Identifier: "ua.Int32 | ua.String | ua.Guid | ua.ByteString" = 0,
        NamespaceIndex: "ua.Int16" = 0,
        NodeIdType: "ua.NodeIdType | None" = None,
    ) -> None:
        _set_identifier(self, Identifier)
        _set_namespace_index(self, NamespaceIndex)
        if NodeIdType is not None:
            _set_node_id_type(self, NodeIdType)
            self.check_identifier_type_compatibility()
        elif isinstance(Identifier, int):
            if Identifier <= 255 and NamespaceIndex == 0:
                _set_node_id_type(self, _TWO_BYTE)
            elif Identifier <= 65535 and NamespaceIndex <= 255:
                _set_node_id_type(self, _FOUR_BYTE)
            else:
                _set_node_id_type(self, _NUMERIC)
        elif isinstance(Identifier, str):
            _set_node_id_type(self, _STRING)
        elif isinstance(Identifier, bytes):
            _set_node_id_type(self, _BYTESTRING)
        elif isinstance(Identifier, uuid.UUID):
            _set_node_id_type(self, _GUID)
        else:
            raise UaError("NodeId: Could not guess type of NodeId, set NodeIdType")

    def check_identifier_type_compatibility(self) -> None:
        """
        Check whether the given identifier can be interpreted as the given node identifier type.
        """
        valid_type_combinations = [
            (int, [NodeIdType.Numeric, NodeIdType.TwoByte, NodeIdType.FourByte]),
            (str, [NodeIdType.String, NodeIdType.ByteString]),
            (bytes, [NodeIdType.ByteString, NodeIdType.TwoByte, NodeIdType.FourByte]),
            (uuid.UUID, [NodeIdType.Guid]),
        ]
        for identifier, valid_node_types in valid_type_combinations:
            if isinstance(self.Identifier, identifier) and self.NodeIdType in valid_node_types:
                return
        raise UaError(
            f"NodeId of type {self.NodeIdType.name} has an incompatible identifier {self.Identifier!r} of type {type(self.Identifier)}"
        )

    def __eq__(self, node: object) -> bool:
        return (
            isinstance(node, NodeId)
            and self.NamespaceIndex == node.NamespaceIndex
            and self.Identifier == node.Identifier
        )

    def __ne__(self, other: object) -> bool:
        return not self.__eq__(other)

    def __hash__(self) -> int:
        return hash((self.NamespaceIndex, self.Identifier))

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, NodeId):
            raise AttributeError("Can only compare to NodeId")
        return (self.NodeIdType, self.NamespaceIndex, self.Identifier) < (
            other.NodeIdType,
            other.NamespaceIndex,
            other.Identifier,
        )

    def is_null(self) -> bool:
        if self.NamespaceIndex != 0:
            return False
        return self.has_null_identifier()

    def has_null_identifier(self) -> bool:
        if not self.Identifier:
            return True
        if self.NodeIdType is NodeIdType.Guid:
            if not isinstance(self.Identifier, uuid.UUID):
                raise ValueError(f"Expected Guid, got {type(self.Identifier)}")
            return self.Identifier.int == 0
        return False

    @classmethod
    def numeric(cls, identifier: int, ns: int = 0) -> Self:
        if not isinstance(identifier, int):
            raise UaError(f"NodeId.numeric needs an int identifier, got {identifier!r}")
        return cls(identifier, ns)

    @classmethod
    def string(cls, identifier: str, ns: int = 0) -> Self:
        return cls(identifier, ns, NodeIdType.String)

    @classmethod
    def guid(cls, identifier: uuid.UUID, ns: int = 0) -> Self:
        return cls(identifier, ns, NodeIdType.Guid)

    @classmethod
    def bytestring(cls, identifier: bytes, ns: int = 0) -> Self:
        return cls(identifier, ns, NodeIdType.ByteString)

    @classmethod
    def null(cls) -> Self:
        return cls()

    @staticmethod
    def from_string(string: str) -> NodeId:
        identifier, namespace, ntype, nsu, srv = _parse_nodeid_string(string)
        if nsu is not None or srv is not None:
            raise UaStringParsingError(f"{string} is an ExpandedNodeId, use ExpandedNodeId.from_string")
        return NodeId(identifier, namespace, ntype)

    def to_string(self) -> str:
        string = []
        if self.NamespaceIndex != 0:
            string.append(f"ns={self.NamespaceIndex}")
        identifier = self.Identifier
        ntype = None
        if self.NodeIdType == NodeIdType.Numeric:
            ntype = "i"
        elif self.NodeIdType == NodeIdType.String:
            ntype = "s"
        elif self.NodeIdType == NodeIdType.TwoByte:
            ntype = "i"
        elif self.NodeIdType == NodeIdType.FourByte:
            ntype = "i"
        elif self.NodeIdType == NodeIdType.Guid:
            ntype = "g"
        elif self.NodeIdType == NodeIdType.ByteString:
            ntype = "b"
            identifier = b64encode(_bytestring_identifier(identifier)).decode("ascii")
        string.append(f"{ntype}={identifier!s}")
        return ";".join(string)

    def to_binary(self) -> bytes | bytearray:
        from asyncua.ua.ua_binary import nodeid_to_binary

        return nodeid_to_binary(self)


_set_identifier = NodeId.__dict__["Identifier"].__set__
_set_namespace_index = NodeId.__dict__["NamespaceIndex"].__set__
_set_node_id_type = NodeId.__dict__["NodeIdType"].__set__


@_keep_slots_pickle_state
@dataclass(eq=False, order=False, slots=True, frozen=True)
class TwoByteNodeId(NodeId):
    def __post_init__(self) -> None:
        object.__setattr__(self, "NodeIdType", NodeIdType.TwoByte)
        if not isinstance(self.Identifier, int):
            raise ValueError(f"{self.__class__.__name__} Identifier must be int")
        if self.Identifier > 255:
            raise ValueError(f"{self.__class__.__name__} cannot have identifier > 255")
        if self.NamespaceIndex != 0:
            raise ValueError(f"{self.__class__.__name__}  cannot have NamespaceIndex != 0")


@_keep_slots_pickle_state
@dataclass(eq=False, order=False, slots=True, frozen=True)
class FourByteNodeId(NodeId):
    def __post_init__(self) -> None:
        object.__setattr__(self, "NodeIdType", NodeIdType.FourByte)
        if not isinstance(self.Identifier, int):
            raise ValueError(f"{self.__class__.__name__} Identifier must be int")
        if self.Identifier > 65535:
            raise ValueError(f"{self.__class__.__name__} cannot have identifier > 65535")
        if self.NamespaceIndex > 255:
            raise ValueError(f"{self.__class__.__name__} cannot have NamespaceIndex != 0")


@_keep_slots_pickle_state
@dataclass(eq=False, order=False, slots=True, frozen=True)
class NumericNodeId(NodeId):
    def __post_init__(self) -> None:
        object.__setattr__(self, "NodeIdType", NodeIdType.Numeric)
        if not isinstance(self.Identifier, int):
            raise ValueError(f"{self.__class__.__name__} Identifier must be int")


@_keep_slots_pickle_state
@dataclass(eq=False, order=False, slots=True, frozen=True)
class ByteStringNodeId(NodeId):
    def __post_init__(self) -> None:
        object.__setattr__(self, "NodeIdType", NodeIdType.ByteString)
        if not isinstance(self.Identifier, bytes):
            raise ValueError(f"{self.__class__.__name__} Identifier must be bytes")


@_keep_slots_pickle_state
@dataclass(eq=False, order=False, slots=True, frozen=True)
class GuidNodeId(NodeId):
    def __post_init__(self) -> None:
        object.__setattr__(self, "NodeIdType", NodeIdType.Guid)
        if not isinstance(self.Identifier, uuid.UUID):
            raise ValueError(f"{self.__class__.__name__} Identifier must be uuid")


@_keep_slots_pickle_state
@dataclass(eq=False, order=False, slots=True, frozen=True)
class StringNodeId(NodeId):
    def __post_init__(self) -> None:
        object.__setattr__(self, "NodeIdType", NodeIdType.String)
        if not isinstance(self.Identifier, str):
            raise ValueError(f"{self.__class__.__name__} Identifier must be string")


@_keep_slots_pickle_state
@dataclass(eq=False, order=False, slots=True, frozen=True, init=False)
class ExpandedNodeId(NodeId):
    NamespaceUri: String | None = field(default=None, compare=True)
    ServerIndex: Int32 = field(default=0, compare=True)

    def __init__(
        self,
        Identifier: "ua.Int32 | ua.String | ua.Guid | ua.ByteString" = 0,
        NamespaceIndex: "ua.Int16" = 0,
        NodeIdType: "ua.NodeIdType | None" = None,
        NamespaceUri: String | None = None,
        ServerIndex: Int32 = 0,
    ) -> None:
        NodeId.__init__(self, Identifier, NamespaceIndex, NodeIdType)
        _set_namespace_uri(self, NamespaceUri)
        _set_server_index(self, ServerIndex)

    @staticmethod
    def from_string(string: str) -> ExpandedNodeId:
        identifier, namespace, ntype, nsu, srv = _parse_nodeid_string(string)
        return ExpandedNodeId(identifier, namespace, ntype, NamespaceUri=nsu, ServerIndex=srv or 0)

    def to_string(self) -> str:
        string = []
        if self.ServerIndex:
            string.append(f"svr={self.ServerIndex}")
        if self.NamespaceUri:
            string.append(f"nsu={self.NamespaceUri.replace('%', '%25').replace(';', '%3B')}")
        string.append(NodeId.to_string(self))
        return ";".join(string)


_set_namespace_uri = ExpandedNodeId.__dict__["NamespaceUri"].__set__
_set_server_index = ExpandedNodeId.__dict__["ServerIndex"].__set__

if TYPE_CHECKING:
    ExpandedNodeIdField: TypeAlias = NodeId | ExpandedNodeId
else:
    ExpandedNodeIdField = ExpandedNodeId


@dataclass(init=False, order=True, slots=True)
class QualifiedName:
    """
    A string qualified with a namespace index.
    """

    NamespaceIndex: "ua.Int16" = 0
    Name: "ua.String" = ""

    def __init__(self, Name: str | None = None, NamespaceIndex: int = 0) -> None:
        object.__setattr__(self, "Name", Name)
        object.__setattr__(self, "NamespaceIndex", NamespaceIndex)
        if isinstance(self.NamespaceIndex, str) and isinstance(self.Name, int):
            # originally the order or argument was inversed, try to support it
            _logger.warning("QualifiedName are str, int, while int, str is expected, switching")
            object.__setattr__(self, "Name", NamespaceIndex)
            object.__setattr__(self, "NamespaceIndex", Name)

        if not isinstance(self.NamespaceIndex, int) or not isinstance(self.Name, (str, type(None))):
            raise ValueError(f"QualifiedName constructor args have wrong types, {self}")

    def to_string(self) -> str:
        return f"{self.NamespaceIndex}:{self.Name}"

    @staticmethod
    def from_string(string: str, default_idx: int = 0) -> QualifiedName:
        if ":" in string:
            try:
                idx_text, name = string.split(":", 1)
                idx = int(idx_text)
            except (TypeError, ValueError) as ex:
                raise UaStringParsingError(f"Error parsing string {string}", ex) from ex
        else:
            idx = default_idx
            name = string
        return QualifiedName(Name=name, NamespaceIndex=idx)


@dataclass(frozen=False)
class RelativePathElement:
    """
    https://reference.opcfoundation.org/v105/Core/docs/Part4/7.31

    :ivar ReferenceTypeId:
    :vartype ReferenceTypeId: NodeId
    :ivar IsInverse:
    :vartype IsInverse: Boolean
    :ivar IncludeSubtypes:
    :vartype IncludeSubtypes: Boolean
    :ivar TargetName:
    :vartype TargetName: QualifiedName
    """

    data_type = NodeId(537)

    ReferenceTypeId: "ua.NodeId" = field(default_factory=NodeId)
    IsInverse: "ua.Boolean" = True
    IncludeSubtypes: "ua.Boolean" = True
    TargetName: "ua.QualifiedName" = field(default_factory=QualifiedName)


@dataclass(frozen=False)
class RelativePath:
    """
    https://reference.opcfoundation.org/v105/Core/docs/Part4/7.31

    :ivar Elements:
    :vartype Elements: RelativePathElement
    """

    data_type = NodeId(540)

    Elements: "list[ua.RelativePathElement]" = field(default_factory=list)

    @staticmethod
    def from_string(string: str) -> RelativePath:
        from asyncua.ua.relative_path import RelativePathFormatter

        return RelativePathFormatter.parse(string).build()

    @staticmethod
    def from_browse_names(names: Sequence[QualifiedName]) -> RelativePath:
        """
        Build a path through the given browse names, following forward hierarchical references and their subtypes.
        """
        return RelativePath(
            Elements=[
                RelativePathElement(
                    ReferenceTypeId=NodeId(ObjectIds.HierarchicalReferences),
                    IsInverse=False,
                    IncludeSubtypes=True,
                    TargetName=name,
                )
                for name in names
            ]
        )

    def to_string(self) -> str:
        from asyncua.ua.relative_path import RelativePathFormatter

        # Note: RelativePathFormatter will raise ValueError if ReferenceType is non-standard.
        return RelativePathFormatter(self).to_string()


def _unquote_literal(literal: str) -> str:
    try:
        return str(ast.literal_eval(literal))
    except (SyntaxError, ValueError):
        return literal[1:-1]


@dataclass(init=False, slots=True)
class LocalizedText:
    """
    A string qualified with a namespace index.
    """

    Encoding: "ua.Byte" = field(default=0, repr=False, init=False, compare=False)
    Locale: "ua.String| None" = None
    Text: "ua.String | None" = None

    def __init__(self, Text: str | None = None, Locale: str | None = None) -> None:
        # need to write init method since args ar inverted in original implementation
        object.__setattr__(self, "Text", Text)
        object.__setattr__(self, "Locale", Locale)
        object.__setattr__(self, "Encoding", 0)

        if self.Text is not None:
            if not isinstance(self.Text, str):
                raise ValueError(
                    f'A LocalizedText object takes a string as argument "Text" not a {type(self.Text)}, {self.Text}'
                )

        if self.Locale is not None:
            if not isinstance(self.Locale, str):
                raise ValueError(
                    f'A LocalizedText object takes a string as argument "Locale",'
                    f" not a {type(self.Locale)}, {self.Locale}"
                )

    def to_string(self) -> str:
        return self.__str__()

    @staticmethod
    def from_string(string: str) -> LocalizedText:
        m = re.match(r"""^LocalizedText\(Locale=(None|'.*'|".*"), Text=(None|'.*'|".*")\)$""", string)
        if m:
            locale, text = m.groups()
            locale = None if locale.strip("'\"") == "None" else _unquote_literal(locale)
            text = None if text == "None" else _unquote_literal(text)
            return LocalizedText(Text=text, Locale=locale)
        return LocalizedText(string)


@dataclass(frozen=True)
class ExtensionObject:
    """
    Any UA object packed as an ExtensionObject

    :ivar TypeId:
    :vartype TypeId: NodeId
    :ivar Body:
    :vartype Body: bytes
    """

    TypeId: "ua.NodeId" = field(default_factory=NodeId)
    Encoding: "ua.Byte" = field(default=0, repr=False, init=False, compare=False)
    Body: "ua.ByteString | None" = None

    def __bool__(self) -> bool:
        return self.Body is not None


if TYPE_CHECKING:
    ExtensionObjectField: TypeAlias = _FieldT | ExtensionObject
    AnyExtensionObjectField: TypeAlias = Any
else:

    class ExtensionObjectField:
        def __class_getitem__(cls, item: Any) -> Any:
            return ExtensionObject

    AnyExtensionObjectField = ExtensionObject


class VariantType(IntEnum):
    """
    The possible types of a variant.

    :ivar Null:
    :ivar Boolean:
    :ivar SByte:
    :ivar Byte:
    :ivar Int16:
    :ivar UInt16:
    :ivar Int32:
    :ivar UInt32:
    :ivar Int64:
    :ivar UInt64:
    :ivar Float:
    :ivar Double:
    :ivar String:
    :ivar DateTime:
    :ivar Guid:
    :ivar ByteString:
    :ivar XmlElement:
    :ivar NodeId:
    :ivar ExpandedNodeId:
    :ivar StatusCode:
    :ivar QualifiedName:
    :ivar LocalizedText:
    :ivar ExtensionObject:
    :ivar DataValue:
    :ivar Variant:
    :ivar DiagnosticInfo:
    """

    Null = 0
    Boolean = 1
    SByte = 2
    Byte = 3
    Int16 = 4
    UInt16 = 5
    Int32 = 6
    UInt32 = 7
    Int64 = 8
    UInt64 = 9
    Float = 10
    Double = 11
    String = 12
    DateTime = 13
    Guid = 14
    ByteString = 15
    XmlElement = 16
    NodeId = 17
    ExpandedNodeId = 18
    StatusCode = 19
    QualifiedName = 20
    LocalizedText = 21
    ExtensionObject = 22
    DataValue = 23
    Variant = 24
    DiagnosticInfo = 25


class VariantTypeCustom:
    """
    Looks like sometime we get variant with other values than those
    defined in VariantType.
    FIXME: We should not need this class, as far as I understand the spec
    variants can only be of VariantType
    """

    def __init__(self, val: int) -> None:
        self.name = "Custom"
        self.value = val
        if self.value > 0b00111111:
            raise UaError(f"Cannot create VariantType. VariantType must be {0b111111} > x > {25}, received {val}")

    def __str__(self) -> str:
        return f"VariantType.Custom:{self.value}"

    __repr__ = __str__

    def __eq__(self, other: object) -> bool:
        return isinstance(other, type(self)) and self.value == other.value

    def __hash__(self) -> int:
        return self.value.__hash__()


def _checked_variant_type(value: Any, vtype: "VariantType | None") -> "VariantType":
    if isinstance(vtype, (VariantType, VariantTypeCustom)):
        return vtype
    if vtype is not None or value is not None:
        raise UaError(f"Variant needs a VariantType, got {vtype!r}; use Variant.from_python to guess it")
    return VariantType.Null


@dataclass(slots=True, init=False)
class Variant:
    """
    Create an OPC-UA Variant object.
    if no argument a Null Variant is created.
    A value needs its VariantType; Variant.from_python guesses it from the python type.

    :ivar Value:
    :vartype Value: Any supported type
    :ivar VariantType:
    :vartype VariantType: VariantType
    :ivar Dimensions:
    :vartype Dimensions: The length of each dimension. Make the variant a Matrix
    :ivar is_array:
    :vartype is_array: If the variant is an array. Always True if Dimension is specified
    """

    Value: Any = None
    VariantType: "ua.VariantType" = VariantType.Null
    Dimensions: "list[ua.Int32] | None" = None
    is_array: bool | None = None

    def __init__(
        self,
        Value: Any = None,
        VariantType: "ua.VariantType | None" = None,
        Dimensions: "list[ua.Int32] | None" = None,
        is_array: bool | None = None,
    ) -> None:
        self.Value = Value
        self.VariantType = _checked_variant_type(Value, VariantType)
        self.Dimensions = Dimensions
        if is_array is None:
            is_array = isinstance(Value, (list, tuple)) or bool(Dimensions)
        self.is_array = is_array
        self._check_null_value()
        if Dimensions is None and isinstance(Value, (list, tuple)):
            dims = get_shape(Value)
            if len(dims) > 1:
                _check_rectangular(Value)
                self.Dimensions = dims

    def _check_null_value(self) -> None:
        if self.Value is None and not self.is_array:
            # only some types of Variants can be NULL when not in an array
            if self.VariantType == VariantType.NodeId:
                # why do we rewrite this case and not the others?
                object.__setattr__(self, "Value", NodeId(0, 0))
            elif self.VariantType not in (
                VariantType.Null,
                VariantType.String,
                VariantType.DateTime,
                VariantType.ExtensionObject,
                VariantType.ByteString,
            ):
                raise UaError(f"Non array Variant of type {self.VariantType} cannot have value None")

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Variant) and self.VariantType == other.VariantType and self.Value == other.Value:
            return True
        return False

    def __ne__(self, other: object) -> bool:
        return not self.__eq__(other)

    def to_python(self) -> Any:
        return self.Value

    @classmethod
    def boolean(cls, value: bool) -> Self:
        return cls(value, VariantType.Boolean)

    @classmethod
    def sbyte(cls, value: int) -> Self:
        return cls(value, VariantType.SByte)

    @classmethod
    def byte(cls, value: int) -> Self:
        return cls(value, VariantType.Byte)

    @classmethod
    def int16(cls, value: int) -> Self:
        return cls(value, VariantType.Int16)

    @classmethod
    def uint16(cls, value: int) -> Self:
        return cls(value, VariantType.UInt16)

    @classmethod
    def int32(cls, value: int) -> Self:
        return cls(value, VariantType.Int32)

    @classmethod
    def uint32(cls, value: int) -> Self:
        return cls(value, VariantType.UInt32)

    @classmethod
    def int64(cls, value: int) -> Self:
        return cls(value, VariantType.Int64)

    @classmethod
    def uint64(cls, value: int) -> Self:
        return cls(value, VariantType.UInt64)

    @classmethod
    def float32(cls, value: float) -> Self:
        return cls(value, VariantType.Float)

    @classmethod
    def double(cls, value: float) -> Self:
        return cls(value, VariantType.Double)

    @classmethod
    def string(cls, value: str) -> Self:
        return cls(value, VariantType.String)

    @classmethod
    def date_time(cls, value: datetime) -> Self:
        return cls(value, VariantType.DateTime)

    @classmethod
    def guid(cls, value: uuid.UUID) -> Self:
        return cls(value, VariantType.Guid)

    @classmethod
    def bytestring(cls, value: bytes) -> Self:
        return cls(value, VariantType.ByteString)

    @classmethod
    def xml_element(cls, value: ua.XmlElement) -> Self:
        return cls(value, VariantType.XmlElement)

    @classmethod
    def nodeid(cls, value: NodeId) -> Self:
        return cls(value, VariantType.NodeId)

    @classmethod
    def expanded_nodeid(cls, value: ExpandedNodeId) -> Self:
        return cls(value, VariantType.ExpandedNodeId)

    @classmethod
    def status_code(cls, value: StatusCode) -> Self:
        return cls(value, VariantType.StatusCode)

    @classmethod
    def qualified_name(cls, value: QualifiedName) -> Self:
        return cls(value, VariantType.QualifiedName)

    @classmethod
    def localized_text(cls, value: LocalizedText) -> Self:
        return cls(value, VariantType.LocalizedText)

    @classmethod
    def extension_object(cls, value: Any) -> Self:
        return cls(value, VariantType.ExtensionObject)

    @classmethod
    def data_value(cls, value: DataValue) -> Self:
        return cls(value, VariantType.DataValue)

    @classmethod
    def null(cls) -> Self:
        return cls(None, VariantType.Null)

    @classmethod
    def from_python(cls, value: Any, varianttype: "ua.VariantType | None" = None) -> Self:
        """
        Create a Variant from a python value, guessing the VariantType when it is not given.
        """
        if isinstance(value, Variant):
            raise UaError("value is already a Variant")
        if varianttype is None:
            if isinstance(value, DataValue):
                raise UaError("value is a DataValue, not a python value")
            varianttype = cls._guess_type(value)
        return cls(value, varianttype)

    @classmethod
    def array(
        cls, varianttype: "ua.VariantType", values: Sequence[Any], dimensions: "list[ua.Int32] | None" = None
    ) -> Self:
        return cls(list(values), varianttype, dimensions, is_array=True)

    @staticmethod
    def _guess_type(val: Any) -> "ua.VariantType":
        error_val = None
        if isinstance(val, (list, tuple)):
            error_val = val
        while isinstance(val, (list, tuple)):
            if len(val) == 0:
                raise UaError(f"could not guess UA type of variable {error_val}")
            val = val[0]
        # now check if this is one our buildin types
        type_name = type(val).__name__
        if hasattr(VariantType, type_name):
            return VariantType[type_name]
        # nope so guess the type
        if val is None:
            return VariantType.Null
        if isinstance(val, bool):
            return VariantType.Boolean
        if isinstance(val, float):
            return VariantType.Double
        if isinstance(val, IntEnum):
            return VariantType.Int32
        if isinstance(val, int):
            return VariantType.Int64
        if isinstance(val, str):
            return VariantType.String
        if isinstance(val, bytes):
            return VariantType.ByteString
        if isinstance(val, datetime):
            return VariantType.DateTime
        if isinstance(val, uuid.UUID):
            return VariantType.Guid
        if isinstance(val, ExpandedNodeId):
            return VariantType.ExpandedNodeId
        if isinstance(val, NodeId):
            return VariantType.NodeId
        if isinstance(val, object):
            try:
                return getattr(VariantType, val.__class__.__name__)
            except AttributeError:
                return VariantType.ExtensionObject
        raise UaError(f"Could not guess UA type of {val} with type {type(val)}, specify UA type")


def _check_rectangular(value: Any) -> None:
    if not isinstance(value, (list, tuple)):
        return
    nested = [isinstance(item, (list, tuple)) for item in value]
    if not any(nested):
        return
    if not all(nested) or len({len(item) for item in value}) != 1:
        raise UaError(f"Variant array value is not rectangular: {value!r}")
    for item in value:
        _check_rectangular(item)


def flatten_and_get_shape(mylist: list[Any]) -> tuple[list[Any], list[int]]:
    dims = [len(mylist)]
    while isinstance(mylist[0], (list, tuple)):
        dims.append(len(mylist[0]))
        mylist = [item for sublist in mylist for item in sublist]
        if len(mylist) == 0:
            break
    return mylist, dims


def flatten(mylist: list[Any] | None) -> list[Any] | None:
    if mylist is None:
        return None
    if len(mylist) == 0:
        return mylist
    while isinstance(mylist[0], (list, tuple)):
        mylist = [item for sublist in mylist for item in sublist]
        if len(mylist) == 0:
            break
    return mylist


def get_shape(mylist: Any) -> list[int]:
    dims: list[int] = []
    while isinstance(mylist, (list, tuple)):
        dims.append(len(mylist))
        if len(mylist) == 0:
            break
        mylist = mylist[0]
    return dims


# For completeness, these datatypes are abstract!
# If they are used in structs, abstract types are either Variant or ExtensionObjects.
# If they only contain basic types (int16, float, double..) they are Variants
Number = Variant
UInteger = Variant
Integer = Variant


@dataclass(slots=True)
class DataValue:
    """
    A value with an associated timestamp, and quality.
    Automatically generated from xml , copied and modified here to fix errors in xml spec

    :ivar Value:
    :vartype Value: Variant
    :ivar StatusCode:
    :vartype StatusCode: StatusCode
    :ivar SourceTimestamp:
    :vartype SourceTimestamp: datetime
    :ivar SourcePicoSeconds:
    :vartype SourcePicoseconds: int
    :ivar ServerTimestamp:
    :vartype ServerTimestamp: datetime
    :ivar ServerPicoseconds:
    :vartype ServerPicoseconds: int
    """

    data_type = NodeId(Int32(ObjectIds.DataValue))

    Encoding: "ua.Byte" = field(default=0, repr=False, init=False, compare=False)
    Value: "ua.Variant | None" = None
    StatusCode: "ua.StatusCode | None" = field(default_factory=StatusCode)
    SourceTimestamp: "ua.DateTime | None" = None
    ServerTimestamp: "ua.DateTime | None" = None
    SourcePicoseconds: "ua.UInt16 | None" = None
    ServerPicoseconds: "ua.UInt16 | None" = None

    def __post_init__(
        self,
    ) -> None:
        if self.Value is None:
            object.__setattr__(self, "Value", Variant())
        elif not isinstance(self.Value, Variant):
            raise UaError("DataValue needs a Variant, use DataValue.from_python for a python value")

    def to_python(self) -> Any:
        return None if self.Value is None else self.Value.Value

    @classmethod
    def from_python(
        cls,
        value: Any,
        varianttype: "ua.VariantType | None" = None,
        source_timestamp: datetime | None = None,
    ) -> Self:
        """
        Create a DataValue from a python value, guessing the VariantType when it is not given.
        """
        return cls(Variant.from_python(value, varianttype), SourceTimestamp=source_timestamp)


@dataclass(slots=True)
class DiagnosticInfo:
    """
    A recursive structure containing diagnostic information associated with a status code.

    :ivar Encoding:
    :vartype Encoding: Byte
    :ivar SymbolicId:
    :vartype SymbolicId: Int32
    :ivar NamespaceURI:
    :vartype NamespaceURI: Int32
    :ivar Locale:
    :vartype Locale: Int32
    :ivar LocalizedText:
    :vartype LocalizedText: Int32
    :vartype LocalizedText: Int32
    :ivar AdditionalInfo:
    :vartype AdditionalInfo: String
    :ivar InnerStatusCode:
    :vartype InnerStatusCode: StatusCode
    :ivar InnerDiagnosticInfo:
    :vartype InnerDiagnosticInfo: DiagnosticInfo
    """

    data_type = NodeId(25)

    Encoding: "ua.Byte" = field(default=0, repr=False, init=False, compare=False)
    SymbolicId: "ua.Int32 | None" = None
    NamespaceURI: "ua.Int32 | None" = None
    Locale: "ua.Int32 | None" = None
    LocalizedText: "ua.Int32 | None" = None
    AdditionalInfo: "ua.String | None" = None
    InnerStatusCode: "ua.StatusCode | None" = None
    InnerDiagnosticInfo: "ua.DiagnosticInfo | None" = None


def datatype_to_varianttype(int_type: int | NodeId) -> VariantType | VariantTypeCustom:
    """
    Takes a NodeId or int and return a VariantType
    This is only supported if int_type < 63 due to VariantType encoding
    At low level we do not have access to address space thus decoding is limited
    a better version of this method can be find in ua_utils.py
    """
    type_id = int_type.Identifier if isinstance(int_type, NodeId) else int_type
    if not isinstance(type_id, int):
        raise UaError(f"Expected int type for VariantType, got {type(type_id)}")

    if type_id <= 25:
        return VariantType(type_id)
    return VariantTypeCustom(type_id)


def get_default_value(vtype: VariantType) -> Any:
    """
    Given a variant type return default value for this type
    """
    if vtype == VariantType.Null:
        return None
    if vtype == VariantType.Boolean:
        return False
    if vtype in (VariantType.SByte, VariantType.Byte):
        return 0
    if vtype == VariantType.ByteString:
        return b""
    if 4 <= vtype.value <= 9:
        return 0
    if vtype in (VariantType.Float, VariantType.Double):
        return 0.0
    if vtype == VariantType.String:
        return None  # a string can be null
    if vtype == VariantType.DateTime:
        return datetime.now(UTC)
    if vtype == VariantType.Guid:
        return uuid.uuid4()
    if vtype == VariantType.XmlElement:
        return None  # Not sure if this is correct
    if vtype == VariantType.NodeId:
        return NodeId()
    if vtype == VariantType.ExpandedNodeId:
        return ExpandedNodeId()
    if vtype == VariantType.StatusCode:
        return StatusCode()
    if vtype == VariantType.QualifiedName:
        return QualifiedName()
    if vtype == VariantType.LocalizedText:
        return LocalizedText()
    if vtype == VariantType.ExtensionObject:
        return ExtensionObject()
    if vtype == VariantType.DataValue:
        return DataValue()
    if vtype == VariantType.Variant:
        return Variant()
    raise RuntimeError(f"function take a uatype as argument, got: {vtype}")


basetype_by_datatype: dict[NodeId, str] = {}
basetype_datatypes: dict[type, NodeId] = {}


def _set_ua_attribute(name: str, class_type: type, data_type: NodeId | None) -> None:
    import asyncua.ua as _ua

    existing = getattr(_ua, name, None)
    if existing is None:
        setattr(_ua, name, class_type)
        return
    if existing is class_type:
        return
    existing_dt = getattr(existing, "data_type", None)
    if existing_dt is not None and data_type is not None and existing_dt == data_type:
        return
    _logger.warning(
        "Browsename collision: ua.%s is already bound (data_type=%s); new class with data_type=%s "
        "is registered only in the NodeId-keyed lookup dicts. Use ua.get_type(node_id) or "
        "ua.extension_objects_by_datatype[node_id] to access it.",
        name,
        existing_dt,
        data_type,
    )


def _clear_type_caches() -> None:
    from asyncua.ua.ua_binary import clear_type_caches
    from asyncua.ua.ua_json import _FIELD_TYPES_CACHE

    clear_type_caches()
    _FIELD_TYPES_CACHE.clear()


# register of alias of basetypes
def register_basetype(name: str, nodeid: NodeId, class_type: type) -> None:
    """
    Register a new alias of basetypes for automatic decoding and make them available in ua module
    """
    _logger.info("registering new basetype alias: %s %s %s", name, nodeid, class_type)
    basetype_by_datatype[nodeid] = name
    basetype_datatypes[class_type] = nodeid
    _set_ua_attribute(name, class_type, None)


# register of custom enums (Those loaded with load_enums())
enums_by_datatype: dict[NodeId, type] = {}
enums_datatypes: weakref.WeakKeyDictionary[type, NodeId] = weakref.WeakKeyDictionary()


def register_enum(name: str, nodeid: NodeId, class_type: type) -> None:
    """
    Register a new enum for automatic decoding and make them available in ua module
    """
    _logger.info("registering new enum: %s %s", name, nodeid)
    if enums_by_datatype.get(nodeid, class_type) is not class_type:
        _clear_type_caches()
    enums_by_datatype[nodeid] = class_type
    enums_datatypes[class_type] = nodeid
    class_type.data_type = nodeid  # type: ignore[attr-defined]
    _set_ua_attribute(name, class_type, nodeid)


# These dictionaries are used to register extensions classes for automatic
# decoding and encoding
extension_objects_by_datatype: dict[NodeId, type] = {}
extension_objects_by_typeid: dict[NodeId, type] = {}
datatype_by_extension_object: weakref.WeakKeyDictionary[type, NodeId] = weakref.WeakKeyDictionary()
typeid_by_extension_objects: weakref.WeakKeyDictionary[type, NodeId] = weakref.WeakKeyDictionary()


def register_extension_object(
    name: str, encoding_nodeid: NodeId, class_type: type, datatype_nodeid: NodeId | None = None
) -> None:
    """
    Register a new extension object for automatic decoding and make them available in ua module
    """
    _logger.info(
        "registering new extension object: %s %s %s",
        name,
        encoding_nodeid,
        datatype_nodeid,
    )
    replaced = extension_objects_by_typeid.get(encoding_nodeid, class_type) is not class_type
    moved = typeid_by_extension_objects.get(class_type, encoding_nodeid) != encoding_nodeid
    if replaced or moved:
        _clear_type_caches()
    if datatype_nodeid:
        extension_objects_by_datatype[datatype_nodeid] = class_type
        datatype_by_extension_object[class_type] = datatype_nodeid
    extension_objects_by_typeid[encoding_nodeid] = class_type
    typeid_by_extension_objects[class_type] = encoding_nodeid
    _set_ua_attribute(name, class_type, datatype_nodeid)


def get_type(node_id: NodeId) -> type[Any]:
    """
    Resolve a DataType NodeId to its registered Python class.

    Checks struct, enum, and basetype registries. This is the authoritative lookup
    when browsenames collide across namespaces.
    """
    if node_id in extension_objects_by_datatype:
        return extension_objects_by_datatype[node_id]
    if node_id in enums_by_datatype:
        return enums_by_datatype[node_id]
    if node_id in basetype_by_datatype:
        import asyncua.ua as _ua

        return getattr(_ua, basetype_by_datatype[node_id])
    raise KeyError(f"No registered type for DataType {node_id}")


def get_extensionobject_class_type(typeid: NodeId) -> type | None:
    """
    Returns the registered class type for typid of an extension object
    """
    if typeid in extension_objects_by_typeid:
        return extension_objects_by_typeid[typeid]
    return None


class SecurityPolicyType(IntEnum):
    """
    The supported types of SecurityPolicy.

    "NoSecurity"
    "Basic128Rsa15_Sign"
    "Basic128Rsa15_SignAndEncrypt"
    "Basic256_Sign"
    "Basic256_SignAndEncrypt"
    "Basic256Sha256_Sign"
    "Basic256Sha256_SignAndEncrypt"
    "Aes128Sha256RsaOaep_Sign"
    "Aes128Sha256RsaOaep_SignAndEncrypt"
    "Aes256Sha256RsaPss_Sign"
    "Aes256Sha256RsaPss_SignAndEncrypt"
    """

    NoSecurity = 0
    Basic128Rsa15_Sign = 1
    Basic128Rsa15_SignAndEncrypt = 2
    Basic256_Sign = 3
    Basic256_SignAndEncrypt = 4
    Basic256Sha256_Sign = 5
    Basic256Sha256_SignAndEncrypt = 6
    Aes128Sha256RsaOaep_Sign = 7
    Aes128Sha256RsaOaep_SignAndEncrypt = 8
    Aes256Sha256RsaPss_Sign = 9
    Aes256Sha256RsaPss_SignAndEncrypt = 10
