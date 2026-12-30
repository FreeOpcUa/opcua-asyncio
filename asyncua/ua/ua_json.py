"""
OPC UA JSON data encoding (OPC 10000-6, 5.4 and Annex H)

Note: ua.Decimal (5.4.3) is not implemented - the type does not exist in asyncua and the
JSON mapping is defined as a string carrying arbitrary precision.
"""

from __future__ import annotations

import base64
import dataclasses
import math
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum, IntEnum, IntFlag
from typing import TYPE_CHECKING, Any, cast, get_args, get_origin

from . import uatypes
from .status_codes import StatusCodes
from .ua_binary import _reshape, get_safe_type_hints
from .uaerrors import UaError
from .uatypes import (
    DataValue,
    DiagnosticInfo,
    ExpandedNodeId,
    ExtensionObject,
    LocalizedText,
    NodeId,
    QualifiedName,
    StatusCode,
    Variant,
    VariantType,
)

if TYPE_CHECKING:
    from .uaprotocol_auto import FieldMetaData

MIN_DATETIME = datetime(1, 1, 1, tzinfo=UTC)

_SPECIAL_FLOATS = {"NaN": math.nan, "Infinity": math.inf, "-Infinity": -math.inf}
_ENUM_STRING = re.compile(r"^.*_(-?\d+)$")
_ISO_DATETIME = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$")
_INTEGER_TYPES = {
    VariantType.SByte,
    VariantType.Byte,
    VariantType.Int16,
    VariantType.UInt16,
    VariantType.Int32,
    VariantType.UInt32,
}
_STRING_INTEGER_TYPES = {VariantType.Int64, VariantType.UInt64}
_INTEGER_BUILT_IN_TYPES = {int(vt) for vt in _INTEGER_TYPES | _STRING_INTEGER_TYPES}

_PLAIN_STRUCTURE_TYPES: set[type] = {DiagnosticInfo}

_PLAIN_FIELD_SENTINELS: dict[str, Any] = {
    "SymbolicId": -1,
    "NamespaceURI": -1,
    "Locale": -1,
    "LocalizedText": -1,
    "InnerStatusCode": StatusCode(StatusCodes.Good),
}

_JSON_FIELD_KEYS: dict[str, str] = {"NamespaceURI": "NamespaceUri"}

_ABSTRACT_VARIANT_TYPES = {VariantType.ExtensionObject, VariantType.Variant, VariantType.DataValue}


class JsonEncoding(Enum):
    COMPACT = "compact"
    VERBOSE = "verbose"
    REVERSIBLE = "reversible"
    NON_REVERSIBLE = "non_reversible"


@dataclass(frozen=True)
class JsonContext:
    encoding: JsonEncoding = JsonEncoding.COMPACT
    raw_data: bool = False
    namespaces: tuple[str, ...] = ()

    @property
    def is_compact(self) -> bool:
        return self.encoding in (JsonEncoding.COMPACT, JsonEncoding.REVERSIBLE)

    @property
    def is_deprecated(self) -> bool:
        return self.encoding in (JsonEncoding.REVERSIBLE, JsonEncoding.NON_REVERSIBLE)

    @property
    def omit_type(self) -> bool:
        return self.raw_data and self.encoding is JsonEncoding.VERBOSE


def _builtin_classes() -> dict[type, VariantType]:
    classes: dict[type, VariantType] = {}
    for vt in VariantType:
        if vt is VariantType.Null:
            continue
        cls = getattr(uatypes, vt.name, None)
        if isinstance(cls, type):
            classes.setdefault(cls, vt)
    from . import uaprotocol_hand

    classes[uaprotocol_hand.XmlElement] = VariantType.XmlElement
    return classes


_BUILTIN_BY_CLASS = _builtin_classes()


_FIELD_TYPES_CACHE: dict[type[Any], dict[str, Any]] = {}


def _field_types(cls: type[Any]) -> dict[str, Any]:
    cached = _FIELD_TYPES_CACHE.get(cls)
    if cached is None:
        from .. import ua

        cached = get_safe_type_hints(cls, {"ua": ua})
        _FIELD_TYPES_CACHE[cls] = cached
    return cached


def _value_type(value_type: Any) -> Any:
    if uatypes.type_is_optional(value_type):
        value_type = uatypes.type_from_optional(value_type)
    if uatypes.type_allow_subclass(value_type):
        value_type = uatypes.type_from_allow_subtype(value_type)
    return value_type


def _allow_subtype_base(value_type: Any) -> Any | None:
    """Return the declared base class of an AllowSubtypes field type, or None."""
    inner = value_type
    if uatypes.type_is_optional(inner):
        inner = uatypes.type_from_optional(inner)
    if uatypes.type_allow_subclass(inner):
        return uatypes.type_from_allow_subtype(inner)
    return None


def _optional_structure_fields(cls: type[Any]) -> list[dataclasses.Field[Any]]:
    if cls in _PLAIN_STRUCTURE_TYPES:
        return []
    fields = dataclasses.fields(cls)
    if not any(fld.name == "Encoding" for fld in fields):
        return []
    types = _field_types(cls)
    return [fld for fld in fields if fld.name != "Encoding" and uatypes.type_is_optional(types[fld.name])]


def _union_fields(cls: type[Any]) -> list[str]:
    names = getattr(cls, "_union_fields", None)
    if names is not None:
        return list(names)
    return [name for name, value in vars(cls).items() if isinstance(value, property)]


def _default_for_type(value_type: Any) -> Any:
    cls = _value_type(value_type)
    if uatypes.type_is_list(cls):
        return []
    if _BUILTIN_BY_CLASS.get(cls) is VariantType.Boolean:
        return False
    if isinstance(cls, type) and issubclass(cls, datetime):
        return MIN_DATETIME
    if isinstance(cls, type) and issubclass(cls, uuid.UUID):
        return uuid.UUID(int=0)
    if isinstance(cls, type) and issubclass(cls, IntFlag):
        return cls(0)
    if isinstance(cls, type) and issubclass(cls, IntEnum):
        try:
            return cls(0)
        except ValueError:
            return 0
    try:
        return cls()
    except (TypeError, ValueError) as exc:
        raise UaError(f"Cannot determine default value for optional UA field type {cls}") from exc


def _empty_for_type(field_type: Any) -> Any:
    """JSON null on a mandatory structure field decodes to the empty value of the UA type."""
    vt = _BUILTIN_BY_CLASS.get(_value_type(field_type))
    if vt is VariantType.Variant:
        return Variant()
    if vt is VariantType.QualifiedName:
        return QualifiedName()
    if vt is VariantType.DataValue:
        return DataValue()
    if vt is VariantType.ExtensionObject:
        return ExtensionObject()
    return None


def _is_null_datetime(value: Any) -> bool:
    if not isinstance(value, datetime):
        return False
    if value.tzinfo is None:
        return value == datetime.min
    return value == MIN_DATETIME


def format_datetime(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    value = value.astimezone(UTC)
    text = value.strftime("%Y-%m-%dT%H:%M:%S")
    if value.microsecond:
        text += f".{value.microsecond:06d}".rstrip("0")
    return text + "Z"


def parse_datetime(text: str) -> datetime:
    match = _ISO_DATETIME.match(text)
    if match is None:
        raise UaError(f"Invalid DateTime: {text}")
    year, month, day, hour, minute, second, fraction, zone = match.groups()
    micro = int((fraction or "0")[:6].ljust(6, "0"))
    result = datetime(int(year), int(month), int(day), int(hour), int(minute), int(second), micro, tzinfo=UTC)
    if zone and zone != "Z":
        sign = 1 if zone[0] == "+" else -1
        offset = (int(zone[1:3]) * 60 + int(zone[4:6])) * sign
        result = result - timedelta(minutes=offset)
    return result


_FIELD_DEFAULT_MISSING = object()


def _ua_type_default(value_type: Any) -> Any:
    """The default value of a UA type (Table 45), or _FIELD_DEFAULT_MISSING if undeterminable."""
    try:
        return _default_for_type(value_type)
    except UaError:
        return _FIELD_DEFAULT_MISSING


def _extension_object_class(nodeid: NodeId) -> type | None:
    """Resolve the structure class of a DataType NodeId, including namespace-0 built-in types."""
    cls = uatypes.extension_objects_by_datatype.get(nodeid)
    if cls is not None or nodeid.NamespaceIndex != 0:
        return cls
    from .. import ua

    cls = next(
        (
            registered
            for registered in uatypes.extension_objects_by_typeid.values()
            if getattr(registered, "data_type", None) == nodeid
        ),
        None,
    )
    if cls is not None:
        public_cls = getattr(ua, cls.__name__, cls)
        if getattr(public_cls, "data_type", None) == nodeid:
            cls = public_cls
    return cls


_protocol_enums: dict[NodeId, type[IntEnum]] | None = None


def _protocol_enum_class(nodeid: NodeId) -> type[IntEnum] | None:
    global _protocol_enums
    if _protocol_enums is None:
        from . import object_ids, uaprotocol_auto

        by_name = {
            name: NodeId(value) for name, value in vars(object_ids.ObjectIds).items() if not name.startswith("_")
        }
        _protocol_enums = {
            by_name[name]: cls
            for name, cls in vars(uaprotocol_auto).items()
            if name in by_name
            and isinstance(cls, type)
            and issubclass(cls, IntEnum)
            and not dataclasses.is_dataclass(cls)
        }
    return _protocol_enums.get(nodeid)


class JsonEncoder:
    def __init__(self, context: JsonContext | None = None) -> None:
        self.ctx = context or JsonContext()
        self._expected_type: NodeId | None = None

    def encode_variant(self, variant: Variant) -> Any:
        ctx = self.ctx
        vt = variant.VariantType
        if not isinstance(vt, VariantType) or vt is VariantType.Null:
            return None
        if ctx.encoding is JsonEncoding.NON_REVERSIBLE:
            if variant.is_array and variant.Dimensions and len(variant.Dimensions) > 1:
                value = variant.Value or []
                if any(isinstance(item, list) for item in value):
                    value = _flatten_array(value)
                return self._encode_nested_builtin(vt, list(value), [int(d) for d in variant.Dimensions])
            return self._encode_variant_body(variant)
        result: dict[str, Any] = {}
        type_key, value_key = ("Type", "Body") if ctx.encoding is JsonEncoding.REVERSIBLE else ("UaType", "Value")
        if not ctx.omit_type or vt in _ABSTRACT_VARIANT_TYPES:
            result[type_key] = int(vt)
        body = self._encode_variant_body(variant, flatten=True)
        if body is not None or not ctx.is_compact:
            result[value_key] = body
        if variant.Dimensions and len(variant.Dimensions) > 1:
            result["Dimensions"] = list(variant.Dimensions)
        return result

    def _encode_variant_body(
        self, variant: Variant, flatten: bool = False, enum_cls: type[IntEnum] | None = None
    ) -> Any:
        vt = variant.VariantType
        assert isinstance(vt, VariantType)
        value = variant.Value
        if variant.is_array:
            if flatten and variant.Dimensions and len(variant.Dimensions) > 1:
                value = _flatten(value)
            if value is None:
                return []
            return [self.encode_builtin(vt, item, enum_cls) for item in value]
        return self.encode_builtin(vt, value, enum_cls)

    def _encode_nested_builtin(self, vt: VariantType, value: list[Any], dims: list[int]) -> list[Any]:
        if len(dims) <= 1:
            return [self.encode_builtin(vt, item) for item in value]
        size = 1
        for dimension in dims[1:]:
            size *= dimension if dimension else 1
        return [
            self._encode_nested_builtin(vt, value[index : index + size], dims[1:])
            for index in range(0, len(value), size)
        ]

    def encode_field_variant(self, variant: Variant, field: FieldMetaData | None) -> Any:
        wrapper, bare = self._collapse_variant(variant, field)
        if wrapper is None:
            return bare
        return wrapper

    def _collapse_variant(self, variant: Variant, field: FieldMetaData | None) -> tuple[dict[str, Any] | None, Any]:
        vt = variant.VariantType
        if field is None or not isinstance(vt, VariantType) or vt is VariantType.Null:
            if isinstance(vt, VariantType) and vt is not VariantType.Null:
                return self.encode_variant(variant), None
            return None, None
        previous = self._expected_type
        self._expected_type = field.DataType if field.BuiltInType == int(VariantType.ExtensionObject) else None
        try:
            body = self._encode_variant_body(variant, flatten=True, enum_cls=self._field_enum_class(field))
        finally:
            self._expected_type = previous
        abstract_type = field.BuiltInType in (0, int(VariantType.Variant)) or field.BuiltInType != int(vt)
        multi = bool(variant.Dimensions and len(variant.Dimensions) > 1)
        any_rank = field.ValueRank in (-2, 0)
        if not (abstract_type or multi or any_rank):
            return None, body
        wrapper: dict[str, Any] = {}
        if abstract_type:
            wrapper["UaType"] = int(vt)
        wrapper["Value"] = body
        if multi:
            wrapper["Dimensions"] = list(variant.Dimensions or [])
        return wrapper, None

    def _field_enum_class(self, field: FieldMetaData) -> type[IntEnum] | None:
        if self.ctx.encoding is not JsonEncoding.VERBOSE or field.BuiltInType not in _INTEGER_BUILT_IN_TYPES:
            return None
        cls = uatypes.enums_by_datatype.get(field.DataType)
        if isinstance(cls, type) and issubclass(cls, IntEnum):
            return cls
        return _protocol_enum_class(field.DataType)

    def encode_field_datavalue(self, dv: DataValue, field: FieldMetaData | None) -> dict[str, Any]:
        if field is None:
            return self.encode_datavalue(dv)
        result: dict[str, Any] = {}
        if dv.Value is not None and dv.Value.VariantType is not VariantType.Null:
            wrapper, bare = self._collapse_variant(dv.Value, field)
            if wrapper is not None:
                result.update(wrapper)
            else:
                result["Value"] = bare
        result.update(self._datavalue_attributes(dv))
        return result

    def encode_datavalue(self, dv: DataValue) -> dict[str, Any]:
        ctx = self.ctx
        result: dict[str, Any] = {}
        if dv.Value is not None and dv.Value.VariantType is not VariantType.Null:
            variant = self.encode_variant(dv.Value)
            if ctx.encoding is JsonEncoding.NON_REVERSIBLE:
                result["Value"] = variant
            elif ctx.encoding is JsonEncoding.REVERSIBLE:
                result["Value"] = variant
            elif isinstance(variant, dict):
                result.update(variant)
        result.update(self._datavalue_attributes(dv))
        return result

    def _datavalue_attributes(self, dv: DataValue) -> dict[str, Any]:
        result: dict[str, Any] = {}
        status = dv.StatusCode
        if status is not None and status.value != 0:
            result["Status"] = self.encode_statuscode(status)
        for name in ("SourceTimestamp", "ServerTimestamp"):
            stamp = getattr(dv, name)
            if stamp is not None and stamp != MIN_DATETIME:
                result[name] = format_datetime(stamp)
                pico = getattr(dv, name.replace("Timestamp", "Picoseconds"))
                if pico:
                    result[name.replace("Timestamp", "Picoseconds")] = int(pico)
        return result

    def encode_statuscode(self, status: StatusCode) -> Any:
        if self.ctx.encoding is JsonEncoding.REVERSIBLE:
            return int(status.value)
        result: dict[str, Any] = {}
        if status.value != 0:
            result["Code"] = int(status.value)
            if not self.ctx.is_compact or self.ctx.encoding is JsonEncoding.NON_REVERSIBLE:
                symbol = _status_symbol(status)
                if symbol is not None:
                    result["Symbol"] = symbol
        return result

    def encode_builtin(self, vt: VariantType, value: Any, enum_cls: type[IntEnum] | None = None) -> Any:
        if value is None:
            return None
        if vt is VariantType.Boolean:
            return bool(value)
        if vt in _INTEGER_TYPES:
            return self._encode_enum(enum_cls, value) if enum_cls is not None else int(value)
        if vt in _STRING_INTEGER_TYPES:
            return self._encode_enum(enum_cls, value) if enum_cls is not None else str(int(value))
        if vt in (VariantType.Float, VariantType.Double):
            return _encode_float(float(value))
        if vt is VariantType.String:
            return str(value)
        if vt is VariantType.XmlElement:
            from .uaprotocol_hand import XmlElement

            return value.Value if isinstance(value, XmlElement) else str(value)
        if vt is VariantType.DateTime:
            return None if _is_null_datetime(value) else format_datetime(value)
        if vt is VariantType.Guid:
            return str(value)
        if vt is VariantType.ByteString:
            return base64.b64encode(bytes(value)).decode("ascii")
        if vt is VariantType.NodeId:
            return self.encode_nodeid(value)
        if vt is VariantType.ExpandedNodeId:
            return self.encode_expanded_nodeid(value)
        if vt is VariantType.StatusCode:
            return self.encode_statuscode(value)
        if vt is VariantType.QualifiedName:
            return self.encode_qualified_name(value)
        if vt is VariantType.LocalizedText:
            return self.encode_localized_text(value)
        if vt is VariantType.ExtensionObject:
            return self.encode_extension_object(value)
        if vt is VariantType.DataValue:
            return self.encode_datavalue(value)
        if vt is VariantType.Variant:
            return self.encode_variant(value)
        if vt is VariantType.DiagnosticInfo:
            return self.encode_structure(value)
        raise UaError(f"Cannot JSON encode VariantType {vt}")

    def _namespace_uri(self, index: int) -> str | None:
        if 0 < index < len(self.ctx.namespaces):
            return self.ctx.namespaces[index]
        return None

    def encode_nodeid(self, nodeid: NodeId) -> Any:
        if self.ctx.is_deprecated:
            return self._encode_deprecated_nodeid(nodeid)
        text = _identifier_string(nodeid)
        index = nodeid.NamespaceIndex
        if index == 0:
            return text
        uri = self._namespace_uri(index)
        if uri is not None:
            return f"nsu={_encode_uri(uri)};{text}"
        return f"ns={index};{text}"

    def _encode_deprecated_nodeid(self, nodeid: NodeId) -> dict[str, Any]:
        result: dict[str, Any] = {}
        identifier = nodeid.Identifier
        if isinstance(identifier, int):
            result["Id"] = identifier
        else:
            if isinstance(identifier, str):
                result["IdType"] = 1
                result["Id"] = identifier
            elif isinstance(identifier, uuid.UUID):
                result["IdType"] = 2
                result["Id"] = str(identifier)
            else:
                result["IdType"] = 3
                result["Id"] = base64.b64encode(bytes(identifier)).decode("ascii")
        if nodeid.NamespaceIndex:
            uri = self._namespace_uri(nodeid.NamespaceIndex)
            if self.ctx.encoding is JsonEncoding.NON_REVERSIBLE and uri is not None:
                result["Namespace"] = uri
            else:
                result["Namespace"] = nodeid.NamespaceIndex
        return result

    def encode_expanded_nodeid(self, nodeid: ExpandedNodeId) -> Any:
        if self.ctx.is_deprecated:
            result = self._encode_deprecated_nodeid(nodeid)
            if nodeid.NamespaceUri:
                result["Namespace"] = nodeid.NamespaceUri
            if nodeid.ServerIndex:
                result["ServerUri"] = nodeid.ServerIndex
            return result
        text = _identifier_string(nodeid)
        uri = nodeid.NamespaceUri or self._namespace_uri(nodeid.NamespaceIndex)
        parts = []
        if nodeid.ServerIndex:
            parts.append(f"svr={nodeid.ServerIndex}")
        if uri:
            parts.append(f"nsu={_encode_uri(uri)}")
        elif nodeid.NamespaceIndex:
            parts.append(f"ns={nodeid.NamespaceIndex}")
        parts.append(text)
        return ";".join(parts)

    def encode_qualified_name(self, name: QualifiedName) -> Any:
        if self.ctx.is_deprecated:
            result: dict[str, Any] = {"Name": name.Name}
            if name.NamespaceIndex:
                result["Uri"] = name.NamespaceIndex
            return result
        if name.NamespaceIndex == 0:
            return name.Name
        uri = self._namespace_uri(name.NamespaceIndex)
        if uri is not None:
            return f"nsu={_encode_uri(uri)};{name.Name or ''}"
        return f"{name.NamespaceIndex}:{name.Name or ''}"

    def encode_localized_text(self, text: LocalizedText) -> Any:
        if self.ctx.encoding is JsonEncoding.NON_REVERSIBLE:
            return text.Text
        result: dict[str, Any] = {}
        if text.Locale:
            result["Locale"] = text.Locale
        if text.Text:
            result["Text"] = text.Text
        return result

    def encode_extension_object(self, value: Any) -> Any:
        if isinstance(value, ExtensionObject):
            if value.Body is None:
                return None if self.ctx.is_compact else {}
            if self.ctx.encoding is JsonEncoding.REVERSIBLE:
                return {
                    "TypeId": self.encode_nodeid(value.TypeId),
                    "Encoding": 1,
                    "Body": base64.b64encode(bytes(value.Body)).decode("ascii"),
                }
            return {
                "UaTypeId": self.encode_nodeid(value.TypeId),
                "UaEncoding": 1,
                "UaBody": base64.b64encode(bytes(value.Body)).decode("ascii"),
            }
        expected_type = self._expected_type
        body = self.encode_structure(value)
        data_type = getattr(value, "data_type", None)
        if self.ctx.encoding is JsonEncoding.NON_REVERSIBLE:
            return body
        if self.ctx.encoding is JsonEncoding.REVERSIBLE:
            return {"TypeId": self.encode_nodeid(data_type), "Body": body} if data_type else body
        if data_type is not None and data_type != expected_type:
            body = {"UaTypeId": self.encode_nodeid(data_type), **body}
        return body

    def _encode_allow_subtype(self, base: type, value: Any) -> Any:
        previous = self._expected_type
        self._expected_type = getattr(base, "data_type", None)
        try:
            return self.encode_extension_object(value)
        finally:
            self._expected_type = previous

    def encode_structure(self, obj: Any) -> dict[str, Any]:
        from .uatypes import UaUnion

        self._expected_type = None
        if isinstance(obj, UaUnion):
            return self._encode_union(obj)
        fields = dataclasses.fields(obj)
        field_types = _field_types(type(obj))
        plain = type(obj) in _PLAIN_STRUCTURE_TYPES
        optional_fields = _optional_structure_fields(type(obj))
        optional_names = {fld.name for fld in optional_fields}
        field_names = {fld.name for fld in fields}
        if optional_fields and field_names & {"UaType", "UaTypeId", "EncodingMask"}:
            raise UaError("UA structure field name conflicts with a reserved JSON encoding field")
        if len(optional_fields) > 32:
            raise UaError("UA structure has more optional fields than EncodingMask can represent")
        result: dict[str, Any] = {}
        if optional_fields and self.ctx.is_compact:
            mask = sum(1 << index for index, fld in enumerate(optional_fields) if getattr(obj, fld.name) is not None)
            result["EncodingMask"] = mask
        for fld in fields:
            if fld.name == "Encoding" or (not fld.init and fld.name != "Value"):
                continue
            value = getattr(obj, fld.name)
            if _is_null_datetime(value):
                value = None
            if value is None:
                if fld.name not in optional_names and not self.ctx.is_compact and not plain:
                    result[fld.name] = None
                continue
            if plain and fld.name in _PLAIN_FIELD_SENTINELS and value == _PLAIN_FIELD_SENTINELS[fld.name]:
                continue
            if self.ctx.is_compact and not plain:
                if fld.name in optional_names:
                    is_default = value == _default_for_type(field_types[fld.name])
                elif fld.default is None:
                    is_default = False
                else:
                    default = _ua_type_default(field_types[fld.name])
                    is_default = default is not _FIELD_DEFAULT_MISSING and value == default
                if is_default:
                    continue
            key = _JSON_FIELD_KEYS.get(fld.name, fld.name) if plain else fld.name
            result[key] = self._encode_value_for_type(field_types[fld.name], value)
        return result

    def _encode_union(self, obj: Any) -> dict[str, Any]:
        fields = _union_fields(type(obj))
        if "SwitchField" in fields:
            raise UaError("UA union field name conflicts with reserved JSON field SwitchField")
        types = getattr(type(obj), "_union_types", [])
        switch = int(getattr(obj, "Encoding", 0))
        if switch == 0:
            if getattr(obj, "Value", None) is not None:
                raise UaError("Empty UA union cannot contain a value")
            return {}
        if switch < 1 or switch > len(fields) or switch > len(types):
            raise UaError(f"Invalid UA union SwitchField: {switch}")
        name = fields[switch - 1]
        value = getattr(obj, name)
        if value is None:
            raise UaError("Selected UA union field cannot be null")
        result: dict[str, Any] = {}
        if self.ctx.is_compact:
            result["SwitchField"] = switch
        result[name] = self._encode_value_for_type(types[switch - 1], value)
        return result

    def _encode_value_for_type(self, value_type: Any, value: Any) -> Any:
        subtype_base = _allow_subtype_base(value_type)
        value_type = _value_type(value_type)
        origin = get_origin(value_type)
        if origin is list:
            item_type = get_args(value_type)[0]
            if isinstance(value, list) and any(isinstance(item, list) for item in value):
                flat = _flatten_array(value)
                return {
                    "Array": [self._encode_value_for_type(item_type, item) for item in flat],
                    "Dimensions": _array_shape(value),
                }
            return [self._encode_value_for_type(item_type, item) for item in value]
        variant_type = _BUILTIN_BY_CLASS.get(value_type)
        if variant_type is not None:
            return self.encode_builtin(variant_type, value)
        if isinstance(value_type, type) and issubclass(value_type, IntFlag):
            return int(value)
        if isinstance(value_type, type) and issubclass(value_type, IntEnum):
            return self._encode_enum(value_type, value)
        if isinstance(value_type, type) and dataclasses.is_dataclass(value_type):
            if subtype_base is not None:
                return self._encode_allow_subtype(subtype_base, value)
            return self.encode_structure(value)
        raise UaError(f"Cannot JSON encode union field type {value_type}")

    def _encode_enum(self, cls: type[IntEnum], value: Any) -> Any:
        if self.ctx.is_compact:
            return int(value)
        try:
            return f"{cls(value).name}_{int(value)}"
        except ValueError:
            return str(int(value))


class JsonDecoder:
    def __init__(self, context: JsonContext | None = None) -> None:
        self.ctx = context or JsonContext()

    def decode_variant(self, obj: Any, default_type: VariantType | None = None) -> Variant:
        if obj is None:
            return Variant()
        if isinstance(obj, dict) and ("UaType" in obj or "Type" in obj or "Value" in obj or "Body" in obj):
            type_value = obj.get("UaType", obj.get("Type"))
            vt = VariantType(int(type_value)) if type_value is not None else default_type
            if vt is None:
                raise UaError("Variant without type cannot be decoded")
            if vt is VariantType.Null:
                return Variant()
            body = obj.get("Value", obj.get("Body"))
            dims = obj.get("Dimensions")
            return self._variant_from_body(vt, body, dims)
        if default_type is None:
            default_type = _guess_type(obj)
        return self._variant_from_body(default_type, obj, None)

    def decode_field_value(
        self,
        obj: Any,
        variant_type: VariantType,
        data_type: NodeId,
        value_rank: int,
        unwrap_datavalue: bool = False,
    ) -> Variant:
        if obj is None:
            return Variant()
        expected_type: type[Any] | None
        try:
            expected_type = uatypes.get_type(data_type)
        except KeyError:
            expected_type = _extension_object_class(data_type)
        is_structure = isinstance(expected_type, type) and dataclasses.is_dataclass(expected_type)

        def decode_item(item: Any) -> Any:
            if item is None:
                return None
            if isinstance(expected_type, type) and issubclass(expected_type, IntEnum):
                return expected_type(_decode_enum_value(item))
            if variant_type is VariantType.ExtensionObject and isinstance(item, dict):
                if not item:
                    return ExtensionObject()
                if "UaTypeId" in item or "TypeId" in item:
                    decoded = self.decode_extension_object(item)
                    if decoded is not item:
                        return decoded
                if is_structure and isinstance(expected_type, type):
                    return self.decode_structure(expected_type, item)
            if isinstance(item, str) and variant_type in _INTEGER_TYPES | _STRING_INTEGER_TYPES:
                return int(_decode_enum_value(item))
            return self.decode_builtin(variant_type, item)

        is_wrapper = isinstance(obj, dict) and (
            "UaType" in obj
            or "Type" in obj
            or (("Value" in obj or "Body" in obj) and (unwrap_datavalue or not is_structure))
        )
        if is_wrapper:
            type_value = obj.get("UaType", obj.get("Type"))
            if type_value is not None and VariantType(int(type_value)) is not variant_type:
                return self.decode_variant(obj, variant_type)
            body = obj.get("Value", obj.get("Body"))
            dimensions = _validate_dimensions(obj.get("Dimensions"))
            if isinstance(body, list) and _is_nested_array(body):
                nested_dims = _array_shape(body)
                if dimensions is not None and nested_dims != dimensions:
                    raise UaError("Variant Dimensions do not match the nested array shape")
                dimensions = dimensions if dimensions is not None else nested_dims
                body = _flatten_array(body)
            if isinstance(body, list):
                values = [decode_item(item) for item in body]
                if dimensions is not None:
                    if math.prod(dimensions) != len(values):
                        raise UaError("Variant Dimensions do not match the number of values")
                if dimensions is not None and len(dimensions) > 1:
                    return Variant(_reshape(values, dimensions), variant_type, dimensions, True)
                return Variant(values, variant_type, is_array=True)
            if dimensions is not None:
                raise UaError("Variant Dimensions require an array value")
            if body is None and variant_type is VariantType.ExtensionObject:
                return Variant(ExtensionObject(), variant_type)
            return Variant(decode_item(body), variant_type)
        if isinstance(obj, list):
            if _is_nested_array(obj):
                dims = _array_shape(obj)
                flat = _flatten_array(obj)
                if math.prod(dims) != len(flat):
                    raise UaError("Nested array shape is inconsistent")
                return Variant(_reshape([decode_item(item) for item in flat], dims), variant_type, dims, True)
            return Variant([decode_item(item) for item in obj], variant_type, is_array=True)
        return Variant(decode_item(obj), variant_type)

    def _variant_from_body(self, vt: VariantType, body: Any, dims: list[int] | None) -> Variant:
        dims = _validate_dimensions(dims)
        if isinstance(body, list) and _is_nested_array(body):
            nested_dims = _array_shape(body)
            if dims is not None and nested_dims != dims:
                raise UaError("Variant Dimensions do not match the nested array shape")
            dims = dims if dims is not None else nested_dims
            body = _flatten_array(body)
        if isinstance(body, list):
            values = [self.decode_builtin(vt, item) for item in body]
            if dims is not None:
                if math.prod(dims) != len(values):
                    raise UaError("Variant Dimensions do not match the number of values")
            if dims is not None and len(dims) > 1:
                return Variant(_reshape(values, dims), vt, dims, True)
            return Variant(values, vt, is_array=True)
        if dims is not None:
            raise UaError("Variant Dimensions require an array value")
        if body is None and vt is VariantType.ExtensionObject:
            return Variant(ExtensionObject(), vt)
        return Variant(self.decode_builtin(vt, body), vt)

    def decode_datavalue(self, obj: Any, default_type: VariantType | None = None) -> DataValue:
        if isinstance(obj, dict) and not obj:
            return DataValue()
        if not isinstance(obj, dict) or not _looks_like_container(obj):
            return DataValue(self.decode_variant(obj, default_type))
        has_value = any(key in obj for key in ("UaType", "Type", "Value", "Body"))
        if "Value" in obj and isinstance(obj["Value"], dict) and not any(k in obj for k in ("UaType", "Type")):
            variant = self.decode_variant(obj["Value"], default_type)
        elif has_value:
            variant = self.decode_variant(obj, default_type)
        else:
            variant = Variant()
        dv = DataValue(variant)
        status = obj.get("Status")
        if status is not None:
            dv.StatusCode = self.decode_statuscode(status)
        for name in ("SourceTimestamp", "ServerTimestamp"):
            if obj.get(name) is not None:
                setattr(dv, name, parse_datetime(obj[name]))
        for name in ("SourcePicoseconds", "ServerPicoseconds"):
            if obj.get(name) is not None:
                setattr(dv, name, int(obj[name]))
        return dv

    def decode_statuscode(self, obj: Any) -> StatusCode:
        if isinstance(obj, dict):
            return StatusCode(int(obj.get("Code", 0)))
        return StatusCode(int(obj))

    def decode_builtin(self, vt: VariantType, obj: Any) -> Any:
        if obj is None:
            return _null_value(vt)
        _scalar = (
            vt is VariantType.Boolean
            or vt in _INTEGER_TYPES
            or vt in _STRING_INTEGER_TYPES
            or vt in (VariantType.Float, VariantType.Double)
            or vt is VariantType.String
            or vt is VariantType.XmlElement
            or vt is VariantType.DateTime
            or vt is VariantType.Guid
            or vt is VariantType.ByteString
        )
        if _scalar and isinstance(obj, list | dict):
            raise UaError(f"Unexpected JSON array/object for builtin type {vt.name}")
        if vt is VariantType.Boolean:
            return bool(obj)
        if vt in _INTEGER_TYPES or vt in _STRING_INTEGER_TYPES:
            return int(obj)
        if vt in (VariantType.Float, VariantType.Double):
            return _decode_float(obj)
        if vt is VariantType.String:
            return str(obj)
        if vt is VariantType.XmlElement:
            from .uaprotocol_hand import XmlElement

            if not isinstance(obj, str):
                raise UaError("XmlElement must be a JSON string")
            return XmlElement(obj)
        if vt is VariantType.DateTime:
            value = parse_datetime(obj)
            return None if _is_null_datetime(value) else value
        if vt is VariantType.Guid:
            return uatypes.Guid(obj)
        if vt is VariantType.ByteString:
            return uatypes.ByteString(base64.b64decode(obj))
        if vt is VariantType.NodeId:
            return self.decode_nodeid(obj)
        if vt is VariantType.ExpandedNodeId:
            return self.decode_expanded_nodeid(obj)
        if vt is VariantType.StatusCode:
            return self.decode_statuscode(obj)
        if vt is VariantType.QualifiedName:
            return self.decode_qualified_name(obj)
        if vt is VariantType.LocalizedText:
            return self.decode_localized_text(obj)
        if vt is VariantType.ExtensionObject:
            return self.decode_extension_object(obj)
        if vt is VariantType.DataValue:
            return self.decode_datavalue(obj)
        if vt is VariantType.Variant:
            return self.decode_variant(obj)
        if vt is VariantType.DiagnosticInfo:
            return self.decode_structure(uatypes.DiagnosticInfo, obj)
        raise UaError(f"Cannot JSON decode VariantType {vt}")

    def _namespace_index(self, uri: str) -> int | None:
        try:
            return self.ctx.namespaces.index(uri)
        except ValueError:
            return None

    def decode_nodeid(self, obj: Any) -> NodeId:
        if isinstance(obj, dict):
            return self._decode_deprecated_nodeid(obj)
        return self._decode_nodeid_string(str(obj))

    def _decode_nodeid_string(self, text: str) -> NodeId:
        index = 0
        rest = text
        if text.startswith("nsu="):
            uri, _, rest = text[4:].partition(";")
            found = self._namespace_index(_decode_uri(uri))
            if found is None:
                return NodeId(text, 0)
            index = found
        elif text.startswith("ns="):
            prefix, _, rest = text.partition(";")
            index = int(prefix[3:])
        nodeid = NodeId.from_string(rest)
        return NodeId(nodeid.Identifier, index, nodeid.NodeIdType if index == nodeid.NamespaceIndex else None)

    def _decode_deprecated_nodeid(self, obj: dict[str, Any]) -> NodeId:
        id_type = int(obj.get("IdType", 0))
        raw = obj.get("Id", 0)
        identifier: Any
        if id_type == 0:
            identifier = int(raw)
        elif id_type == 1:
            identifier = str(raw)
        elif id_type == 2:
            identifier = uuid.UUID(str(raw))
        else:
            identifier = base64.b64decode(raw)
        namespace = obj.get("Namespace", 0)
        if isinstance(namespace, str):
            found = self._namespace_index(namespace)
            namespace = found if found is not None else 0
        return NodeId(identifier, int(namespace))

    def decode_expanded_nodeid(self, obj: Any) -> ExpandedNodeId:
        if isinstance(obj, dict):
            nodeid = self._decode_deprecated_nodeid(obj)
            server = obj.get("ServerUri", 0)
            return ExpandedNodeId(
                nodeid.Identifier,
                nodeid.NamespaceIndex,
                ServerIndex=int(server) if isinstance(server, int) else 0,
            )
        text = str(obj)
        server_index = 0
        uri = None
        server_uri = None
        parts = text.split(";")
        rest: list[str] = []
        for part in parts:
            if part.startswith("svr="):
                try:
                    server_index = int(part[4:])
                except ValueError as exc:
                    raise UaError(f"Invalid ExpandedNodeId server index: {text}") from exc
            elif part.startswith("svu=") and server_uri is None:
                server_uri = part[4:]
            elif part.startswith("nsu=") and uri is None and not rest:
                uri = _decode_uri(part[4:])
            else:
                rest.append(part)
        if server_uri is not None:
            return ExpandedNodeId(text, 0)
        index = 0
        if uri is not None:
            found = self._namespace_index(uri)
            index = found if found is not None else 0
        nodeid = self._decode_nodeid_string(";".join(rest))
        return ExpandedNodeId(
            nodeid.Identifier,
            index or nodeid.NamespaceIndex,
            NamespaceUri=uri if index == 0 else None,
            ServerIndex=server_index,
        )

    def decode_qualified_name(self, obj: Any) -> QualifiedName:
        if isinstance(obj, dict):
            try:
                namespace = int(obj.get("Uri", 0))
            except (ValueError, TypeError) as exc:
                raise UaError(f"Invalid QualifiedName namespace index: {obj.get('Uri')!r}") from exc
            return QualifiedName(obj.get("Name", ""), namespace)
        text = str(obj)
        if text.startswith("nsu="):
            uri, _, name = text[4:].partition(";")
            found = self._namespace_index(_decode_uri(uri))
            if found is None:
                return QualifiedName(text, 0)
            return QualifiedName(name, found)
        match = re.match(r"^(\d+):(.*)$", text, re.DOTALL)
        if match:
            return QualifiedName(match.group(2), int(match.group(1)))
        return QualifiedName(text, 0)

    def decode_localized_text(self, obj: Any) -> LocalizedText:
        if isinstance(obj, dict):
            return LocalizedText(obj.get("Text") or None, obj.get("Locale") or None)
        return LocalizedText(str(obj))

    def decode_extension_object(self, obj: Any, expected_type: NodeId | None = None) -> Any:
        if not isinstance(obj, dict):
            return obj
        type_id = obj.get("UaTypeId", obj.get("TypeId"))
        nodeid = self.decode_nodeid(type_id) if type_id is not None else expected_type
        if nodeid is None:
            return ExtensionObject() if not obj else obj
        body = obj.get("UaBody", obj.get("Body"))
        encoding_value = obj.get("UaEncoding", obj.get("Encoding", 0))
        encoding = int(encoding_value) if encoding_value is not None else 0
        if encoding == 1:
            if not isinstance(body, str | bytes):
                raise UaError("Binary ExtensionObject requires a Base64 body")
            return ExtensionObject(nodeid, uatypes.ByteString(base64.b64decode(body)))
        cls = _extension_object_class(nodeid)
        if cls is None:
            raise UaError(f"Unknown DataType for ExtensionObject: {nodeid}")
        if expected_type is not None:
            expected_cls = _extension_object_class(expected_type)
            if expected_cls is not None and not issubclass(cls, expected_cls):
                raise UaError(f"JSON subtype {nodeid} is not a subtype of {expected_cls.__name__}")
        return self.decode_structure(cls, body if body is not None else obj)

    def _decode_allow_subtype(self, base: type, obj: Any) -> Any:
        return self.decode_extension_object(obj, getattr(base, "data_type", None))

    def decode_structure(self, cls: type, obj: dict[str, Any]) -> Any:
        from .uatypes import UaUnion

        if not isinstance(obj, dict):
            raise UaError(f"Expected a JSON object for UA structure {cls.__name__}")
        if cls in _PLAIN_STRUCTURE_TYPES and any(name in obj for name in _JSON_FIELD_KEYS.values()):
            obj = dict(obj)
            for python_name, json_name in _JSON_FIELD_KEYS.items():
                if json_name in obj and python_name not in obj:
                    obj[python_name] = obj.pop(json_name)
        if issubclass(cls, UaUnion):
            return self._decode_union(cls, obj)
        optional_fields = _optional_structure_fields(cls)
        if len(optional_fields) > 32:
            raise UaError("UA structure has more optional fields than EncodingMask can represent")
        optional_mask = 0
        if optional_fields:
            if self.ctx.is_compact:
                mask = obj.get("EncodingMask", 0)
                if isinstance(mask, bool) or not isinstance(mask, int) or mask < 0 or mask > 0xFFFFFFFF:
                    raise UaError("Compact UA structure EncodingMask must be a UInt32")
                if mask >> len(optional_fields):
                    raise UaError("EncodingMask sets bits for undefined optional fields")
                optional_mask = mask
                for index, fld in enumerate(optional_fields):
                    if fld.name in obj and not mask & (1 << index):
                        raise UaError(f"Optional field {fld.name} is present but its EncodingMask bit is clear")
            else:
                if "EncodingMask" in obj:
                    raise UaError("EncodingMask is not allowed in VerboseEncoding")
                optional_mask = sum(1 << index for index, fld in enumerate(optional_fields) if fld.name in obj)
        optional_indexes = {fld.name: index for index, fld in enumerate(optional_fields)}
        field_types = _field_types(cls)
        kwargs: dict[str, Any] = {}
        for fld in dataclasses.fields(cast(Any, cls)):
            if not fld.init or fld.name == "Encoding":
                continue
            if fld.name in optional_indexes:
                index = optional_indexes[fld.name]
                if not optional_mask & (1 << index):
                    kwargs[fld.name] = None
                    continue
                if fld.name not in obj:
                    field_type = _value_type(field_types[fld.name])
                    if (
                        isinstance(field_type, type)
                        and dataclasses.is_dataclass(field_type)
                        and _BUILTIN_BY_CLASS.get(field_type) is None
                    ):
                        kwargs[fld.name] = self._decode_value_for_type(field_type, {})
                    else:
                        kwargs[fld.name] = _default_for_type(field_type)
                    continue
            if fld.name not in obj:
                field_type = _value_type(field_types[fld.name])
                if isinstance(field_type, type) and issubclass(field_type, datetime):
                    kwargs[fld.name] = None
                elif cls in _PLAIN_STRUCTURE_TYPES:
                    continue
                elif fld.default is None:
                    kwargs[fld.name] = None
                elif (
                    isinstance(field_type, type)
                    and dataclasses.is_dataclass(field_type)
                    and _BUILTIN_BY_CLASS.get(field_type) is None
                ):
                    kwargs[fld.name] = self._decode_value_for_type(field_type, {})
                elif self.ctx.is_compact:
                    default = _ua_type_default(field_type)
                    if default is not _FIELD_DEFAULT_MISSING:
                        kwargs[fld.name] = default
                continue
            if obj[fld.name] is None:
                if uatypes.type_is_optional(field_types[fld.name]):
                    kwargs[fld.name] = None
                else:
                    kwargs[fld.name] = _empty_for_type(field_types[fld.name])
            else:
                kwargs[fld.name] = self._decode_value_for_type(field_types[fld.name], obj[fld.name])
        return cls(**kwargs)

    def _decode_union(self, cls: type, obj: dict[str, Any]) -> Any:
        fields = _union_fields(cls)
        if "SwitchField" in fields:
            raise UaError("UA union field name conflicts with reserved JSON field SwitchField")
        types = getattr(cls, "_union_types", [])
        if self.ctx.is_compact:
            if not obj:
                return cls()
            switch = obj.get("SwitchField")
            if isinstance(switch, bool) or not isinstance(switch, int) or switch < 1 or switch > len(fields):
                raise UaError("Compact UA union requires a valid SwitchField")
            name = fields[switch - 1]
            if set(obj) != {"SwitchField", name}:
                raise UaError("Compact UA union fields do not match SwitchField")
        else:
            names = set(obj)
            if "SwitchField" in names or not names <= set(fields) or len(names) > 1:
                raise UaError("Verbose UA union must contain at most one union field and no SwitchField")
            if not names:
                return cls()
            name = next(iter(names))
            switch = fields.index(name) + 1
        if switch > len(types):
            raise UaError(f"No UA union type is registered for SwitchField {switch}")
        value = self._decode_value_for_type(types[switch - 1], obj[name])
        result = cls()
        setattr(result, name, value)
        return result

    def _decode_value_for_type(self, value_type: Any, obj: Any) -> Any:
        subtype_base = _allow_subtype_base(value_type)
        value_type = _value_type(value_type)
        origin = get_origin(value_type)
        if origin is list:
            item_type = get_args(value_type)[0]
            if isinstance(obj, dict):
                array = obj.get("Array")
                dimensions = _validate_dimensions(obj.get("Dimensions"))
                if not isinstance(array, list) or dimensions is None:
                    raise UaError("JSON multidimensional array requires Array and Dimensions")
                if math.prod(dimensions) != len(array):
                    raise UaError("Array Dimensions do not match the number of values")
                values = [self._decode_value_for_type(item_type, item) for item in array]
                return _reshape(values, dimensions)
            if not isinstance(obj, list):
                raise UaError("Expected a JSON array for UA union field")
            if _is_nested_array(obj):
                dims = _array_shape(obj)
                flat = _flatten_array(obj)
                if math.prod(dims) != len(flat):
                    raise UaError("Nested array shape is inconsistent")
                return _reshape([self._decode_value_for_type(item_type, item) for item in flat], dims)
            return [self._decode_value_for_type(item_type, item) for item in obj]
        variant_type = _BUILTIN_BY_CLASS.get(value_type)
        if variant_type is not None:
            return self.decode_builtin(variant_type, obj)
        if isinstance(value_type, type) and issubclass(value_type, IntFlag):
            return value_type(int(obj))
        if isinstance(value_type, type) and issubclass(value_type, ExtensionObject):
            if obj == {}:
                return ExtensionObject()
            return self.decode_extension_object(obj)
        if isinstance(value_type, type) and issubclass(value_type, IntEnum):
            return value_type(_decode_enum_value(obj))
        if isinstance(value_type, type) and dataclasses.is_dataclass(value_type):
            if subtype_base is not None:
                return self._decode_allow_subtype(subtype_base, obj)
            return self.decode_structure(value_type, obj)
        raise UaError(f"Cannot JSON decode union field type {value_type}")


def _null_value(vt: VariantType) -> Any:
    if vt is VariantType.QualifiedName:
        return QualifiedName()
    if vt is VariantType.XmlElement:
        from .uaprotocol_hand import XmlElement

        return XmlElement()
    return None


def _status_symbol(status: StatusCode) -> str | None:
    name = status.name
    if name and getattr(StatusCodes, name, None) == status.value:
        return name
    return None


def _encode_float(value: float) -> Any:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    return value


def _decode_float(obj: Any) -> float:
    if isinstance(obj, str) and obj in _SPECIAL_FLOATS:
        return _SPECIAL_FLOATS[obj]
    return float(obj)


def _decode_enum_value(obj: Any) -> int:
    candidate: Any
    if isinstance(obj, str):
        match = _ENUM_STRING.match(obj)
        candidate = match.group(1) if match else obj
    else:
        candidate = obj
    try:
        return int(candidate)
    except (ValueError, TypeError) as exc:
        raise UaError(f"Invalid enum value: {obj!r}") from exc


def _validate_dimensions(dimensions: Any) -> list[int] | None:
    if dimensions is None:
        return None
    if (
        not isinstance(dimensions, list)
        or not dimensions
        or any(type(dimension) is not int or dimension < 0 for dimension in dimensions)
    ):
        raise UaError("Variant Dimensions must contain non-negative integers")
    return dimensions


def _is_nested_array(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(item, list) for item in value)


def _array_shape(value: Any) -> list[int]:
    """Dimension lengths of nested JSON arrays (Annex H.9 / Table 44 shape).

    Rejects ragged input whose sub-list lengths differ; _reshape would silently
    pad it instead.
    """
    if not isinstance(value, list):
        return []
    if not value:
        return [0]
    shapes = [_array_shape(item) for item in value]
    if any(shape != shapes[0] for shape in shapes):
        raise UaError("Nested array has inconsistent sub-list lengths")
    return [len(value), *shapes[0]]


def _flatten_array(value: list[Any]) -> list[Any]:
    flat: list[Any] = []
    for item in value:
        if isinstance(item, list):
            flat.extend(_flatten_array(item))
        else:
            flat.append(item)
    return flat


def _encode_uri(uri: str) -> str:
    return uri.replace("%", "%25").replace(";", "%3B")


def _decode_uri(uri: str) -> str:
    return uri.replace("%3B", ";").replace("%3b", ";").replace("%25", "%")


def _identifier_string(nodeid: NodeId) -> str:
    return NodeId(nodeid.Identifier, 0, nodeid.NodeIdType).to_string()


def _flatten(value: Any) -> list[Any]:
    result: list[Any] = []
    for item in value:
        if isinstance(item, list | tuple):
            result.extend(_flatten(item))
        else:
            result.append(item)
    return result


def _looks_like_container(obj: dict[str, Any]) -> bool:
    keys = {"UaType", "Type", "Value", "Body", "Dimensions", "Status", "SourceTimestamp", "ServerTimestamp"}
    return bool(keys & obj.keys())


def _guess_type(obj: Any) -> VariantType:
    if isinstance(obj, bool):
        return VariantType.Boolean
    if isinstance(obj, int):
        return VariantType.Int64
    if isinstance(obj, float):
        return VariantType.Double
    if isinstance(obj, str):
        return VariantType.String
    if isinstance(obj, list) and obj:
        return _guess_type(obj[0])
    raise UaError(f"Cannot determine VariantType for JSON value: {obj!r}")
