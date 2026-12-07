from __future__ import annotations

import logging
from dataclasses import fields
from typing import Any

import asyncua
from asyncua import ua
from asyncua.common.session_interface import AbstractSession
from asyncua.ua.uaerrors import UaInvalidParameterError

from .node_factory import make_node

_logger = logging.getLogger(__name__)


async def copy_node(
    parent: asyncua.Node, node: asyncua.Node, nodeid: ua.NodeId | None = None, recursive: bool = True
) -> list[asyncua.Node]:
    """
    Copy a node or node tree as child of parent node
    """
    rdesc = await _rdesc_from_node(parent, node)
    if nodeid is None:
        nodeid = ua.NodeId(NamespaceIndex=node.nodeid.NamespaceIndex)
    added_nodeids = await _copy_node(parent.session, parent.nodeid, rdesc, nodeid, recursive)
    return [make_node(parent.session, nid) for nid in added_nodeids]


async def _copy_node(
    session: AbstractSession,
    parent_nodeid: ua.NodeId,
    rdesc: ua.ReferenceDescription,
    nodeid: ua.NodeId,
    recursive: bool,
) -> list[ua.NodeId]:
    addnode = ua.AddNodesItem()
    addnode.RequestedNewNodeId = nodeid
    addnode.BrowseName = rdesc.BrowseName
    addnode.ParentNodeId = parent_nodeid
    addnode.ReferenceTypeId = rdesc.ReferenceTypeId
    addnode.TypeDefinition = rdesc.TypeDefinition
    addnode.NodeClass = rdesc.NodeClass
    node_to_copy = make_node(session, rdesc.NodeId)
    attr_obj = getattr(ua, ua.NodeClass(rdesc.NodeClass).name + "Attributes")
    await _read_and_copy_attrs(node_to_copy, attr_obj(), addnode)
    res = (await session.add_nodes([addnode]))[0]
    res.StatusCode.check()
    added_nodes = [res.AddedNodeId]
    if recursive:
        descs = await node_to_copy.get_children_descriptions()
        for desc in descs:
            nodes = await _copy_node(
                session,
                res.AddedNodeId,
                desc,
                nodeid=ua.NodeId(NamespaceIndex=desc.NodeId.NamespaceIndex),
                recursive=True,
            )
            added_nodes.extend(nodes)

    return added_nodes


async def _rdesc_from_node(parent: asyncua.Node, node: asyncua.Node) -> ua.ReferenceDescription:
    results = await node.read_attributes(
        [
            ua.AttributeIds.NodeClass,
            ua.AttributeIds.BrowseName,
            ua.AttributeIds.DisplayName,
        ]
    )
    variants: list[ua.Variant] = []
    for res in results:
        assert res.StatusCode is not None
        res.StatusCode.check()
        if res.Value is None:
            raise UaInvalidParameterError("Value must not be None if the result is in Good status")
        variants.append(res.Value)
    nclass, qname, dname = (v.Value for v in variants)
    rdesc = ua.ReferenceDescription()
    rdesc.NodeId = node.nodeid
    rdesc.BrowseName = qname
    rdesc.DisplayName = dname
    rdesc.NodeClass = nclass
    if await parent.read_type_definition() == ua.NodeId(ua.ObjectIds.FolderType):
        rdesc.ReferenceTypeId = ua.NodeId(ua.ObjectIds.Organizes)
    else:
        rdesc.ReferenceTypeId = ua.NodeId(ua.ObjectIds.HasComponent)
    typedef = await node.read_type_definition()
    if typedef:
        rdesc.TypeDefinition = typedef
    return rdesc


async def _read_and_copy_attrs(node_type: asyncua.Node, struct: Any, addnode: ua.AddNodesItem) -> None:
    names = [
        f.name
        for f in fields(struct)
        if not f.name.startswith("_")
        and f.name
        not in (
            "BodyLength",
            "TypeId",
            "SpecifiedAttributes",
            "Encoding",
            "IsAbstract",
            "EventNotifier",
        )
    ]
    attrs = [getattr(ua.AttributeIds, name) for name in names]
    results = await node_type.read_attributes(attrs)
    for idx, name in enumerate(names):
        res = results[idx]
        assert res.StatusCode is not None
        if res.StatusCode.is_good():
            variant = res.Value
            if variant is None:
                raise UaInvalidParameterError("Value must not be None if the result is in Good status")
            if name == "Value":
                setattr(struct, name, variant)
            else:
                setattr(struct, name, variant.Value)
        else:
            _logger.warning(
                "Instantiate: while copying attributes from node type %s, attribute %s, statuscode is %s",
                str(node_type),
                str(name),
                str(res.StatusCode),
            )
    addnode.NodeAttributes = struct
