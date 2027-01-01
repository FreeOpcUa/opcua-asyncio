"""
from a list of nodes in the address space, build an XML file
format is the one from opc-ua specification
"""

from __future__ import annotations

import asyncio
import base64
import functools
import logging
import xml.etree.ElementTree as Et
from collections import OrderedDict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import fields, is_dataclass
from datetime import datetime
from enum import Enum, IntFlag
from pathlib import Path
from typing import Any, ClassVar

import asyncua
from asyncua import ua
from asyncua.ua.uaerrors import UaError
from asyncua.ua.uatypes import (
    type_from_list,
    type_from_optional,
    type_is_list,
    type_is_optional,
    type_is_union,
    type_string_from_type,
    types_from_union,
)

from .. import Node
from ..ua import object_ids as o_ids
from .ua_utils import get_base_data_type, get_structure_fields
from .utils import fields_with_resolved_types

_ABSTRACT_DATATYPES = {
    ua.NodeId(ua.ObjectIds.BaseDataType),
    ua.NodeId(ua.ObjectIds.Structure),
    ua.NodeId(ua.ObjectIds.Number),
    ua.NodeId(ua.ObjectIds.Integer),
    ua.NodeId(ua.ObjectIds.UInteger),
}


def _structure_datatype(value: Any) -> ua.NodeId:
    if type(value) in ua.datatype_by_extension_object:
        return ua.datatype_by_extension_object[type(value)]
    return ua.NodeId(getattr(ua.ObjectIds, type(value).__name__))


def _ns_idxs_of_value(value: Any) -> set[int]:
    if isinstance(value, ua.NodeId | ua.QualifiedName):
        return {value.NamespaceIndex}
    if isinstance(value, list | tuple):
        return {idx for item in value for idx in _ns_idxs_of_value(item)}
    if is_dataclass(value):
        return {idx for field in fields(value) for idx in _ns_idxs_of_value(getattr(value, field.name))}
    return set()


def _unwrap_field_type(field_type: Any) -> Any:
    if type_is_optional(field_type):
        field_type = type_from_optional(field_type)
    elif type_is_union(field_type):
        field_type = types_from_union(field_type)[0]
    if type_is_list(field_type):
        field_type = type_from_list(field_type)
    return field_type


class XmlExporter:
    """
    If it is required that for _extobj_to_etree members to the value should be written in a certain
    order it can be added to the dictionary below.
    """

    extobj_ordered_elements: ClassVar[dict[ua.NodeId, list[str]]] = {
        ua.NodeId(ua.ObjectIds.Argument): ["Name", "DataType", "ValueRank", "ArrayDimensions", "Description"]
    }

    def __init__(self, server: asyncua.Server | asyncua.Client, export_values: bool = False) -> None:
        """
        param: export_values: exports values from variants (CustomDataTypes are not support!)
        """
        self.logger = logging.getLogger(__name__)
        self.server = server
        self.aliases: dict[ua.NodeId, str] = {}
        self._addr_idx_to_xml_idx: dict[int, int] = {}

        node_write_attributes: OrderedDict[str, str] = OrderedDict()
        node_write_attributes["xmlns:xsi"] = "http://www.w3.org/2001/XMLSchema-instance"
        node_write_attributes["xmlns:uax"] = "http://opcfoundation.org/UA/2008/02/Types.xsd"
        node_write_attributes["xmlns:xsd"] = "http://www.w3.org/2001/XMLSchema"
        node_write_attributes["xmlns"] = "http://opcfoundation.org/UA/2011/03/UANodeSet.xsd"

        self.etree: Et.ElementTree[Et.Element] = Et.ElementTree(Et.Element("UANodeSet", node_write_attributes))
        self._export_values = export_values
        if self._export_values:
            self.logger.warning("Exporting values of variables is limited and can result in invalid xmls.")

    async def build_etree(self, node_list: Iterable[Node], add_all_namespaces: bool = False) -> None:
        """
        Create an XML etree object from a list of nodes;
        Namespaces used by nodes are always exported for consistency.
        Args:
            node_list: list of Node objects for export
            add_all_namespaces: if true export all server namespaces no matter which are used.
        Returns:
        """
        self.logger.info("Building XML etree")

        await self._add_namespaces(node_list, add_all_namespaces)
        # add all nodes in the list to the XML etree
        for node in node_list:
            await self.node_to_etree(node)
        # add aliases to the XML etree
        self._add_alias_els()

    def _chunked_iterable(self, iterable: Sequence[Node], chunk_size: int) -> Iterator[Sequence[Node]]:
        """Yield successive chunk_size chunks from iterable."""
        for i in range(0, len(iterable), chunk_size):
            yield iterable[i : i + chunk_size]

    async def build_etree_chunked(
        self, node_list: Sequence[Node], add_all_namespaces: bool = False, chunk_size: int = 500
    ) -> None:
        """
        Create an XML etree object from a list of nodes in chunks to prevent a server-overload because of the mass requests;
        Namespaces used by nodes are always exported for consistency.
        Args:
            node_list: list of Node objects for export
            add_all_namespaces: if true export all server namespaces no matter which are used.
        Returns:
        """
        self.logger.info("Building XML etree chunked")

        await self._add_namespaces(node_list, add_all_namespaces)
        # add all nodes in the list to the XML etree
        for i, chunk in enumerate(self._chunked_iterable(node_list, chunk_size)):
            if isinstance(self.server, asyncua.Client):
                await self.server.disconnect()
                await self.server.connect()
            # add all nodes in the list to the XML etree
            for node in chunk:
                await self.node_to_etree(node)

        # add aliases to the XML etree
        self._add_alias_els()

    async def _add_namespaces(self, nodes: Iterable[Node], add_all_namespaces: bool = False) -> None:
        if add_all_namespaces:
            # add all namespaces
            ns_array = await self.server.get_namespace_array()
            self._addr_idx_to_xml_idx = {count: count for count in range(len(ns_array))}
            # write namespaces to xml
            self._add_namespace_uri_els(ns_array)
        else:
            ns_array = await self.server.get_namespace_array()
            idxs = await self._get_ns_idxs_of_nodes(nodes, len(ns_array))

            # now create a dict of idx_in_address_space to idx_in_exported_file
            self._addr_idx_to_xml_idx = self._make_idx_dict(idxs, ns_array)
            ns_to_export = [ns_array[i] for i in sorted(list(self._addr_idx_to_xml_idx.keys())) if i != 0]
            # write namespaces to xml
            self._add_namespace_uri_els(ns_to_export)

    def _make_idx_dict(self, idxs: list[int], ns_array: list[str]) -> dict[int, int]:
        idxs.sort()
        addr_idx_to_xml_idx = {0: 0}
        for xml_idx, addr_idx in enumerate(idxs):
            if addr_idx >= len(ns_array):
                raise UaError(f"Namespace index '{addr_idx}' is not present in the namespace array")
            addr_idx_to_xml_idx[addr_idx] = xml_idx + 1
        return addr_idx_to_xml_idx

    async def _get_ns_idxs_of_nodes(self, nodes: Iterable[Node], ns_count: int) -> list[int]:
        """
        get a list of all indexes used or references by nodes, or by their values when these are exported
        """
        idxs: list[int] = []
        for node in nodes:
            node_idxs = [node.nodeid.NamespaceIndex]
            try:
                node_idxs.append((await node.read_browse_name()).NamespaceIndex)
            except UaError:
                self.logger.exception("Error retrieving browse name of node %s", node)
                raise

            for ref in await node.get_references():
                node_idxs.append(ref.NodeId.NamespaceIndex)
                node_idxs.append(ref.ReferenceTypeId.NamespaceIndex)
            if node.nodeid.NamespaceIndex != 0:
                try:
                    node_idxs.append((await node.read_data_type()).NamespaceIndex)
                except ua.UaStatusCodeError:
                    pass
                else:
                    if self._export_values or await node.read_node_class() is ua.NodeClass.VariableType:
                        value = (await node.read_data_value(raise_on_bad_status=False)).Value
                        node_idxs.extend(i for i in _ns_idxs_of_value(value) if i < ns_count)
            node_idxs = list(set(node_idxs))  # remove duplicates
            for i in node_idxs:
                if i != 0 and i not in idxs:
                    idxs.append(i)
        return idxs

    def _add_idxs_from_uris(self, idxs: list[int], uris: list[str], ns_array: list[str]) -> None:
        for uri in uris:
            if uri in ns_array:
                i = ns_array.index(uri)
                if i not in idxs:
                    idxs.append(i)

    async def write_xml(self, xmlpath: str | Path, pretty: bool = True) -> None:
        """
        Write the XML etree in the exporter object to a file
        Args:
            xmlpath: string representing the path/file name
            pretty: add spaces and newlines, to be more readable
        Returns:
        """
        # try to write the XML etree to a file
        self.logger.info("Exporting XML file to %s", xmlpath)
        if pretty:
            Et.indent(self.etree.getroot())
        func = functools.partial(self.etree.write, xmlpath, encoding="utf-8", xml_declaration=True)
        await asyncio.get_running_loop().run_in_executor(None, func)

    def dump_etree(self) -> None:
        """
        Dump etree to console for debugging
        Returns:
        """
        self.logger.info("Dumping XML etree to console")
        Et.dump(self.etree)

    async def node_to_etree(self, node: Node) -> None:
        """
        Add the necessary XML sub elements to the etree for exporting the node
        Args:
            node: Node object which will be added to XML etree

        Returns:
        """
        node_class = await node.read_node_class()

        if node_class is ua.NodeClass.Object:
            await self.add_etree_object(node)
        elif node_class is ua.NodeClass.ObjectType:
            await self.add_etree_object_type(node)
        elif node_class is ua.NodeClass.Variable:
            await self.add_etree_variable(node)
        elif node_class is ua.NodeClass.VariableType:
            await self.add_etree_variable_type(node)
        elif node_class is ua.NodeClass.ReferenceType:
            await self.add_etree_reference_type(node)
        elif node_class is ua.NodeClass.DataType:
            await self.add_etree_datatype(node)
        elif node_class is ua.NodeClass.Method:
            await self.add_etree_method(node)
        else:
            self.logger.info("Exporting node class not implemented: %s ", node_class)

    def _add_sub_el(self, el: Et.Element, name: str, text: str | None) -> Et.Element:
        child_el = Et.SubElement(el, name)
        child_el.text = text
        return child_el

    def _node_to_string(self, nodeid: ua.NodeId | Node) -> str:
        if not isinstance(nodeid, ua.NodeId):
            nodeid = nodeid.nodeid

        if nodeid.NamespaceIndex in self._addr_idx_to_xml_idx:
            nodeid = ua.NodeId(nodeid.Identifier, NamespaceIndex=self._addr_idx_to_xml_idx[nodeid.NamespaceIndex])
        return nodeid.to_string()

    def _bname_to_string(self, bname: ua.QualifiedName) -> str:
        if bname.NamespaceIndex in self._addr_idx_to_xml_idx:
            bname = ua.QualifiedName(Name=bname.Name, NamespaceIndex=self._addr_idx_to_xml_idx[bname.NamespaceIndex])
        return bname.to_string()

    async def _add_node_common(self, nodetype: str, node: Node) -> Et.Element:
        browsename = await node.read_browse_name()
        nodeid = node.nodeid
        parent = await node.get_parent()
        displayname = (await node.read_display_name()).Text
        try:
            description = await node.read_description()
            desc = description.Text if description else None
        except ua.uaerrors.BadAttributeIdInvalid:
            desc = None
        node_el = Et.SubElement(self.etree.getroot(), nodetype)
        node_el.attrib["NodeId"] = self._node_to_string(nodeid)
        node_el.attrib["BrowseName"] = self._bname_to_string(browsename)
        if parent is not None:
            node_class = await node.read_node_class()
            if node_class in (ua.NodeClass.Object, ua.NodeClass.Variable, ua.NodeClass.Method):
                node_el.attrib["ParentNodeId"] = self._node_to_string(parent)
        self._add_sub_el(node_el, "DisplayName", displayname)
        if desc not in (None, ""):
            self._add_sub_el(node_el, "Description", desc)
        # FIXME: add WriteMask and UserWriteMask
        await self._add_ref_els(node_el, node)
        return node_el

    async def add_etree_object(self, node: Node) -> None:
        """
        Add a UA object element to the XML etree
        """
        obj_el = await self._add_node_common("UAObject", node)
        event_notifier = (await node.read_attribute(ua.AttributeIds.EventNotifier)).to_python()
        if event_notifier != 0:
            obj_el.attrib["EventNotifier"] = str(event_notifier)

    async def add_etree_object_type(self, node: Node) -> None:
        """
        Add a UA object type element to the XML etree
        """
        obj_el = await self._add_node_common("UAObjectType", node)
        abstract = (await node.read_attribute(ua.AttributeIds.IsAbstract)).to_python()
        if abstract:
            obj_el.attrib["IsAbstract"] = "true"

    async def add_variable_common(self, node: Node, el: Et.Element, export_value: bool) -> None:
        dtype = await node.read_data_type()
        if dtype.NamespaceIndex == 0 and isinstance(dtype.Identifier, int) and dtype.Identifier in o_ids.ObjectIdNames:
            dtype_name = o_ids.ObjectIdNames[dtype.Identifier]
            self.aliases[dtype] = dtype_name
        else:
            dtype_name = self._node_to_string(dtype)
        try:
            rank = await node.read_value_rank()
            if rank != -1:
                el.attrib["ValueRank"] = str(int(rank))
        except ua.uaerrors.BadAttributeIdInvalid:
            pass

        dim = (await node.read_attribute(ua.AttributeIds.ArrayDimensions, raise_on_bad_status=False)).to_python()
        if dim:
            el.attrib["ArrayDimensions"] = ",".join([str(i) for i in dim])
        el.attrib["DataType"] = dtype_name
        if export_value:
            await self.value_to_etree(el, dtype_name, dtype, node)

    async def add_etree_variable(self, node: Node) -> None:
        """
        Add a UA variable element to the XML etree
        """
        var_el = await self._add_node_common("UAVariable", node)
        await self.add_variable_common(node, var_el, self._export_values)

        accesslevel = (await node.read_attribute(ua.AttributeIds.AccessLevel)).to_python()
        useraccesslevel = (await node.read_attribute(ua.AttributeIds.UserAccessLevel)).to_python()

        # We only write these values if they are different from defaults
        # Not sure where default is defined....
        if accesslevel not in (0, ua.AccessLevel.CurrentRead.mask):
            var_el.attrib["AccessLevel"] = str(accesslevel)
        if useraccesslevel != accesslevel or useraccesslevel not in (0, ua.AccessLevel.CurrentRead.mask):
            var_el.attrib["UserAccessLevel"] = str(useraccesslevel)

        min_sampling = (
            await node.read_attribute(ua.AttributeIds.MinimumSamplingInterval, raise_on_bad_status=False)
        ).to_python()
        if min_sampling:
            var_el.attrib["MinimumSamplingInterval"] = str(min_sampling)
        if (await node.read_attribute(ua.AttributeIds.Historizing)).to_python():
            var_el.attrib["Historizing"] = "true"

    async def add_etree_variable_type(self, node: Node) -> None:
        """
        Add a UA variable type element to the XML etree
        """
        var_el = await self._add_node_common("UAVariableType", node)
        await self.add_variable_common(node, var_el, True)
        if (await node.read_attribute(ua.AttributeIds.IsAbstract)).to_python():
            var_el.attrib["IsAbstract"] = "true"

    async def add_etree_method(self, node: Node) -> None:
        obj_el = await self._add_node_common("UAMethod", node)
        if (await node.read_attribute(ua.AttributeIds.Executable)).to_python() is False:
            obj_el.attrib["Executable"] = "false"
        if (await node.read_attribute(ua.AttributeIds.UserExecutable)).to_python() is False:
            obj_el.attrib["UserExecutable"] = "false"

    async def add_etree_reference_type(self, obj: Node) -> None:
        obj_el = await self._add_node_common("UAReferenceType", obj)
        # the UANodeSet schema defaults both attributes to false
        if (await obj.read_attribute(ua.AttributeIds.IsAbstract)).to_python():
            obj_el.attrib["IsAbstract"] = "true"
        if (await obj.read_attribute(ua.AttributeIds.Symmetric)).to_python():
            obj_el.attrib["Symmetric"] = "true"
        inverse_name = (await obj.read_attribute(ua.AttributeIds.InverseName, raise_on_bad_status=False)).to_python()
        if inverse_name is not None and inverse_name.Text is not None:
            self._add_sub_el(obj_el, "InverseName", inverse_name.Text)

    async def add_etree_datatype(self, obj: Node) -> None:
        """
        Add a UA data type element to the XML etree
        """
        obj_el = await self._add_node_common("UADataType", obj)
        sdef = (await obj.read_attribute(ua.AttributeIds.DataTypeDefinition, raise_on_bad_status=False)).to_python()
        if sdef:
            # FIXME: can probably get that name somewhere else
            bname = (await obj.read_attribute(ua.AttributeIds.BrowseName)).to_python()
            sdef_el = Et.SubElement(obj_el, "Definition")
            sdef_el.attrib["Name"] = bname.Name
            if isinstance(sdef, ua.StructureDefinition):
                if sdef.StructureType == ua.StructureType.Union:
                    sdef_el.attrib["IsUnion"] = "true"
                elif sdef.StructureType == ua.StructureType.StructureWithOptionalFields:
                    sdef_el.attrib["IsOptional"] = "true"
                base_fields = await get_structure_fields(self.server.get_node(sdef.BaseDataType))
                inherited = {field.Name for field in base_fields}
                own_fields = [field for field in sdef.Fields if field.Name not in inherited]
                self._structure_fields_to_etree(sdef_el, own_fields or sdef.Fields)
            elif isinstance(sdef, ua.EnumDefinition):
                self._enum_fields_to_etree(sdef_el, sdef)
            else:
                self.logger.warning("Unknown DataTypeSpecification element: %s", sdef)

    def _structure_fields_to_etree(self, sdef_el: Et.Element, struct_fields: list[ua.StructureField]) -> None:
        for field in struct_fields:
            field_el = Et.SubElement(sdef_el, "Field")
            field_el.attrib["Name"] = field.Name or ""
            field_el.attrib["DataType"] = self._node_to_string(field.DataType)
            if field.ValueRank != -1:
                field_el.attrib["ValueRank"] = str(int(field.ValueRank))
            if field.ArrayDimensions:
                field_el.attrib["ArrayDimensions"] = ", ".join([str(i) for i in field.ArrayDimensions])
            if field.IsOptional:
                field_el.attrib["IsOptional"] = "true"
            if field.Description and field.Description.Text not in (None, ""):
                self._add_sub_el(field_el, "Description", field.Description.Text)

    def _enum_fields_to_etree(self, sdef_el: Et.Element, sdef: ua.EnumDefinition) -> None:
        for field in sdef.Fields:
            field_el = Et.SubElement(sdef_el, "Field")
            field_el.attrib["Name"] = field.Name or ""
            field_el.attrib["Value"] = str(field.Value)
            if field.Description and field.Description.Text not in (None, ""):
                self._add_sub_el(field_el, "Description", field.Description.Text)

    def _add_namespace_uri_els(self, uris: list[str]) -> None:
        nuris_el = Et.Element("NamespaceUris")
        for uri in uris:
            self._add_sub_el(nuris_el, "Uri", uri)
        self.etree.getroot().insert(0, nuris_el)

    def _add_alias_els(self) -> None:
        aliases_el = Et.Element("Aliases")
        ordered_keys = list(self.aliases.keys())
        ordered_keys.sort()
        for nodeid in ordered_keys:
            name = self.aliases[nodeid]
            ref_el = Et.SubElement(aliases_el, "Alias", Alias=name)
            ref_el.text = self._node_to_string(nodeid)
        # insert behind the namespace element
        self.etree.getroot().insert(1, aliases_el)

    async def _add_ref_els(self, parent_el: Et.Element, obj: Node) -> None:
        refs = await obj.get_references()
        refs_el = Et.SubElement(parent_el, "References")
        for ref in refs:
            if (
                ref.ReferenceTypeId.NamespaceIndex == 0
                and isinstance(ref.ReferenceTypeId.Identifier, int)
                and ref.ReferenceTypeId.Identifier in o_ids.ObjectIdNames
            ):
                ref_name = o_ids.ObjectIdNames[ref.ReferenceTypeId.Identifier]
            else:
                ref_name = self._node_to_string(ref.ReferenceTypeId)
            ref_el = Et.SubElement(refs_el, "Reference")
            ref_el.attrib["ReferenceType"] = ref_name
            if not ref.IsForward:
                ref_el.attrib["IsForward"] = "false"
            ref_el.text = self._node_to_string(ref.NodeId)

            self.aliases[ref.ReferenceTypeId] = ref_name

    async def member_to_etree(self, el: Et.Element, name: str, dtype: ua.NodeId, val: Any) -> None:
        member_el = Et.SubElement(el, "uax:" + name)
        if isinstance(val, list | tuple):
            for v in val:
                if dtype.NamespaceIndex != 0 and is_dataclass(v):
                    await self._all_fields_to_etree(Et.SubElement(member_el, "uax:" + type(v).__name__), v)
                    continue
                if (
                    dtype.NamespaceIndex == 0
                    and isinstance(dtype.Identifier, int)
                    and dtype.Identifier in ua.ObjectIdNames
                ):
                    type_name = ua.ObjectIdNames[dtype.Identifier]
                elif dtype in ua.enums_by_datatype:
                    type_name = ua.enums_by_datatype[dtype].__name__
                else:
                    dtype_node = self.server.get_node(dtype)
                    enc_node = (
                        await dtype_node.get_referenced_nodes(ua.NodeIds.HasEncoding, ua.BrowseDirection.Forward)
                    )[0]
                    type_name = ua.extension_objects_by_typeid[enc_node.nodeid].__name__

                await self._value_to_etree(member_el, type_name, dtype, v)
        else:
            await self._val_to_etree(member_el, dtype, val)

    async def _val_to_etree(self, el: Et.Element, dtype: ua.NodeId, val: Any) -> None:
        if val is None:
            return
        if dtype == ua.NodeId(ua.ObjectIds.NodeId) or dtype == ua.NodeId(ua.ObjectIds.ExpandedNodeId):
            id_el = Et.SubElement(el, "uax:Identifier")
            if val.NamespaceIndex in self._addr_idx_to_xml_idx:
                idx = self._addr_idx_to_xml_idx[val.NamespaceIndex]
                if isinstance(val, ua.ExpandedNodeId):
                    val = ua.ExpandedNodeId(
                        val.Identifier, idx, NamespaceUri=val.NamespaceUri, ServerIndex=val.ServerIndex
                    )
                else:
                    val = ua.NodeId(val.Identifier, NamespaceIndex=idx)
            id_el.text = val.to_string()
        elif dtype == ua.NodeId(ua.ObjectIds.Guid):
            id_el = Et.SubElement(el, "uax:String")
            id_el.text = str(val)
        elif dtype == ua.NodeId(ua.ObjectIds.Boolean):
            el.text = "true" if val else "false"
        elif dtype == ua.NodeId(ua.ObjectIds.XmlElement):
            el.text = val.Value or ""
        elif dtype == ua.NodeId(ua.ObjectIds.ByteString):
            data = base64.b64encode(val)
            el.text = data.decode("utf-8")
        elif dtype == ua.NodeId(ua.ObjectIds.QualifiedName):
            if val.Name is not None:
                name_el = Et.SubElement(el, "uax:Name")
                name_el.text = val.Name
            if val.NamespaceIndex != 0:
                ns = Et.SubElement(el, "uax:NamespaceIndex")
                ns.text = str(self._addr_idx_to_xml_idx.get(val.NamespaceIndex, val.NamespaceIndex))
        elif dtype == ua.NodeId(ua.ObjectIds.StatusCode):
            code_el = Et.SubElement(el, "uax:Code")
            code_el.text = str(val.value)
        elif not is_dataclass(val):
            if isinstance(val, bytes):
                # FIXME: should we also encode this (localized text I guess) using base64??
                el.text = val.decode("utf-8")
            elif isinstance(val, Enum):
                el.text = str(val.value)
            elif isinstance(val, datetime):
                el.text = val.isoformat()
            else:
                el.text = str(val)
        else:
            await self._all_fields_to_etree(el, val)

    async def value_to_etree(self, el: Et.Element, dtype_name: str, dtype: ua.NodeId, node: Node) -> None:
        variant = (await node.read_data_value(raise_on_bad_status=False)).Value
        if variant is not None and variant.Value is not None:
            if dtype in _ABSTRACT_DATATYPES and variant.VariantType != ua.VariantType.ExtensionObject:
                dtype = ua.NodeId(variant.VariantType.value)
                dtype_name = o_ids.ObjectIdNames[variant.VariantType.value]
            val_el = Et.SubElement(el, "Value")
            await self._variant_value_to_etree(val_el, dtype_name, dtype, variant.VariantType, variant.Value)

    async def _variant_value_to_etree(
        self, el: Et.Element, type_name: str, dtype: ua.NodeId, variant_type: ua.VariantType, val: Any
    ) -> None:
        if isinstance(val, list | tuple):
            list_el = Et.SubElement(el, "uax:ListOf" + variant_type.name)
            for nval in val:
                if nval is None and variant_type != ua.VariantType.ExtensionObject:
                    Et.SubElement(list_el, "uax:" + variant_type.name)
                    continue
                await self._variant_value_to_etree(list_el, type_name, dtype, variant_type, nval)
        else:
            await self._value_to_etree(el, type_name, dtype, val)

    async def _value_to_etree(self, el: Et.Element, type_name: str, dtype: ua.NodeId, val: Any) -> None:
        if val is None:
            return

        if dtype in _ABSTRACT_DATATYPES:
            dtype = _structure_datatype(val)
            if dtype.NamespaceIndex == 0:
                type_name = o_ids.ObjectIdNames[int(dtype.Identifier)]
            else:
                type_name = self._node_to_string(dtype)
        dtype_base = (await get_base_data_type(self.server.get_node(dtype))).nodeid

        if dtype_base == ua.NodeId(ua.ObjectIds.Enumeration):
            dtype_base = ua.NodeId(ua.ObjectIds.Int32)
            type_name = ua.ObjectIdNames[int(dtype_base.Identifier)]
        elif dtype_base == ua.NodeId(ua.ObjectIds.Structure) and isinstance(val, IntFlag):
            dtype_base = ua.NodeId(ua.ObjectIds.UInt32)
            type_name = ua.ObjectIdNames[int(dtype_base.Identifier)]

        if dtype_base.NamespaceIndex == 0 and isinstance(dtype_base.Identifier, int) and dtype_base.Identifier <= 21:
            type_name = ua.ObjectIdNames[dtype_base.Identifier]
            val_el = Et.SubElement(el, "uax:" + type_name)
            await self._val_to_etree(val_el, dtype_base, val)
        else:
            await self._extobj_to_etree(el, type_name, dtype, val)

    async def _extobj_to_etree(self, val_el: Et.Element, name: str, dtype: ua.NodeId, val: Any) -> None:
        if "=" in name:
            try:
                name = ua.extension_objects_by_datatype[dtype].__name__
            except KeyError:
                try:
                    name = ua.enums_by_datatype[dtype].__name__
                except KeyError:
                    node: Node = self.server.get_node(dtype)
                    browse_name = await node.read_browse_name()
                    name = browse_name.Name
        obj_el = Et.SubElement(val_el, "uax:ExtensionObject")
        type_el = Et.SubElement(obj_el, "uax:TypeId")
        id_el = Et.SubElement(type_el, "uax:Identifier")
        id_el.text = self._node_to_string(dtype)
        body_el = Et.SubElement(obj_el, "uax:Body")
        struct_el = Et.SubElement(body_el, "uax:" + name)
        await self._all_fields_to_etree(struct_el, val)

    async def _all_fields_to_etree(self, struct_el: Et.Element, val: Any) -> None:
        # TODO: adding the 'ua' module to the globals to resolve the type hints might not be enough.
        #       it is possible that the type annotations also refere to classes defined in other modules.
        globalns = {"ua": ua}
        globalns.update(vars(globalns["ua"]))  # some types will be defined with the ua namespace
        resolved_fields = fields_with_resolved_types(val, globalns=globalns)
        for field in resolved_fields:
            # FIXME; what happened if we have a custom type which is not part of ObjectIds???
            if field.name == "Encoding":
                continue
            field_cls = _unwrap_field_type(field.type)
            if isinstance(field_cls, type) and field_cls in ua.enums_datatypes:
                dtype = ua.enums_datatypes[field_cls]
            elif isinstance(field_cls, type) and field_cls in ua.datatype_by_extension_object:
                dtype = ua.datatype_by_extension_object[field_cls]
            else:
                type_name = type_string_from_type(field.type)
                try:
                    dtype = ua.NodeId(getattr(ua.ObjectIds, type_name))
                except AttributeError:
                    cls = field_cls if isinstance(field_cls, type) else getattr(ua, type_name, None)
                    if cls is not None and cls in ua.typeid_by_extension_objects:
                        enc_node: Node = self.server.get_node(ua.typeid_by_extension_objects[cls])
                        dtype_node = (
                            await enc_node.get_referenced_nodes(ua.NodeIds.HasEncoding, ua.BrowseDirection.Inverse)
                        )[0]
                        dtype = dtype_node.nodeid
                    else:
                        self.logger.debug("could not find field type %s in registered types", field.type)
                        return
            await self.member_to_etree(struct_el, field.name, dtype, getattr(val, field.name))
