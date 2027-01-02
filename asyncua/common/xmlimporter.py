"""
add nodes defined in XML to address space
format is the one from opc-ua specification
"""

from __future__ import annotations

import base64
import logging
import uuid
from collections.abc import Callable
from dataclasses import fields, is_dataclass, replace
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeAlias, TypeVar, get_type_hints

import asyncua
from asyncua import ua
from asyncua.common.structures104 import (
    load_basetype_alias_xml_import,
    load_custom_struct_xml_import,
    load_enum_xml_import,
)
from asyncua.common.utils import Buffer
from asyncua.ua.ua_binary import Primitives, struct_from_binary
from asyncua.ua.uatypes import (
    type_from_list,
    type_from_optional,
    type_is_list,
    type_is_optional,
    type_is_union,
    types_from_union,
)

from ..ua.uaerrors import UaError
from .ua_utils import get_structure_fields, string_to_val
from .xmlparser import ExtObj, NodeData, XMLParser, ua_type_to_python

if TYPE_CHECKING:
    from asyncua.client.ua_client import UaClient
    from asyncua.server.internal_session import InternalSession

_logger = logging.getLogger(__name__)

_NsT = TypeVar("_NsT", ua.NodeId, ua.QualifiedName)
_T = TypeVar("_T")


RefSpecKey: TypeAlias = tuple[ua.NodeId, ua.NodeId, ua.NodeId]


def _require(value: object, expected: type[_T]) -> _T:
    if not isinstance(value, expected):
        raise TypeError(f"Expected {expected.__name__} in XML node data, got {value!r}")
    return value


def _map_nested(values: list[Any], convert: Callable[[Any], Any]) -> list[Any]:
    return [_map_nested(value, convert) if isinstance(value, list) else convert(value) for value in values]


def _parse_version(version_string: str) -> list[int]:
    return [int(v) for v in version_string.split(".")]


class XmlImporter:
    def __init__(
        self,
        server: asyncua.Server | asyncua.Client,
        strict_mode: bool = True,
        auto_load_definitions: bool = True,
    ) -> None:
        """
        strict_mode: stop on an error, if False only an error message is logged,
                     but the import continues
        auto_load_definitions: auto generate code stubs on the fly for enum and structs
        """
        self.parser = XMLParser()
        self.session = server
        self.namespaces: dict[int, int] = {}  # dict[IndexInXml, IndexInServer]
        self.aliases: dict[str, ua.NodeId] = {}
        self._unmigrated_aliases: dict[str, str] = {}  # dict[name, nodeId string]
        self.refs: list[ua.AddReferencesItem] = []
        self._binary_encodings: set[ua.NodeId] = set()
        self.strict_mode = strict_mode
        self.auto_load_definitions = auto_load_definitions

    async def _map_namespaces(self) -> dict[int, int]:
        """
        creates a mapping between the namespaces in the xml file and in the server.
        if not present the namespace is registered.
        """
        xml_uris = self.parser.get_used_namespaces()

        # Check if first namespace is the standard namespace and
        # drop it, to prevent the following code from failing and
        # misplacing namespace index 1 (user namespace)
        # to namespace index 0 (server namespace)
        if xml_uris:
            if xml_uris[0] == "http://opcfoundation.org/UA/":
                xml_uris.pop(0)

        server_uris = await self.session.get_namespace_array()
        namespaces_map: dict[int, int] = {}
        for ns_index, ns_uri in enumerate(xml_uris):
            ns_index += 1  # since namespaces start at 1 in xml files
            if ns_uri in server_uris:
                namespaces_map[ns_index] = server_uris.index(ns_uri)
            else:
                ns_server_index = await self.session.register_namespace(ns_uri)
                namespaces_map[ns_index] = ns_server_index
        return namespaces_map

    def _map_aliases(self, aliases: dict[str, str]) -> dict[str, ua.NodeId]:
        """
        maps the import aliases to the correct namespaces
        """
        aliases_mapped = {}
        for alias, node_id in aliases.items():
            aliases_mapped[alias] = self._to_migrated_nodeid(node_id)
        return aliases_mapped

    async def _get_existing_model_in_namespace(self) -> list[dict[str, str]]:
        server_model_list = []
        server_namespaces_node = await self.session.nodes.namespaces.get_children()
        for model_node in server_namespaces_node:
            server_model_list.append(
                {
                    "ModelUri": await (await model_node.get_child_from_string("0:NamespaceUri")).read_value(),
                    "Version": await (await model_node.get_child_from_string("0:NamespaceVersion")).read_value(),
                    "PublicationDate": (
                        await (await model_node.get_child_from_string("0:NamespacePublicationDate")).read_value()
                    ).strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
            )
        return server_model_list

    async def _check_required_models(self) -> None:
        req_models = self.parser.list_required_models()
        if not req_models:
            return
        server_model_list = await self._get_existing_model_in_namespace()
        for model in server_model_list:
            for req_model in req_models[:]:
                if model["ModelUri"] == req_model["ModelUri"] and model["PublicationDate"] >= req_model.get(
                    "PublicationDate", ""
                ):
                    if "Version" in model and "Version" in req_model:
                        if _parse_version(model["Version"]) >= _parse_version(req_model["Version"]):
                            req_models.remove(req_model)
                    else:
                        req_models.remove(req_model)
        if req_models:
            for missing_model in req_models:
                _logger.warning(
                    "Model is missing: %s - Version: %s - PublicationDate: %s or newer",
                    missing_model["ModelUri"],
                    missing_model.get("Version"),
                    missing_model.get("PublicationDate"),
                )
            raise ValueError("Server doesn't satisfy required XML-Models. Import them first!")
        return

    async def _check_if_namespace_meta_information_is_added(self) -> None:
        """
        check if the NamespaceMetadata objects in server namespaces exists otherwise add them
        to prevent errors when other nodesets depend on this namespace.
        """
        descs = await self.session.nodes.namespaces.get_children_descriptions()
        ns_objs = [n.BrowseName.Name for n in descs]
        for uri, version, pub_date in self.parser.get_nodeset_namespaces():
            if uri not in ns_objs:
                idx = await self.session.register_namespace(uri)
                obj = await self.session.nodes.namespaces.add_object(idx, uri, ua.NodeIds.NamespaceMetadataType, False)
                ns_uri = await obj.get_child_from_string("0:NamespaceUri")
                await ns_uri.write_value(uri, ua.VariantType.String)
                ns_ver = await obj.get_child_from_string("0:NamespaceVersion")
                await ns_ver.write_value(version, ua.VariantType.String)
                ns_date = await obj.get_child_from_string("0:NamespacePublicationDate")
                await ns_date.write_value(pub_date)
                ns_subset = await obj.get_child_from_string("0:IsNamespaceSubset")
                await ns_subset.write_value(True)

    async def import_xml(self, xmlpath: str | Path) -> list[ua.NodeId]:
        """
        Import the nodes of an XML nodeset file and return their NodeIds.
        """
        _logger.info("Importing XML file %s", xmlpath)
        self.parser = XMLParser()
        await self.parser.parse(xmlpath)
        return await self._import()

    async def import_xml_string(self, xml: str) -> list[ua.NodeId]:
        """
        Import the nodes of an XML nodeset text and return their NodeIds.
        """
        self.parser = XMLParser()
        self.parser.parse_string(xml)
        return await self._import()

    async def _import(self) -> list[ua.NodeId]:
        await self._check_required_models()
        self.namespaces = await self._map_namespaces()
        _logger.info("namespace map: %s", self.namespaces)
        self._unmigrated_aliases = (
            self.parser.get_aliases()
        )  # these nodeids are not migrated to server namespace indexes
        self.aliases = self._map_aliases(
            self._unmigrated_aliases
        )  # these nodeids are already migrated to server namespace indexes
        self.refs = []
        dnodes = self.parser.get_node_datas()
        dnodes = self.make_objects(dnodes)
        self._binary_encodings = {
            _require(nd.nodeid, ua.NodeId)
            for nd in dnodes
            if _require(nd.browsename, ua.QualifiedName).Name == "Default Binary"
        }
        self._add_missing_parents(dnodes)
        self._use_reference_types_from_parents(dnodes)
        nodes_parsed = self._sort_nodes(dnodes)
        nodes = []
        for nodedata in nodes_parsed:  # self.parser:
            try:
                node = await self._add_node_data(nodedata, no_namespace_migration=True)
                nodes.append(node)
            except Exception as e:
                _logger.warning("failure adding node %s %s", nodedata, e)
                if self.strict_mode:
                    raise
        self.refs, remaining_refs = [], self.refs
        await self._add_references(remaining_refs)
        missing_nodes = await self._add_missing_reverse_references(nodes)
        if missing_nodes:
            _logger.warning("The following references exist, but the Nodes are missing: %s", missing_nodes)
        if self.refs:
            _logger.warning(
                "The following references could not be imported and are probably broken: %s",
                self.refs,
            )
        await self._check_if_namespace_meta_information_is_added()
        return nodes

    async def _add_missing_reverse_references(self, new_nodes: list[ua.NodeId]) -> set[ua.NodeId]:
        __unidirectional_types = {
            ua.ObjectIds.GuardVariableType,
            ua.ObjectIds.HasGuard,
            ua.ObjectIds.TransitionVariableType,
            ua.ObjectIds.StateMachineType,
            ua.ObjectIds.StateVariableType,
            ua.ObjectIds.TwoStateVariableType,
            ua.ObjectIds.StateType,
            ua.ObjectIds.TransitionType,
            ua.ObjectIds.FiniteTransitionVariableType,
            ua.ObjectIds.HasInterface,
        }
        dangling_refs_to_missing_nodes = set(new_nodes)

        node_reference_map: dict[RefSpecKey, ua.ReferenceDescription] = {}

        for new_node_id in new_nodes:
            node = self.session.get_node(new_node_id)
            node_ref_list: list[ua.ReferenceDescription] = await node.get_references()

            for ref in node_ref_list:
                dangling_refs_to_missing_nodes.discard(new_node_id)
                dangling_refs_to_missing_nodes.discard(ref.NodeId)

                if (
                    ref.ReferenceTypeId.NamespaceIndex != 0
                    or ref.ReferenceTypeId.Identifier not in __unidirectional_types
                ):
                    ref_key: RefSpecKey = (new_node_id, ref.NodeId, ref.ReferenceTypeId)
                    node_reference_map[ref_key] = ref

        for missing_node_id in dangling_refs_to_missing_nodes:
            _logger.warning("Node %s has no references, so it does not exist in Server!", missing_node_id)

        reference_fixes = []

        for ref_spec, ref in node_reference_map.items():
            source_node_id, target_node_id, ref_type = ref_spec
            reverse_ref_spec = (target_node_id, source_node_id, ref_type)
            if reverse_ref_spec not in node_reference_map:
                _logger.debug(
                    "Adding missing reference: %s <-> %s (%s)", target_node_id, source_node_id, ref.ReferenceTypeId
                )

                new_ref = ua.AddReferencesItem(
                    SourceNodeId=target_node_id,
                    TargetNodeId=source_node_id,
                    ReferenceTypeId=ref_type,
                    IsForward=(not ref.IsForward),
                )
                reference_fixes.append(new_ref)
        await self._add_references(reference_fixes)

        return dangling_refs_to_missing_nodes

    def _add_missing_parents(self, dnodes: list[NodeData]) -> None:
        missing = []
        childs: dict[str | ua.NodeId | None, tuple[str | ua.NodeId | None, str | ua.NodeId | None]] = {}
        for nd in dnodes:
            if not nd.parent or nd.parent == nd.nodeid:
                missing.append(nd)
            for ref in nd.refs:
                if ref.forward:
                    if ref.reftype in [self.session.nodes.HasComponent.nodeid, self.session.nodes.HasProperty.nodeid]:
                        # if a node has several links, the last one will win
                        if ref.target in childs:
                            _logger.warning(
                                "overwriting parent target %s, shouldbe fixed %s %s %s",
                                ref.target,
                                nd.nodeid,
                                ref.reftype,
                                childs[ref.target],
                            )
                        childs[ref.target] = (nd.nodeid, ref.reftype)
        for nd in missing:
            if nd.nodeid in childs:
                target, reftype = childs[nd.nodeid]
                nd.parent = target
                nd.parentlink = reftype

    @staticmethod
    def _use_reference_types_from_parents(dnodes: list[NodeData]) -> None:
        forward_refs: dict[tuple[str | ua.NodeId | None, str | ua.NodeId | None], str | ua.NodeId | None] = {}
        for nd in dnodes:
            for ref in nd.refs:
                if ref.forward:
                    forward_refs.setdefault((nd.nodeid, ref.target), ref.reftype)
        for nd in dnodes:
            if not nd.parent or any(not ref.forward and ref.target == nd.parent for ref in nd.refs):
                continue
            reftype = forward_refs.get((nd.parent, nd.nodeid))
            if reftype is not None:
                nd.parentlink = reftype

    async def _add_node_data(self, nodedata: NodeData, no_namespace_migration: bool = False) -> ua.NodeId:
        if nodedata.nodetype == "UAObject":
            node = await self.add_object(nodedata, no_namespace_migration)
        elif nodedata.nodetype == "UAObjectType":
            node = await self.add_object_type(nodedata, no_namespace_migration)
        elif nodedata.nodetype == "UAVariable":
            node = await self.add_variable(nodedata, no_namespace_migration)
        elif nodedata.nodetype == "UAVariableType":
            node = await self.add_variable_type(nodedata, no_namespace_migration)
        elif nodedata.nodetype == "UAReferenceType":
            node = await self.add_reference_type(nodedata, no_namespace_migration)
        elif nodedata.nodetype == "UADataType":
            node = await self.add_datatype(nodedata, no_namespace_migration)
        elif nodedata.nodetype == "UAMethod":
            node = await self.add_method(nodedata, no_namespace_migration)
        else:
            raise ValueError(f"Not implemented node type: {nodedata.nodetype} ")
        return node

    def _get_server(self) -> InternalSession | UaClient:
        if hasattr(self.session, "iserver"):
            return self.session.iserver.isession
        return self.session.uaclient

    async def _add_references(self, refs: list[ua.AddReferencesItem]) -> None:
        res = await self._get_server().add_references(refs)

        for sc, ref in zip(res, refs):
            if not sc.is_good():
                self.refs.append(ref)

    def make_objects(self, node_data: list[NodeData]) -> list[NodeData]:
        new_nodes = []
        for node_datum in node_data:
            node_datum.nodeid = self._to_migrated_nodeid(node_datum.nodeid)
            node_datum.browsename = self._migrate_ns(ua.QualifiedName.from_string(_require(node_datum.browsename, str)))
            if node_datum.parent:
                node_datum.parent = self._to_migrated_nodeid(node_datum.parent)
            if node_datum.parentlink:
                node_datum.parentlink = self._to_migrated_nodeid(node_datum.parentlink)
            if node_datum.typedef:
                node_datum.typedef = self._to_migrated_nodeid(node_datum.typedef)
            if node_datum.datatype:
                node_datum.datatype = self._to_migrated_nodeid(node_datum.datatype)
            new_nodes.append(node_datum)
            for ref in node_datum.refs:
                ref.reftype = self._to_migrated_nodeid(ref.reftype)
                ref.target = self._to_migrated_nodeid(ref.target)
            for field in node_datum.definitions:
                if field.datatype:
                    field.datatype = self._to_migrated_nodeid(field.datatype)
        return new_nodes

    def _migrate_ns(self, obj: _NsT) -> _NsT:
        """
        Check if the index of nodeid or browsename  given in the xml model file
        must be converted to an already existing namespace id based on the files
        namespace uri

        :returns: NodeId (str)
        """
        # Handle ns=1 without a namespace URI gracefully to not break previous behavior.
        # These nodes will be added to the local server namespace.
        if obj.NamespaceIndex > 1 and obj.NamespaceIndex not in self.namespaces:
            raise UaError(f"Namespace index '{obj.NamespaceIndex}' referenced by '{obj}' is not defined in xml")
        if obj.NamespaceIndex not in self.namespaces:
            return obj
        return replace(obj, NamespaceIndex=self.namespaces[obj.NamespaceIndex])

    def _migrate_value_ns(self, value: _NsT) -> _NsT:
        """
        Migrate the namespace index of a variable value, keeping an index that is not defined in the xml
        """
        if value.NamespaceIndex not in self.namespaces:
            return value
        return self._migrate_ns(value)

    def _get_add_node_item(self, obj: NodeData, no_namespace_migration: bool = False) -> ua.AddNodesItem:
        node = ua.AddNodesItem()
        node.NodeClass = getattr(ua.NodeClass, _require(obj.nodetype, str)[2:])
        if no_namespace_migration:
            node.RequestedNewNodeId = _require(obj.nodeid, ua.NodeId)
            node.BrowseName = _require(obj.browsename, ua.QualifiedName)
            if obj.parent and obj.parentlink:
                node.ParentNodeId = _require(obj.parent, ua.NodeId)
                node.ReferenceTypeId = _require(obj.parentlink, ua.NodeId)
            if obj.typedef:
                node.TypeDefinition = _require(obj.typedef, ua.NodeId)
        else:
            node.RequestedNewNodeId = self._migrate_ns(_require(obj.nodeid, ua.NodeId))
            node.BrowseName = self._migrate_ns(_require(obj.browsename, ua.QualifiedName))
            if obj.parent and obj.parentlink:
                node.ParentNodeId = self._migrate_ns(_require(obj.parent, ua.NodeId))
                node.ReferenceTypeId = self._migrate_ns(_require(obj.parentlink, ua.NodeId))
            if obj.typedef:
                node.TypeDefinition = self._migrate_ns(_require(obj.typedef, ua.NodeId))
        _logger.info(
            "Importing xml node (%s, %s) as (%s %s)",
            obj.browsename,
            obj.nodeid,
            node.BrowseName,
            node.RequestedNewNodeId,
        )
        return node

    def _to_migrated_nodeid(self, nodeid: ua.NodeId | str | None) -> ua.NodeId:
        nodeid = self._to_nodeid(nodeid)
        return self._migrate_ns(nodeid)

    def _to_nodeid(self, nodeid: ua.NodeId | str | None) -> ua.NodeId:
        if isinstance(nodeid, ua.NodeId):
            return nodeid
        if not nodeid:
            return ua.NodeId(ua.ObjectIds.String)
        if "=" in nodeid:
            return ua.NodeId.from_string(nodeid)
        if hasattr(ua.ObjectIds, nodeid):
            return ua.NodeId(getattr(ua.ObjectIds, nodeid))
        if nodeid in self._unmigrated_aliases:
            return ua.NodeId.from_string(self._unmigrated_aliases[nodeid])
        return ua.NodeId(getattr(ua.ObjectIds, nodeid))

    async def add_object(self, obj: NodeData, no_namespace_migration: bool = False) -> ua.NodeId:
        node = self._get_add_node_item(obj, no_namespace_migration)
        attrs = ua.ObjectAttributes()
        if obj.desc:
            attrs.Description = ua.LocalizedText(obj.desc)
        attrs.DisplayName = ua.LocalizedText(obj.displayname)
        attrs.EventNotifier = obj.eventnotifier
        node.NodeAttributes = attrs
        res = await self._get_server().add_nodes([node])
        await self._add_refs(obj)
        # do not verify these nodes because some nodesets contain invalid elements
        if (
            obj.displayname != "Default Binary"
            and obj.displayname != "Default XML"
            and obj.displayname != "Default JSON"
        ):
            res[0].StatusCode.check()
        return res[0].AddedNodeId

    async def add_object_type(self, obj: NodeData, no_namespace_migration: bool = False) -> ua.NodeId:
        node = self._get_add_node_item(obj, no_namespace_migration)
        attrs = ua.ObjectTypeAttributes()
        if obj.desc:
            attrs.Description = ua.LocalizedText(obj.desc)
        attrs.DisplayName = ua.LocalizedText(obj.displayname)
        attrs.IsAbstract = obj.abstract
        node.NodeAttributes = attrs
        res = await self._get_server().add_nodes([node])
        await self._add_refs(obj)
        res[0].StatusCode.check()
        return res[0].AddedNodeId

    async def add_variable(self, obj: NodeData, no_namespace_migration: bool = False) -> ua.NodeId:
        node = self._get_add_node_item(obj, no_namespace_migration)
        attrs = ua.VariableAttributes()
        if obj.desc:
            attrs.Description = ua.LocalizedText(obj.desc)
        attrs.DisplayName = ua.LocalizedText(obj.displayname)
        if obj.datatype is not None:
            attrs.DataType = _require(obj.datatype, ua.NodeId)
        if obj.value is not None:
            attrs.Value = await self._add_variable_value(
                obj,
            )
        if obj.rank:
            attrs.ValueRank = obj.rank
        if obj.accesslevel:
            attrs.AccessLevel = obj.accesslevel
        if obj.useraccesslevel:
            attrs.UserAccessLevel = obj.useraccesslevel
        if obj.minsample:
            attrs.MinimumSamplingInterval = obj.minsample
        if obj.dimensions:
            attrs.ArrayDimensions = obj.dimensions
        attrs.Historizing = obj.historizing
        node.NodeAttributes = attrs
        res = await self._get_server().add_nodes([node])
        await self._add_refs(obj)
        res[0].StatusCode.check()
        return res[0].AddedNodeId

    def _get_ext_class(self, name: str) -> type[Any]:
        if hasattr(ua, name):
            return getattr(ua, name)
        if name in self.aliases.keys():
            nodeid = self.aliases[name]
            class_type = ua.uatypes.get_extensionobject_class_type(nodeid)
            if class_type:
                return class_type
            raise Exception("Error no extension class registered ", name, nodeid)
        raise Exception("Error no alias found for extension class", name)

    async def _make_ext_obj(self, obj: ExtObj) -> Any:
        objname = obj.objname
        if objname is None:
            raise ValueError(f"ExtensionObject {obj.typeid} in XML has no Body")
        if objname == "ByteString":
            return await self._make_binary_ext_obj(obj)
        try:
            extclass = self._get_ext_class(objname)
        except Exception as exp:
            if self.auto_load_definitions:
                await (
                    self.session.load_data_type_definitions()
                )  # load new data type definitions since a customn class should be created
                extclass = self._get_ext_class(objname)
            else:
                raise exp
        resolved_types = get_type_hints(extclass, {"ua": ua})
        args: dict[str, Any] = {}
        for name, val in obj.body:
            if not isinstance(val, list):
                raise Exception(
                    "Error val should be a list, this is a python-asyncua bug",
                    name,
                    type(val),
                    val,
                )
            for attname, v in val:
                if attname != "EncodingMask":
                    # Skip Encoding Mask used for optional types
                    atttype = resolved_types[attname]
                    self._set_attr(atttype, args, attname, v)
        return extclass(**args)

    async def _make_binary_ext_obj(self, obj: ExtObj) -> Any:
        typeid = self._to_migrated_nodeid(obj.typeid)
        data = base64.b64decode(dict(obj.body).get("ByteString", ""))
        extclass = ua.get_extensionobject_class_type(typeid)
        if extclass is None and self.auto_load_definitions:
            await self.session.load_data_type_definitions()
            extclass = ua.get_extensionobject_class_type(typeid)
        if extclass is None:
            return ua.ExtensionObject(TypeId=typeid, Body=data)
        return struct_from_binary(extclass, Buffer(data))

    def _get_val_type(self, objclass: Any, attname: str) -> Any:
        for field in fields(objclass):
            if field.name == attname:
                return field.type
        raise UaError(f"Attribute '{attname}' defined in xml is not found in object '{objclass}'")

    def _set_attr(self, atttype: Any, fargs: dict[str, Any], attname: str, val: Any) -> None:
        # tow possible values:
        # either we get value directly
        # or a dict if it s an object or a list
        #
        if type_is_optional(atttype):
            atttype = type_from_optional(atttype)
        elif type_is_union(atttype):
            atttype = types_from_union(atttype)[0]
        if isinstance(val, str):
            if isinstance(atttype, type) and issubclass(atttype, Enum):
                fargs[attname] = string_to_val(val, atttype)
            else:
                fargs[attname] = ua_type_to_python(val, atttype.__name__)
            return
        # so we have either an object or a list...
        if type_is_list(atttype):
            atttype = type_from_list(atttype)
            my_list = []
            for vtype, v2 in val:
                if isinstance(v2, str):
                    if isinstance(atttype, type) and issubclass(atttype, Enum):
                        my_list.append(string_to_val(v2, atttype))
                    else:
                        my_list.append(ua_type_to_python(v2, vtype))
                elif vtype == "ExtensionObject":
                    my_list.append(v2)
                else:
                    item: dict[str, Any] = {}
                    self._set_attr(atttype, item, vtype, v2)
                    my_list.append(item[vtype])
            fargs[attname] = my_list

        elif issubclass(atttype, ua.NodeId):  # NodeId representation does not follow common rules!!
            for attname2, v2 in val:
                if attname2 == "Identifier":
                    if hasattr(ua.ObjectIds, v2):
                        obj2 = ua.NodeId(getattr(ua.ObjectIds, v2))
                    else:
                        obj2 = atttype.from_string(v2)
                    fargs[attname] = self._migrate_ns(obj2)
                    break
        elif issubclass(atttype, uuid.UUID):  # a Guid is encoded as <String>...</String> inside the field
            if val[0][0] != "String":
                raise ValueError(f"Expected a String element in Guid field {attname}, got {val}")
            fargs[attname] = uuid.UUID(val[0][1])
        elif issubclass(atttype, ua.StatusCode):  # a StatusCode is encoded as <Code>...</Code> inside the field
            if val[0][0] != "Code":
                raise ValueError(f"Expected a Code element in StatusCode field {attname}, got {val}")
            fargs[attname] = ua.StatusCode(ua_type_to_python(val[0][1], "UInt32"))
        elif is_dataclass(atttype):
            subargs: dict[str, Any] = {}
            for attname2, v2 in val:
                if attname2 != "EncodingMask":
                    # Skip Encoding Mask used for optional types
                    resolved_sub_type = get_type_hints(atttype, {"ua": ua})
                    sub_atttype = resolved_sub_type[attname2]
                    # sub_atttype = self._get_val_type(atttype, attname2)
                    self._set_attr(sub_atttype, subargs, attname2, v2)
            subargs.pop("Encoding", None)
            attval = atttype(**subargs)  # type: ignore[operator]
            fargs[attname] = self._migrate_value_ns(attval) if isinstance(attval, ua.QualifiedName) else attval
        else:
            raise RuntimeError(f"Could not handle type {atttype} of type {type(atttype)}")

    async def _make_ext_objs(self, objs: list[Any]) -> list[Any]:
        return [
            await self._make_ext_objs(obj) if isinstance(obj, list) else await self._make_ext_obj(obj) for obj in objs
        ]

    def _get_item_converter(self, vtype: str) -> Callable[[Any], Any] | None:
        converters: dict[str, Callable[[Any], Any]] = {
            "Guid": uuid.UUID,
            "LocalizedText": lambda item: ua.LocalizedText(Text=item["Text"], Locale=item["Locale"]),
            "NodeId": lambda item: self._migrate_value_ns(ua.NodeId.from_string(item)),
            "ExpandedNodeId": self._migrate_value_ns,
            "QualifiedName": self._migrate_value_ns,
        }
        if vtype in converters:
            return converters[vtype]
        if hasattr(Primitives, vtype) or vtype in ("XmlElement", "StatusCode"):
            return None
        return getattr(ua, vtype)

    async def _add_variable_value(self, obj: NodeData) -> ua.Variant:
        """
        Returns the value for a Variable based on the objects value type.
        """
        _logger.debug("Setting value with type %s and value %s", obj.valuetype, obj.value)
        valuetype = _require(obj.valuetype, str)
        if valuetype == "ListOfExtensionObject":
            return ua.Variant(await self._make_ext_objs(obj.value), ua.VariantType.ExtensionObject)
        if valuetype.startswith("ListOf"):
            vtype = valuetype[6:]
            convert = self._get_item_converter(vtype)
            values = obj.value if convert is None else _map_nested(obj.value, convert)
            return ua.Variant(values, getattr(ua.VariantType, vtype))
        if valuetype == "ExtensionObject":
            extobj = await self._make_ext_obj(obj.value)
            return ua.Variant(extobj, getattr(ua.VariantType, valuetype))
        if valuetype == "Guid":
            return ua.Variant(uuid.UUID(obj.value), getattr(ua.VariantType, valuetype))
        if valuetype == "LocalizedText":
            myargs = dict(obj.value)
            myargs.pop("Encoding", None)
            ltext = ua.LocalizedText(**dict(obj.value))
            return ua.Variant(ltext, ua.VariantType.LocalizedText)
        if valuetype == "NodeId":
            return ua.Variant.nodeid(self._migrate_value_ns(ua.NodeId.from_string(obj.value)))
        if valuetype in ["ExpandedNodeId", "QualifiedName"]:
            return ua.Variant.from_python(self._migrate_value_ns(obj.value))
        return ua.Variant(obj.value, getattr(ua.VariantType, valuetype))

    async def add_variable_type(self, obj: NodeData, no_namespace_migration: bool = False) -> ua.NodeId:
        node = self._get_add_node_item(obj, no_namespace_migration)
        attrs = ua.VariableTypeAttributes()
        if obj.desc:
            attrs.Description = ua.LocalizedText(obj.desc)
        attrs.DisplayName = ua.LocalizedText(obj.displayname)
        if obj.datatype is not None:
            attrs.DataType = _require(obj.datatype, ua.NodeId)
        if obj.value is not None:
            attrs.Value = await self._add_variable_value(
                obj,
            )
        if obj.rank:
            attrs.ValueRank = obj.rank
        if obj.abstract:
            attrs.IsAbstract = obj.abstract
        else:
            attrs.IsAbstract = False
        if obj.dimensions:
            attrs.ArrayDimensions = obj.dimensions
        node.NodeAttributes = attrs
        res = await self._get_server().add_nodes([node])
        await self._add_refs(obj)
        res[0].StatusCode.check()
        return res[0].AddedNodeId

    async def add_method(self, obj: NodeData, no_namespace_migration: bool = False) -> ua.NodeId:
        node = self._get_add_node_item(obj, no_namespace_migration)
        attrs = ua.MethodAttributes()
        if obj.desc:
            attrs.Description = ua.LocalizedText(obj.desc)
        attrs.DisplayName = ua.LocalizedText(obj.displayname)
        node.NodeAttributes = attrs
        res = await self._get_server().add_nodes([node])
        await self._add_refs(obj)
        res[0].StatusCode.check()
        return res[0].AddedNodeId

    async def add_reference_type(self, obj: NodeData, no_namespace_migration: bool = False) -> ua.NodeId:
        node = self._get_add_node_item(obj, no_namespace_migration)
        attrs = ua.ReferenceTypeAttributes()
        if obj.desc:
            attrs.Description = ua.LocalizedText(obj.desc)
        attrs.DisplayName = ua.LocalizedText(obj.displayname)
        if obj.inversename:
            attrs.InverseName = ua.LocalizedText(obj.inversename)
        if obj.abstract:
            attrs.IsAbstract = obj.abstract
        else:
            attrs.IsAbstract = False
        attrs.Symmetric = obj.symmetric
        node.NodeAttributes = attrs
        res = await self._get_server().add_nodes([node])
        await self._add_refs(obj)
        res[0].StatusCode.check()
        return res[0].AddedNodeId

    async def add_datatype(self, obj: NodeData, no_namespace_migration: bool = False) -> ua.NodeId:
        is_enum = False
        is_struct = False
        is_option_set = False
        option_set_encoding = None
        is_alias = False
        node = self._get_add_node_item(obj, no_namespace_migration)
        attrs = ua.DataTypeAttributes()
        if obj.desc:
            attrs.Description = ua.LocalizedText(obj.desc)
        attrs.DisplayName = ua.LocalizedText(obj.displayname)
        if obj.abstract:
            attrs.IsAbstract = obj.abstract
        else:
            attrs.IsAbstract = False
        if not obj.definitions and not (obj.has_definition and await self._is_structure(obj)):
            is_alias = True
        else:
            if obj.parent == self.session.nodes.enum_data_type.nodeid:
                attrs.DataTypeDefinition = self._get_edef(obj)
                is_enum = True
            elif obj.parent == self.session.nodes.base_structure_type.nodeid:
                attrs.DataTypeDefinition = await self._get_sdef(obj)
                is_struct = True
            else:
                parent_node = self.session.get_node(_require(obj.parent, ua.NodeId))
                path = await parent_node.get_path()
                if self.session.nodes.option_set_type in path:
                    # nodes below option_set_type are enums, not structs
                    attrs.DataTypeDefinition = self._get_edef(obj)
                    is_enum = True
                    is_option_set = True
                elif self.session.nodes.base_structure_type in path:
                    attrs.DataTypeDefinition = await self._get_sdef(obj)
                    is_struct = True
                elif (uinteger := self.session.get_node(ua.NodeIds.UInteger)) in path:
                    attrs.DataTypeDefinition = self._get_edef(obj)
                    is_enum = True
                    is_option_set = True
                    base_type = path[path.index(uinteger) + 1]
                    option_set_encoding = (await base_type.read_browse_name()).Name
                else:
                    _logger.warning(
                        "%s has datatypedefinition and path %s but we could not find out if this is a struct",
                        obj,
                        path,
                    )
        node.NodeAttributes = attrs
        res = await self._get_server().add_nodes([node])
        res[0].StatusCode.check()
        await self._add_refs(obj)
        if self.auto_load_definitions:
            if is_struct:
                await load_custom_struct_xml_import(node.RequestedNewNodeId, attrs)
            if is_enum:
                await load_enum_xml_import(node.RequestedNewNodeId, attrs, is_option_set, option_set_encoding)
            if is_alias:
                if node.ParentNodeId != ua.NodeId(ua.ObjectIds.Structure):
                    await load_basetype_alias_xml_import(
                        self.session, node.BrowseName.Name, node.RequestedNewNodeId, node.ParentNodeId
                    )
        return res[0].AddedNodeId

    async def _add_refs(self, obj: NodeData) -> None:
        if not obj.refs:
            return
        refs = []
        for data in obj.refs:
            ref = ua.AddReferencesItem()
            ref.IsForward = data.forward
            ref.ReferenceTypeId = _require(data.reftype, ua.NodeId)
            ref.SourceNodeId = _require(obj.nodeid, ua.NodeId)
            ref.TargetNodeId = _require(data.target, ua.NodeId)
            refs.append(ref)
        await self._add_references(refs)

    async def _is_structure(self, obj: NodeData) -> bool:
        path = await self.session.get_node(_require(obj.parent, ua.NodeId)).get_path()
        return self.session.nodes.base_structure_type in path and self.session.nodes.option_set_type not in path

    def _get_edef(self, obj: NodeData) -> ua.EnumDefinition:
        edef = ua.EnumDefinition()
        for field in obj.definitions:
            f = ua.EnumField()
            f.Name = field.name
            if field.dname:
                f.DisplayName = ua.LocalizedText(Text=field.dname)
            else:
                f.DisplayName = ua.LocalizedText(Text=field.name)
            f.Value = field.value
            f.Description = ua.LocalizedText(Text=field.desc)
            edef.Fields.append(f)
        return edef

    async def _get_sdef(self, obj: NodeData) -> ua.StructureDefinition:
        sdef = ua.StructureDefinition()
        if obj.parent:
            sdef.BaseDataType = _require(obj.parent, ua.NodeId)
        encodings = [
            _require(refdata.target, ua.NodeId)
            for refdata in obj.refs
            if refdata.reftype == self.session.nodes.HasEncoding.nodeid
        ]
        if encodings:
            sdef.DefaultEncodingId = next((enc for enc in encodings if enc in self._binary_encodings), encodings[0])
        for field in obj.definitions:
            f = ua.StructureField()
            f.Name = field.name
            f.DataType = _require(field.datatype, ua.NodeId)
            f.ValueRank = field.valuerank
            f.IsOptional = field.optional
            f.MaxStringLength = field.max_str_len
            if field.arraydim is None:
                f.ArrayDimensions = field.arraydim
            else:
                f.ArrayDimensions = [int(i) for i in field.arraydim.split(",")]
            f.Description = ua.LocalizedText(Text=field.desc)
            sdef.Fields.append(f)
        if obj.parent:
            listed = {f.Name for f in sdef.Fields}
            inherited = await get_structure_fields(self.session.get_node(sdef.BaseDataType))
            sdef.Fields = [f for f in inherited if f.Name not in listed] + sdef.Fields
        if obj.struct_type == "IsUnion":
            sdef.StructureType = ua.StructureType.Union
        elif obj.struct_type == "IsOptional" or any(f.IsOptional for f in sdef.Fields):
            sdef.StructureType = ua.StructureType.StructureWithOptionalFields
        else:
            sdef.StructureType = ua.StructureType.Structure
        return sdef

    def _sort_nodes(self, ndatas: list[NodeData]) -> list[NodeData]:
        """
        Sort the list of nodes according their parent node in order to respect
        the dependency between nodes. Also respect the datatypes used in variables

        :param nodes: list of NodeDataObjects
        :returns: list of sorted nodes
        """

        sorted_ndatas = []
        all_nodes = {data.nodeid: data for data in ndatas}
        sorted_nodes: dict[str | ua.NodeId | None, NodeData] = {}

        def add_to_sorted(nid: str | ua.NodeId | None, ndata: NodeData) -> None:
            # check if a node is a datatype, if fields are imported already
            for field in ndata.definitions:
                if field.datatype != nid and field.datatype in all_nodes:
                    if field.datatype not in sorted_nodes:
                        return
            sorted_ndatas.append(ndata)
            sorted_nodes[nid] = ndata

        # Type-class nodes do not require a resolved TypeDefinition before
        # themselves; only instance nodes need their typedef ordered first.
        # TwinCAT / Beckhoff NodeSet exports often attach a TypeDefinition
        # reference on UA*Type nodes that points at an instance of that type,
        # which forms a cycle under the instance rule (GH-1996).
        type_node_kinds = {
            "UAObjectType",
            "UAVariableType",
            "UADataType",
            "UAReferenceType",
        }

        last_len = 0
        while len(sorted_nodes) < len(ndatas):
            for nid, ndata in all_nodes.items():
                if nid in sorted_nodes:
                    continue
                if ndata.datatype is not None and ndata.datatype in all_nodes:
                    if ndata.datatype not in sorted_nodes:
                        continue
                if ndata.typedef is not None and ndata.typedef in all_nodes and ndata.nodetype not in type_node_kinds:
                    if ndata.typedef not in sorted_nodes:
                        continue
                if ndata.parent is None or ndata.parent not in all_nodes:
                    add_to_sorted(nid, ndata)
                else:
                    # Check if the nodes parent is already in the list of
                    # inserted nodes
                    if ndata.parent in sorted_nodes:
                        add_to_sorted(nid, ndata)
            if last_len == len(sorted_nodes):
                # When no change is found we are in an endless loop
                raise ValueError("Ordering of nodes is not possible")
            last_len = len(sorted_nodes)
        return sorted_ndatas
