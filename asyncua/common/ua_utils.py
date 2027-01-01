"""
Useful methods and classes not belonging anywhere and depending on asyncua library
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import fields
from datetime import datetime
from enum import Enum, IntEnum, IntFlag
from typing import TYPE_CHECKING, Any

from dateutil import parser

from asyncua import ua

from ..ua.ua_binary import get_string_encoding

if TYPE_CHECKING:
    from asyncua.common.node import Node
    from asyncua.server.server import Server

_logger = logging.getLogger(__name__)


def val_to_string(val: Any, truncate: bool = False) -> str:
    """
    convert a python object or python-asyncua object to a string
    which should be easy to understand for human
    easy to modify, and not too hard to parse back ....not easy
    meant for UI or command lines
    if truncate is true then huge strings or bytes are truncated

    """
    if isinstance(val, list | tuple):
        res = []
        for v in val:
            res.append(val_to_string(v, truncate=truncate))
        return "[{}]".format(", ".join(res))

    if hasattr(val, "to_string"):
        val = val.to_string()
    elif isinstance(val, ua.StatusCode):
        val = val.name
    elif isinstance(val, Enum | IntEnum | IntFlag):
        val = val.name
    elif isinstance(val, ua.DataValue):
        val = val_to_string(val.Value.Value, truncate=truncate) if val.Value is not None else ""
    elif isinstance(val, ua.XmlElement):
        val = val.Value
    elif isinstance(val, str):
        if truncate and len(val) > 100:
            val = val[:10] + "...." + val[-10:]
    elif isinstance(val, bytes):
        if truncate and len(val) > 100:
            val = (
                val[:10].decode(get_string_encoding(), errors="surrogateescape")
                + "...."
                + val[-10:].decode(get_string_encoding(), errors="surrogateescape")
            )
        else:
            val = val.decode(get_string_encoding(), errors="surrogateescape")
    elif isinstance(val, datetime):
        val = val.isoformat()
    elif isinstance(val, int | float):
        val = str(val)
    else:
        # FIXME: Some types are probably missing!
        val = str(val)
    return val


def variant_to_string(var: ua.Variant) -> str:
    """
    convert a variant to a string which should be easy to understand for human
    easy to modify, and not too hard to parse back ....not easy
    meant for UI or command lines
    """
    return val_to_string(var.Value)


def _split_array_string(string: str) -> list[str]:
    items: list[str] = []
    start = 0
    depth = 0
    quote: str | None = None
    escaped = False
    for i, char in enumerate(string):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif depth and char in "'\"":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")" and depth:
            depth -= 1
        elif char == "," and not depth:
            items.append(string[start:i])
            start = i + 1
    items.append(string[start:])
    return items


def string_to_val(string: str, vtype: ua.VariantType | type) -> Any:
    """
    Convert back a string to a python or python-asyncua object
    Note: no error checking is done here, supplying null strings could raise exceptions (datetime and guid)
    """
    string = string.strip()
    if string.startswith("[") and string.endswith("]"):
        string = string[1:-1].strip()
        if not string:
            return []
        var = []
        items = _split_array_string(string) if vtype == ua.VariantType.LocalizedText else string.split(",")
        for s in items:
            s = s.strip()
            val = string_to_val(s, vtype)
            var.append(val)
        return var

    if vtype == ua.VariantType.Null:
        val = None
    elif vtype == ua.VariantType.Boolean:
        if string in ("True", "true", "on", "On", "1"):
            val = True
        else:
            val = False
    elif vtype in (ua.VariantType.SByte, ua.VariantType.Int16, ua.VariantType.Int32, ua.VariantType.Int64):
        if not string:
            val = 0
        else:
            val = int(string)
    elif vtype in (ua.VariantType.Byte, ua.VariantType.UInt16, ua.VariantType.UInt32, ua.VariantType.UInt64):
        if not string:
            val = 0
        else:
            val = int(string)
    elif vtype in (ua.VariantType.Float, ua.VariantType.Double):
        if not string:
            val = 0.0
        else:
            val = float(string)
    elif vtype == ua.VariantType.XmlElement:
        val = ua.XmlElement(string)
    elif vtype == ua.VariantType.String:
        val = string
    elif vtype == ua.VariantType.ByteString:
        val = string.encode(get_string_encoding(), errors="surrogateescape")
    elif vtype == ua.VariantType.NodeId:
        val = ua.NodeId.from_string(string)
    elif vtype == ua.VariantType.ExpandedNodeId:
        val = ua.ExpandedNodeId.from_string(string)
    elif vtype == ua.VariantType.QualifiedName:
        val = ua.QualifiedName.from_string(string)
    elif vtype == ua.VariantType.DateTime:
        val = parser.parse(string)
    elif vtype == ua.VariantType.LocalizedText:
        val = ua.LocalizedText.from_string(string)
    elif vtype == ua.VariantType.StatusCode:
        val = ua.StatusCode(string)
    elif vtype == ua.VariantType.Guid:
        val = uuid.UUID(string)
    elif isinstance(vtype, type) and issubclass(vtype, Enum):
        if string in vtype.__members__:
            val = vtype[string]
        else:
            try:
                enum_int = int(string)
            except ValueError:
                _, sep, tail = string.rpartition("_")
                if not sep:
                    raise ValueError(f"Unknown {vtype.__name__} enum value: {string!r}") from None
                enum_int = int(tail)
            val = vtype(enum_int)
    else:
        # FIXME: Some types are probably missing!
        raise NotImplementedError
    return val


def string_to_variant(string: str, vtype: ua.VariantType) -> ua.Variant:
    """
    convert back a string to an ua.Variant
    """
    return ua.Variant(string_to_val(string, vtype), vtype)


async def get_node_children(node: Node) -> list[Node]:
    """
    Get the node followed by all its descendants, recursively
    """
    nodes = [node]
    for child in await node.get_children():
        nodes.extend(await get_node_children(child))
    return nodes


async def get_node_subtypes(node: Node) -> list[Node]:
    """
    Get the node followed by all its subtypes, recursively
    """
    nodes = [node]
    for child in await node.get_children(refs=ua.NodeIds.HasSubtype):
        nodes.extend(await get_node_subtypes(child))
    return nodes


async def get_structure_fields(node: Node) -> list[ua.StructureField]:
    """
    Get the fields of the DataTypeDefinition of a structure DataType, an empty list if it has none
    """
    attr = await node.read_attribute(ua.AttributeIds.DataTypeDefinition, raise_on_bad_status=False)
    definition = attr.to_python()
    return definition.Fields if isinstance(definition, ua.StructureDefinition) else []


async def get_node_supertypes(node: Node, includeitself: bool = False, skipbase: bool = True) -> list[Node]:
    """
    return get all subtype parents of node recursive
    :param node: can be an ua.Node or ua.NodeId
    :param includeitself: include also node to the list
    :param skipbase don't include the toplevel one
    :returns list of ua.Node, top parent first
    """
    parents = []
    if includeitself:
        parents.append(node)
    parents.extend(await _get_node_supertypes(node))
    if skipbase and len(parents) > 1:
        parents = parents[:-1]
    return parents


async def _get_node_supertypes(node: Node) -> list[Node]:
    """
    recursive implementation of get_node_derived_from_types
    """
    basetypes = []
    parent = await get_node_supertype(node)
    if parent:
        basetypes.append(parent)
        basetypes.extend(await _get_node_supertypes(parent))

    return basetypes


async def get_node_supertype(node: Node) -> Node | None:
    """
    return node supertype or None
    """
    supertypes = await node.get_referenced_nodes(refs=ua.NodeIds.HasSubtype, direction=ua.BrowseDirection.Inverse)
    if supertypes:
        return supertypes[0]
    return None


async def is_subtype(node: Node, supertype: ua.NodeId) -> bool:
    """
    return if a node is a subtype of a specified nodeid
    """
    current: Node | None = node
    while current is not None:
        if current.nodeid == supertype:
            return True
        current = await get_node_supertype(current)
    return False


async def is_child_present(node: Node, bname: ua.QualifiedName) -> bool:
    """
    Return True if the node has a child with the browse name bname.
    """
    child_descs = await node.get_children_descriptions()
    for child_desc in child_descs:
        if child_desc.BrowseName == bname:
            return True
    return False


async def data_type_to_variant_type(dtype_node: Node) -> ua.VariantType:
    """
    Given a Node datatype, find out the variant type to encode
    data. This is not exactly straightforward...
    """
    base_id = (await get_base_data_type(dtype_node)).nodeid.Identifier
    if base_id == 29:
        # we have an enumeration, value is an Int32
        return ua.VariantType.Int32
    if base_id in [24, 26, 27, 28]:
        # BaseDataType, Number, Integer, UInteger -> Variant
        return ua.VariantType.Variant
    if not isinstance(base_id, int):
        raise ua.UaError(f"Base datatype of {dtype_node} has a non-numeric NodeId")
    return ua.VariantType(base_id)


async def get_base_data_type(datatype: Node) -> Node:
    """
    Looks up the base datatype of the provided datatype Node
    The base datatype is either:
    A primitive type (ns=0, i<=21) or a complex one (ns=0 i>21 and i<30) like Enum and Struct.

    Args:
        datatype: NodeId of a datype of a variable
    Returns:
        NodeId of datatype base or None in case base datype can not be determined
    """
    base: Node | None = datatype
    while base is not None:
        if base.nodeid.NamespaceIndex == 0 and isinstance(base.nodeid.Identifier, int) and base.nodeid.Identifier < 30:
            return base
        base = await get_node_supertype(base)
    raise ua.UaError(f"Datatype must be a subtype of builtin types {datatype!s}")


async def get_nodes_of_namespace(
    server: Server, namespaces: Sequence[str | int] | str | int | None = None
) -> list[Node]:
    """
    Get the nodes of one or more namespaces .
    Args:
        server: opc ua server to use
        namespaces: list of string uri or int indexes of the namespace to export
    Returns:
        List of nodes that are part of the provided namespaces
    """
    if namespaces is None:
        namespaces = []
    ns_available = await server.get_namespace_array()

    if not namespaces:
        namespaces = ns_available[1:]
    elif isinstance(namespaces, str | int):
        namespaces = [namespaces]

    # make sure all namespace are indexes (if needed, convert strings to indexes)
    namespace_indexes = [n if isinstance(n, int) else ns_available.index(n) for n in namespaces]

    # filter node is based on the provided namespaces and convert the nodeid to a node
    nodes = [
        server.get_node(nodeid)
        for nodeid in server.iserver.aspace.keys()
        if nodeid.NamespaceIndex != 0 and nodeid.NamespaceIndex in namespace_indexes
    ]
    return nodes


def get_default_value(uatype: ua.VariantType | str) -> Any:
    if isinstance(uatype, ua.VariantType):
        return ua.get_default_value(uatype)
    if hasattr(ua.VariantType, uatype):
        return ua.get_default_value(getattr(ua.VariantType, uatype))
    return getattr(ua, uatype)()


def data_type_to_string(dtype: ua.NodeId) -> str:
    # we could just display browse name of node, but it requires a query
    if dtype.NamespaceIndex == 0 and dtype.Identifier in ua.ObjectIdNames:
        string = ua.ObjectIdNames[dtype.Identifier]  # type: ignore[index]
    else:
        string = dtype.to_string()
    return string


def copy_dataclass_attr(dc_source: Any, dc_dest: Any) -> None:
    """
    Copy the common attributes of dc_source to dc_dest
    """
    common_params = set(f.name for f in fields(dc_source)) & set(f.name for f in fields(dc_dest))
    for c in common_params:
        setattr(dc_dest, c, getattr(dc_source, c))


def require_type(value: object, expected: type, name: str, hint: str) -> None:
    if not isinstance(value, expected):
        raise TypeError(f"{name} must be of type {expected.__name__}, got {type(value).__name__}: {hint}")


def require_nodeid(value: object, name: str) -> None:
    require_type(value, ua.NodeId, name, "use ua.NodeIds.X, ua.NodeId(...), ua.NodeId.from_string(text) or node.nodeid")


def require_ns_and_name(ns: object, name: object) -> None:
    hint = "pass a namespace index and a plain name, or a ua.NodeId and a ua.QualifiedName to the _with_id method"
    require_type(ns, int, "ns", hint)
    require_type(name, str, "name", hint)


def require_nodeid_and_bname(nodeid: object, bname: object) -> None:
    hint = "use ua.NodeId.from_string and ua.QualifiedName.from_string, or the method taking ns and name"
    require_type(nodeid, ua.NodeId, "nodeid", hint)
    require_type(bname, ua.QualifiedName, "bname", hint)
