"""
Instantiate a new node and its child nodes from a node type.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import asyncua
from asyncua import ua

from .copy_node_util import _rdesc_from_node, _read_and_copy_attrs
from .node_factory import make_node
from .session_interface import AbstractSession
from .ua_utils import get_node_supertypes, is_child_present, require_type

_logger = logging.getLogger(__name__)


async def is_abstract(node_type: asyncua.Node) -> bool:
    result = await node_type.read_attribute(ua.AttributeIds.IsAbstract)
    return result.Value.Value  # type: ignore[union-attr]


async def instantiate(
    parent: asyncua.Node,
    node_type: asyncua.Node,
    nodeid: ua.NodeId | None = None,
    bname: ua.QualifiedName | None = None,
    dname: ua.LocalizedText | None = None,
    ns: int = 0,
    instantiate_optional: bool = True,
) -> list[asyncua.Node]:
    """
    instantiate a node type under a parent node.
    nodeid and browse name of new node can be specified, or just namespace index
    If they exists children of the node type, such as components, variables and
    properties are also instantiated
    """
    hint = "use ua.NodeId.from_string and ua.QualifiedName.from_string"
    if nodeid is not None:
        require_type(nodeid, ua.NodeId, "nodeid", hint)
    if bname is not None:
        require_type(bname, ua.QualifiedName, "bname", hint)
    rdesc = await _rdesc_from_node(parent, node_type)
    rdesc.TypeDefinition = node_type.nodeid
    if rdesc.NodeClass in (
        ua.NodeClass.DataType,
        ua.NodeClass.ReferenceType,
        ua.NodeClass.ObjectType,
        ua.NodeClass.ReferenceType,
    ):
        # Only some nodes can be abstract
        abstract = await is_abstract(node_type)
        if abstract:
            raise ua.UaError(f"InstantiationError NodeId: {node_type.nodeid} is abstract and cant be instantiated!")
    if nodeid is None:
        nodeid = ua.NodeId(NamespaceIndex=ns)  # will trigger automatic node generation in namespace ns
    if bname is None:
        bname = rdesc.BrowseName

    nodeids = await _instantiate_node(
        parent.session,
        make_node(parent.session, rdesc.NodeId),
        parent.nodeid,
        rdesc,
        nodeid,
        bname,
        dname=dname,
        instantiate_optional=instantiate_optional,
    )
    return [make_node(parent.session, nid) for nid in nodeids]


async def _instantiate_node(
    session: AbstractSession,
    node_type: asyncua.Node,
    parentid: ua.NodeId,
    rdesc: ua.ReferenceDescription,
    nodeid: ua.NodeId,
    bname: ua.QualifiedName,
    dname: ua.LocalizedText | None = None,
    recursive: bool = True,
    instantiate_optional: bool = True,
    overridden: Sequence[asyncua.Node] = (),
    instances: dict[ua.NodeId, ua.NodeId] | None = None,
    organized: list[tuple[ua.NodeId, ua.ReferenceDescription]] | None = None,
) -> list[ua.NodeId]:
    """
    instantiate a node type under parent
    """
    is_root = instances is None
    instances = {} if instances is None else instances
    organized = [] if organized is None else organized
    addnode = ua.AddNodesItem()
    addnode.RequestedNewNodeId = nodeid
    addnode.BrowseName = bname
    addnode.ParentNodeId = parentid
    addnode.ReferenceTypeId = rdesc.ReferenceTypeId
    addnode.TypeDefinition = rdesc.TypeDefinition

    attributes: ua.NodeAttributes
    if rdesc.NodeClass in (ua.NodeClass.Object, ua.NodeClass.ObjectType):
        addnode.NodeClass = ua.NodeClass.Object
        attributes = ua.ObjectAttributes()
    elif rdesc.NodeClass in (ua.NodeClass.Variable, ua.NodeClass.VariableType):
        addnode.NodeClass = ua.NodeClass.Variable
        attributes = ua.VariableAttributes()
    elif rdesc.NodeClass in (ua.NodeClass.Method,):
        addnode.NodeClass = ua.NodeClass.Method
        attributes = ua.MethodAttributes()
    elif rdesc.NodeClass in (ua.NodeClass.DataType,):
        addnode.NodeClass = ua.NodeClass.DataType
        attributes = ua.DataTypeAttributes()
    else:
        _logger.error("Instantiate: Node class not supported: %s", rdesc.NodeClass)
        raise RuntimeError("Instantiate: Node class not supported")
    await _read_and_copy_attrs(node_type, attributes, addnode)
    if dname is not None:
        attributes.DisplayName = dname

    res = (await session.add_nodes([addnode]))[0]
    res.StatusCode.check()
    added_nodes = [res.AddedNodeId]
    for declaration in (node_type, *overridden):
        instances[declaration.nodeid] = res.AddedNodeId

    if recursive:
        parents = await get_node_supertypes(node_type, includeitself=True)
        for base in overridden:
            parents += await get_node_supertypes(base, includeitself=True)
        node = make_node(session, res.AddedNodeId)
        children = [await parent.get_children_descriptions() for parent in parents]
        for descs in children:
            for c_rdesc in descs:
                if c_rdesc.ReferenceTypeId == ua.NodeIds.Organizes:
                    organized.append((res.AddedNodeId, c_rdesc))
                    continue
                # skip items that already exists, prefer the 'lowest' one in object hierarchy
                if not await is_child_present(node, c_rdesc.BrowseName):
                    c_node_type = make_node(session, c_rdesc.NodeId)
                    refs = await c_node_type.get_referenced_nodes(refs=ua.NodeIds.HasModellingRule)
                    if not refs:
                        # spec says to ignore nodes without modelling rules
                        _logger.info(
                            "Instantiate: Skip node without modelling rule %s as part of %s",
                            c_rdesc.BrowseName,
                            addnode.BrowseName,
                        )
                        continue
                        # exclude nodes with optional ModellingRule if requested
                    if refs[0].nodeid in (
                        ua.NodeId(ua.ObjectIds.ModellingRule_Optional),
                        ua.NodeId(ua.ObjectIds.ModellingRule_OptionalPlaceholder),
                    ):
                        # instatiate optionals
                        if not instantiate_optional:
                            _logger.info(
                                "Instantiate: Skip optional node %s as part of %s",
                                c_rdesc.BrowseName,
                                addnode.BrowseName,
                            )
                            continue
                    c_overridden = [
                        make_node(session, d.NodeId)
                        for ds in children
                        for d in ds
                        if d.BrowseName == c_rdesc.BrowseName
                        and d.NodeId != c_rdesc.NodeId
                        and d.ReferenceTypeId != ua.NodeIds.Organizes
                    ]
                    # if root node being instantiated has a String NodeId, create the children with a String NodeId
                    if isinstance(res.AddedNodeId.Identifier, str):
                        inst_nodeid = res.AddedNodeId.Identifier + "." + c_rdesc.BrowseName.Name
                        nodeids = await _instantiate_node(
                            session,
                            c_node_type,
                            res.AddedNodeId,
                            c_rdesc,
                            nodeid=ua.NodeId(Identifier=inst_nodeid, NamespaceIndex=res.AddedNodeId.NamespaceIndex),
                            bname=c_rdesc.BrowseName,
                            instantiate_optional=instantiate_optional,
                            overridden=c_overridden,
                            instances=instances,
                            organized=organized,
                        )
                    else:
                        nodeids = await _instantiate_node(
                            session,
                            c_node_type,
                            res.AddedNodeId,
                            c_rdesc,
                            nodeid=ua.NodeId(NamespaceIndex=res.AddedNodeId.NamespaceIndex),
                            bname=c_rdesc.BrowseName,
                            instantiate_optional=instantiate_optional,
                            overridden=c_overridden,
                            instances=instances,
                            organized=organized,
                        )
                    added_nodes.extend(nodeids)
    if is_root:
        for org_parentid, c_rdesc in organized:
            org_parent = make_node(session, org_parentid)
            if await is_child_present(org_parent, c_rdesc.BrowseName):
                continue
            if c_rdesc.NodeId in instances:
                await org_parent.add_reference(instances[c_rdesc.NodeId], c_rdesc.ReferenceTypeId)
                continue
            c_node_type = make_node(session, c_rdesc.NodeId)
            refs = await c_node_type.get_referenced_nodes(refs=ua.NodeIds.HasModellingRule)
            optional = (ua.ObjectIds.ModellingRule_Optional, ua.ObjectIds.ModellingRule_OptionalPlaceholder)
            if not refs or (not instantiate_optional and refs[0].nodeid.Identifier in optional):
                continue
            name = c_rdesc.BrowseName.Name
            identifier = f"{org_parentid.Identifier}.{name}" if isinstance(org_parentid.Identifier, str) else 0
            added_nodes += await _instantiate_node(
                session,
                c_node_type,
                org_parentid,
                c_rdesc,
                nodeid=ua.NodeId(identifier, org_parentid.NamespaceIndex),
                bname=c_rdesc.BrowseName,
                instantiate_optional=instantiate_optional,
                instances=instances,
                organized=organized,
            )
    return added_nodes
