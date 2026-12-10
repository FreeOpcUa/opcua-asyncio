"""
High level functions to create nodes
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Sequence
from typing import Any

import asyncua
from asyncua import ua
from asyncua.common.session_interface import AbstractSession

from .instantiate_util import instantiate
from .node_factory import make_node
from .ua_utils import require_nodeid, require_nodeid_and_bname, require_ns_and_name, require_type

_logger = logging.getLogger(__name__)


def _server_assigned_ids(ns: int, name: str) -> tuple[ua.NodeId, ua.QualifiedName]:
    require_ns_and_name(ns, name)
    return ua.NodeId(0, ns), ua.QualifiedName(name, ns)


async def create_folder(parent: asyncua.Node, ns: int, name: str) -> asyncua.Node:
    """
    create a child folder; the server assigns its NodeId in namespace ns
    """
    return await create_folder_with_id(parent, *_server_assigned_ids(ns, name))


async def create_folder_with_id(parent: asyncua.Node, nodeid: ua.NodeId, bname: ua.QualifiedName) -> asyncua.Node:
    require_nodeid_and_bname(nodeid, bname)
    return make_node(
        parent.session, await _create_object(parent.session, parent.nodeid, nodeid, bname, ua.NodeIds.FolderType)
    )


async def create_object(
    parent: asyncua.Node,
    ns: int,
    name: str,
    objecttype: ua.NodeId | None = None,
    instantiate_optional: bool = True,
) -> asyncua.Node:
    """
    create a child object; the server assigns its NodeId in namespace ns
    if objecttype is given, the type node is instantiated including its child nodes
    """
    return await create_object_with_id(parent, *_server_assigned_ids(ns, name), objecttype, instantiate_optional)


async def create_object_with_id(
    parent: asyncua.Node,
    nodeid: ua.NodeId,
    bname: ua.QualifiedName,
    objecttype: ua.NodeId | None = None,
    instantiate_optional: bool = True,
) -> asyncua.Node:
    require_nodeid_and_bname(nodeid, bname)
    if objecttype is not None:
        objecttype_node = make_node(parent.session, objecttype)
        dname = ua.LocalizedText(bname.Name)
        nodes = await instantiate(
            parent, objecttype_node, nodeid, bname=bname, dname=dname, instantiate_optional=instantiate_optional
        )
        return nodes[0]
    return make_node(
        parent.session,
        await _create_object(parent.session, parent.nodeid, nodeid, bname, ua.NodeIds.BaseObjectType),
    )


async def create_property(
    parent: asyncua.Node,
    ns: int,
    name: str,
    value: Any,
    varianttype: ua.VariantType | None = None,
    datatype: ua.NodeId | None = None,
) -> asyncua.Node:
    """
    create a child property holding a python value; the server assigns its NodeId in namespace ns
    """
    return await create_property_with_id(
        parent,
        *_server_assigned_ids(ns, name),
        ua.Variant.from_python(value, varianttype),
        datatype,
    )


async def create_property_with_id(
    parent: asyncua.Node,
    nodeid: ua.NodeId,
    bname: ua.QualifiedName,
    value: ua.Variant,
    datatype: ua.NodeId | None = None,
) -> asyncua.Node:
    require_nodeid_and_bname(nodeid, bname)
    return make_node(
        parent.session,
        await _create_variable(parent.session, parent.nodeid, nodeid, bname, value, datatype=datatype, isproperty=True),
    )


async def create_variable(
    parent: asyncua.Node,
    ns: int,
    name: str,
    value: Any,
    varianttype: ua.VariantType | None = None,
    datatype: ua.NodeId | None = None,
) -> asyncua.Node:
    """
    create a child variable holding a python value; the server assigns its NodeId in namespace ns
    """
    return await create_variable_with_id(
        parent,
        *_server_assigned_ids(ns, name),
        ua.Variant.from_python(value, varianttype),
        datatype,
    )


async def create_variable_with_id(
    parent: asyncua.Node,
    nodeid: ua.NodeId,
    bname: ua.QualifiedName,
    value: ua.Variant,
    datatype: ua.NodeId | None = None,
) -> asyncua.Node:
    require_nodeid_and_bname(nodeid, bname)
    return make_node(
        parent.session,
        await _create_variable(
            parent.session, parent.nodeid, nodeid, bname, value, datatype=datatype, isproperty=False
        ),
    )


async def create_variable_type(parent: asyncua.Node, ns: int, name: str, datatype: ua.NodeId) -> asyncua.Node:
    """
    create a new variable type; the server assigns its NodeId in namespace ns
    """
    return await create_variable_type_with_id(parent, *_server_assigned_ids(ns, name), datatype)


async def create_variable_type_with_id(
    parent: asyncua.Node, nodeid: ua.NodeId, bname: ua.QualifiedName, datatype: ua.NodeId
) -> asyncua.Node:
    require_nodeid_and_bname(nodeid, bname)
    return make_node(
        parent.session, await _create_variable_type(parent.session, parent.nodeid, nodeid, bname, datatype)
    )


async def create_reference_type(
    parent: asyncua.Node,
    ns: int,
    name: str,
    symmetric: bool = True,
    inversename: str | None = None,
) -> asyncua.Node:
    """
    create a new reference type; the server assigns its NodeId in namespace ns
    """
    return await create_reference_type_with_id(parent, *_server_assigned_ids(ns, name), symmetric, inversename)


async def create_reference_type_with_id(
    parent: asyncua.Node,
    nodeid: ua.NodeId,
    bname: ua.QualifiedName,
    symmetric: bool = True,
    inversename: str | None = None,
) -> asyncua.Node:
    require_nodeid_and_bname(nodeid, bname)
    return make_node(
        parent.session,
        await _create_reference_type(parent.session, parent.nodeid, nodeid, bname, symmetric, inversename),
    )


async def create_object_type(parent: asyncua.Node, ns: int, name: str) -> asyncua.Node:
    """
    create a new object type; the server assigns its NodeId in namespace ns
    """
    return await create_object_type_with_id(parent, *_server_assigned_ids(ns, name))


async def create_object_type_with_id(parent: asyncua.Node, nodeid: ua.NodeId, bname: ua.QualifiedName) -> asyncua.Node:
    require_nodeid_and_bname(nodeid, bname)
    return make_node(parent.session, await _create_object_type(parent.session, parent.nodeid, nodeid, bname))


async def create_method(
    parent: asyncua.Node,
    ns: int,
    name: str,
    callback: Callable[..., Any],
    inputs: Sequence[ua.Argument] = (),
    outputs: Sequence[ua.Argument] = (),
) -> asyncua.Node:
    """
    create a child method, only possible on server side; the server assigns its NodeId in namespace ns
    inputs and outputs describe the arguments the method takes and returns.
    the callback receives the parent nodeid then the input variants and returns a list of variants
    """
    return await create_method_with_id(parent, *_server_assigned_ids(ns, name), callback, inputs, outputs)


async def create_method_with_id(
    parent: asyncua.Node,
    nodeid: ua.NodeId,
    bname: ua.QualifiedName,
    callback: Callable[..., Any],
    inputs: Sequence[ua.Argument] = (),
    outputs: Sequence[ua.Argument] = (),
) -> asyncua.Node:
    require_nodeid_and_bname(nodeid, bname)
    _logger.info("create_method %r", parent)
    return make_node(parent.session, await _create_method(parent, nodeid, bname, callback, inputs, outputs))


async def _create_object(
    session: AbstractSession,
    parentnodeid: ua.NodeId,
    nodeid: ua.NodeId,
    qname: ua.QualifiedName,
    objecttype: ua.NodeId,
) -> ua.NodeId:
    addnode = ua.AddNodesItem()
    addnode.RequestedNewNodeId = nodeid
    addnode.BrowseName = qname
    addnode.ParentNodeId = parentnodeid
    if await make_node(session, parentnodeid).read_type_definition() == ua.NodeId(ua.ObjectIds.FolderType):
        addnode.ReferenceTypeId = ua.NodeId(ua.ObjectIds.Organizes)
    else:
        addnode.ReferenceTypeId = ua.NodeId(ua.ObjectIds.HasComponent)
    addnode.NodeClass = ua.NodeClass.Object
    addnode.TypeDefinition = objecttype
    attrs = ua.ObjectAttributes()
    attrs.EventNotifier = 0
    attrs.Description = ua.LocalizedText(qname.Name)
    attrs.DisplayName = ua.LocalizedText(qname.Name)
    attrs.WriteMask = 0
    attrs.UserWriteMask = 0
    addnode.NodeAttributes = attrs
    results = await session.add_nodes([addnode])
    results[0].StatusCode.check()
    return results[0].AddedNodeId


async def _create_reference_type(
    session: AbstractSession,
    parentnodeid: ua.NodeId,
    nodeid: ua.NodeId,
    qname: ua.QualifiedName,
    symmetric: bool,
    inversename: str | None,
) -> ua.NodeId:
    addnode = ua.AddNodesItem()
    addnode.RequestedNewNodeId = nodeid
    addnode.BrowseName = qname
    addnode.NodeClass = ua.NodeClass.ReferenceType
    addnode.ParentNodeId = parentnodeid
    addnode.ReferenceTypeId = ua.NodeId(ua.ObjectIds.HasSubtype)
    attrs = ua.ReferenceTypeAttributes()
    attrs.IsAbstract = False
    attrs.Description = ua.LocalizedText(qname.Name)
    attrs.DisplayName = ua.LocalizedText(qname.Name)
    attrs.Symmetric = symmetric
    attrs.InverseName = ua.LocalizedText(inversename)
    attrs.UserWriteMask = 0
    addnode.NodeAttributes = attrs

    results = await session.add_nodes([addnode])
    results[0].StatusCode.check()
    return results[0].AddedNodeId


async def _create_object_type(
    session: AbstractSession,
    parentnodeid: ua.NodeId,
    nodeid: ua.NodeId,
    qname: ua.QualifiedName,
) -> ua.NodeId:
    addnode = ua.AddNodesItem()
    addnode.RequestedNewNodeId = nodeid
    addnode.BrowseName = qname
    addnode.ParentNodeId = parentnodeid
    addnode.ReferenceTypeId = ua.NodeId(ua.ObjectIds.HasSubtype)
    addnode.NodeClass = ua.NodeClass.ObjectType
    attrs = ua.ObjectTypeAttributes()
    attrs.IsAbstract = False
    attrs.Description = ua.LocalizedText(qname.Name)
    attrs.DisplayName = ua.LocalizedText(qname.Name)
    attrs.WriteMask = 0
    attrs.UserWriteMask = 0
    addnode.NodeAttributes = attrs
    results = await session.add_nodes([addnode])
    results[0].StatusCode.check()
    return results[0].AddedNodeId


async def _create_variable(
    session: AbstractSession,
    parentnodeid: ua.NodeId,
    nodeid: ua.NodeId,
    qname: ua.QualifiedName,
    var: ua.Variant,
    datatype: ua.NodeId | None = None,
    isproperty: bool = False,
) -> ua.NodeId:
    require_type(var, ua.Variant, "value", "use ua.Variant.from_python(value), or the method taking ns and name")
    if datatype is not None:
        require_nodeid(datatype, "datatype")
    addnode = ua.AddNodesItem()
    addnode.RequestedNewNodeId = nodeid
    addnode.BrowseName = qname
    addnode.NodeClass = ua.NodeClass.Variable
    addnode.ParentNodeId = parentnodeid
    if isproperty:
        addnode.ReferenceTypeId = ua.NodeId(ua.ObjectIds.HasProperty)
        addnode.TypeDefinition = ua.NodeId(ua.ObjectIds.PropertyType)
    else:
        addnode.ReferenceTypeId = ua.NodeId(ua.ObjectIds.HasComponent)
        addnode.TypeDefinition = ua.NodeId(ua.ObjectIds.BaseDataVariableType)
    attrs = ua.VariableAttributes()
    attrs.Description = ua.LocalizedText(qname.Name)
    attrs.DisplayName = ua.LocalizedText(qname.Name)
    if datatype:
        attrs.DataType = datatype
    else:
        attrs.DataType = _guess_datatype(var)

    attrs.Value = var
    if not isinstance(var.Value, list | tuple):
        attrs.ValueRank = ua.ValueRank.Scalar
        attrs.ArrayDimensions = None
    else:
        if var.Dimensions:
            attrs.ValueRank = len(var.Dimensions)
            attrs.ArrayDimensions = var.Dimensions
    attrs.WriteMask = 0
    attrs.UserWriteMask = 0
    attrs.Historizing = False
    attrs.AccessLevel = ua.AccessLevel.CurrentRead.mask
    attrs.UserAccessLevel = ua.AccessLevel.CurrentRead.mask
    addnode.NodeAttributes = attrs
    results = await session.add_nodes([addnode])
    results[0].StatusCode.check()
    return results[0].AddedNodeId


async def _create_variable_type(
    session: AbstractSession,
    parentnodeid: ua.NodeId,
    nodeid: ua.NodeId,
    qname: ua.QualifiedName,
    datatype: ua.NodeId,
    value: Any = None,
) -> ua.NodeId:
    require_nodeid(datatype, "datatype")
    addnode = ua.AddNodesItem()
    addnode.RequestedNewNodeId = nodeid
    addnode.BrowseName = qname
    addnode.NodeClass = ua.NodeClass.VariableType
    addnode.ParentNodeId = parentnodeid
    addnode.ReferenceTypeId = ua.NodeId(ua.ObjectIds.HasSubtype)
    # addnode.TypeDefinition = ua.NodeId(ua.ObjectIds.BaseDataVariableType)
    attrs = ua.VariableTypeAttributes()
    attrs.Description = ua.LocalizedText(qname.Name)
    attrs.DisplayName = ua.LocalizedText(qname.Name)
    attrs.DataType = datatype
    attrs.IsAbstract = False
    if value:
        attrs.Value = value
        if isinstance(value, list | tuple):
            attrs.ValueRank = ua.ValueRank.OneDimension
        else:
            attrs.ValueRank = ua.ValueRank.Scalar
    # attrs.ArrayDimensions = None
    attrs.WriteMask = 0
    attrs.UserWriteMask = 0
    addnode.NodeAttributes = attrs
    results = await session.add_nodes([addnode])
    results[0].StatusCode.check()
    return results[0].AddedNodeId


async def create_data_type(parent: asyncua.Node, ns: int, name: str, description: str | None = None) -> asyncua.Node:
    """
    create a new data type; the server assigns its NodeId in namespace ns
    """
    return await create_data_type_with_id(parent, *_server_assigned_ids(ns, name), description)


async def create_data_type_with_id(
    parent: asyncua.Node,
    nodeid: ua.NodeId,
    bname: ua.QualifiedName,
    description: str | None = None,
) -> asyncua.Node:
    require_nodeid_and_bname(nodeid, bname)
    addnode = ua.AddNodesItem()
    addnode.RequestedNewNodeId = nodeid
    addnode.BrowseName = bname
    addnode.NodeClass = ua.NodeClass.DataType
    addnode.ParentNodeId = parent.nodeid
    addnode.ReferenceTypeId = ua.NodeId(ua.ObjectIds.HasSubtype)
    # addnode.TypeDefinition = ua.NodeId(ua.ObjectIds.BaseDataVariableType) # No type definition for types
    attrs = ua.DataTypeAttributes()
    if description is None:
        attrs.Description = ua.LocalizedText(bname.Name)
    else:
        attrs.Description = ua.LocalizedText(description)
    attrs.DisplayName = ua.LocalizedText(bname.Name)
    attrs.WriteMask = 0
    attrs.UserWriteMask = 0
    attrs.IsAbstract = False  # True mean they cannot be instantiated
    addnode.NodeAttributes = attrs
    results = await parent.session.add_nodes([addnode])
    results[0].StatusCode.check()

    new_node_id = results[0].AddedNodeId

    # add reverse_reference
    aitem = ua.AddReferencesItem()
    aitem.SourceNodeId = new_node_id
    aitem.TargetNodeId = parent.nodeid
    aitem.ReferenceTypeId = ua.NodeId(ua.ObjectIds.HasSubtype)
    aitem.IsForward = False
    await parent.session.add_references([aitem])

    return make_node(parent.session, new_node_id)


async def create_encoding(parent: asyncua.Node, nodeid: ua.NodeId, bname: ua.QualifiedName) -> asyncua.Node:
    """
    Create a new encoding object to be instantiated in address space.
    """
    if bname.NamespaceIndex != 0:
        raise ua.UaError("Encoding QualigiedName index must be 0")
    return make_node(parent.session, await _create_encoding(parent.session, parent.nodeid, nodeid, bname))


async def _create_encoding(
    session: AbstractSession,
    parentnodeid: ua.NodeId,
    nodeid: ua.NodeId,
    bname: ua.QualifiedName,
) -> ua.NodeId:
    addnode = ua.AddNodesItem()
    addnode.RequestedNewNodeId = nodeid
    addnode.BrowseName = bname
    addnode.ParentNodeId = parentnodeid
    addnode.ReferenceTypeId = ua.NodeId(ua.ObjectIds.HasEncoding)
    addnode.NodeClass = ua.NodeClass.Object
    attrs = ua.ObjectAttributes()
    attrs.Description = ua.LocalizedText(bname.Name)
    attrs.DisplayName = ua.LocalizedText(bname.Name)
    attrs.WriteMask = 0
    attrs.UserWriteMask = 0
    attrs.EventNotifier = 0
    addnode.NodeAttributes = attrs
    results = await session.add_nodes([addnode])
    results[0].StatusCode.check()
    return results[0].AddedNodeId


async def _create_method(
    parent: asyncua.Node,
    nodeid: ua.NodeId,
    qname: ua.QualifiedName,
    callback: Callable[..., Any],
    inputs: Sequence[ua.Argument],
    outputs: Sequence[ua.Argument],
) -> ua.NodeId:
    for argument in [*inputs, *outputs]:
        require_type(argument, ua.Argument, "method argument", "use ua.Argument.scalar(ua.NodeIds.X)")
    addnode = ua.AddNodesItem()
    addnode.RequestedNewNodeId = nodeid
    addnode.BrowseName = qname
    addnode.NodeClass = ua.NodeClass.Method
    addnode.ParentNodeId = parent.nodeid
    addnode.ReferenceTypeId = ua.NodeId(ua.ObjectIds.HasComponent)
    # node.TypeDefinition = ua.NodeId(ua.ObjectIds.BaseObjectType)
    attrs = ua.MethodAttributes()
    attrs.Description = ua.LocalizedText(qname.Name)
    attrs.DisplayName = ua.LocalizedText(qname.Name)
    attrs.WriteMask = 0
    attrs.UserWriteMask = 0
    attrs.Executable = True
    attrs.UserExecutable = True
    addnode.NodeAttributes = attrs
    results = await parent.session.add_nodes([addnode])
    results[0].StatusCode.check()
    method = make_node(parent.session, results[0].AddedNodeId)
    if inputs:
        prob = await create_property_with_id(
            method,
            ua.NodeId(NamespaceIndex=method.nodeid.NamespaceIndex),
            ua.QualifiedName("InputArguments", 0),
            ua.Variant.array(ua.VariantType.ExtensionObject, inputs),
            datatype=ua.NodeIds.Argument,
        )
        await prob.set_modelling_rule(True)
    if outputs:
        prob = await create_property_with_id(
            method,
            ua.NodeId(NamespaceIndex=method.nodeid.NamespaceIndex),
            ua.QualifiedName("OutputArguments", 0),
            ua.Variant.array(ua.VariantType.ExtensionObject, outputs),
            datatype=ua.NodeIds.Argument,
        )
        await prob.set_modelling_rule(True)
    if hasattr(parent.session, "add_method_callback"):
        parent.session.add_method_callback(method.nodeid, callback)
    return results[0].AddedNodeId


def _guess_datatype(variant: ua.Variant) -> ua.NodeId:
    if variant.VariantType == ua.VariantType.ExtensionObject:
        if variant.Value is None:
            raise ua.UaError("Cannot guess DataType from Null ExtensionObject")
        if isinstance(variant.Value, list | tuple):
            if len(variant.Value) == 0:
                raise ua.UaError("Cannot guess DataType from Null ExtensionObject")
            extobj = variant.Value[0]
        else:
            extobj = variant.Value
        classname = extobj.__class__.__name__
        if hasattr(ua.ObjectIds, classname):
            return ua.NodeId(getattr(ua.ObjectIds, classname))
        if extobj.__class__ in ua.datatype_by_extension_object:
            return ua.datatype_by_extension_object[extobj.__class__]
        raise ua.UaError(f"Cannot guess DataType of {variant} of python type {type(variant)}")
    if variant.VariantType == ua.VariantType.Variant:
        return ua.NodeId(ua.ObjectIds.BaseDataType)
    return ua.NodeId(getattr(ua.ObjectIds, variant.VariantType.name))


async def delete_nodes(
    session: AbstractSession,
    nodes: Sequence[asyncua.Node],
    recursive: bool = False,
    delete_target_references: bool = True,
) -> tuple[list[asyncua.Node], list[ua.StatusCode]]:
    """
    Delete specified nodes. Optionally delete recursively all nodes with a
    downward hierachic references to the node
    return the list of deleted node and the result
    """
    require_type(nodes, Sequence, "nodes", "pass a list or tuple of nodes")
    nodestodelete: list[ua.DeleteNodesItem] = []
    if recursive:
        nodes = await _add_childs(nodes)
    for mynode in nodes:
        it = ua.DeleteNodesItem()
        it.NodeId = mynode.nodeid
        it.DeleteTargetReferences = delete_target_references
        nodestodelete.append(it)
    params = ua.DeleteNodesParameters()
    params.NodesToDelete = nodestodelete
    return list(nodes), await session.delete_nodes(params)


async def _add_childs(nodes: Iterable[asyncua.Node]) -> list[asyncua.Node]:
    results: list[asyncua.Node] = []
    for mynode in nodes:
        results += await _add_childs(await mynode.get_children())
        results += [mynode]
    return results
