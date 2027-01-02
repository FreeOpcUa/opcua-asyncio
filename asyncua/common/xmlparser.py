"""
parse xml file from asyncua-spec
"""

import asyncio
import base64
import logging
import re
import xml.etree.ElementTree as ET
from datetime import UTC
from pathlib import Path
from typing import Any

from asyncua import ua
from asyncua.ua.ua_binary import Primitives1

from .ua_utils import string_to_val


def ua_type_to_python(val: str, uatype_as_str: str) -> Any:
    """
    Converts a string value to a python value according to ua_utils.
    """
    if uatype_as_str == "ByteString":
        # XML encodes a ByteString as xs:base64Binary
        return base64.b64decode(val)
    if hasattr(ua.VariantType, uatype_as_str):
        return string_to_val(val, getattr(ua.VariantType, uatype_as_str))
    if hasattr(ua, uatype_as_str):
        return string_to_val(val, getattr(ua, uatype_as_str))
    raise ValueError


def _to_bool(val: str) -> bool:
    """
    Easy access to boolean conversion.
    """
    return ua_type_to_python(val, "Boolean")


class NodeData:
    executable: bool

    def __init__(self) -> None:
        self.nodetype: str | None = None
        self.nodeid: str | ua.NodeId | None = None
        self.browsename: str | ua.QualifiedName | None = None
        self.displayname: str | None = None
        self.symname: str | None = None  # FIXME: this param is never used, why?
        self.parent: str | ua.NodeId | None = None
        self.parentlink: str | ua.NodeId | None = None
        self.desc: str | None = ""
        self.typedef: str | ua.NodeId | None = None
        self.refs: list[RefStruct] = []
        self.nodeclass = None
        self.eventnotifier = 0

        # variable
        self.datatype: str | ua.NodeId | None = None
        self.rank = -1  # check default value
        self.value: Any = None
        self.valuetype: str | None = None
        self.dimensions: list[int] | None = None
        self.accesslevel: int | None = None
        self.useraccesslevel: int | None = None
        self.minsample: float | None = None
        self.historizing = False

        # referencetype
        self.inversename: str | None = ""
        self.abstract = False
        self.symmetric = False

        # datatype
        self.definitions: list[Field] = []
        self.has_definition = False
        self.struct_type = ""

    def __str__(self) -> str:
        return f"NodeData(nodeid:{self.nodeid})"

    __repr__ = __str__


class Field:
    displayname: str | None

    def __init__(self, data: ET.Element) -> None:
        self.datatype: str | ua.NodeId = data.get("DataType", "i=24")  # Default is BaseDataType
        self.name = data.get("Name")
        self.dname = data.get("DisplayName", "")
        self.optional = _to_bool(data.get("IsOptional", "false"))
        self.valuerank = int(data.get("ValueRank", -1))
        self.arraydim = data.get("ArrayDimensions", None)  # FIXME: check type
        self.value = int(data.get("Value", 0))
        self.desc: str | None = data.get("Description", "")
        self.max_str_len = int(data.get("MaxStringLength", 0))


class RefStruct:
    def __init__(self) -> None:
        self.reftype: str | ua.NodeId | None = None
        self.forward = True
        self.target: str | ua.NodeId | None = None

    def __str__(self) -> str:
        return f"RefStruct({self.reftype, self.forward, self.target})"

    __repr__ = __str__


class ExtObj:
    def __init__(self) -> None:
        self.typeid: str | None = None
        self.objname: str | None = None
        self.bodytype = None
        self.body: list[tuple[str, Any]] = []

    def __str__(self) -> str:
        return f"ExtObj({self.objname}, {self.body})"

    __repr__ = __str__


class XMLParser:
    def __init__(self) -> None:
        self.logger = logging.getLogger(__name__)
        self._retag = re.compile(r"(\{.*\})(.*)")
        self.root: ET.Element | None = None
        self.ns = {
            "base": "http://opcfoundation.org/UA/2011/03/UANodeSet.xsd",
            "uax": "http://opcfoundation.org/UA/2008/02/Types.xsd",
            "xsd": "http://www.w3.org/2001/XMLSchema",
            "xsi": "http://www.w3.org/2001/XMLSchema-instance",
        }

    async def parse(self, xmlpath: str | Path) -> None:
        tree = await asyncio.get_running_loop().run_in_executor(None, ET.parse, xmlpath)
        self.root = tree.getroot()

    def parse_string(self, xml: str) -> None:
        self.root = ET.fromstring(xml)

    def parse_sync(self, xmlpath: str | Path) -> None:
        self.root = ET.parse(xmlpath).getroot()

    def _get_root(self) -> ET.Element:
        if self.root is None:
            raise RuntimeError("No XML parsed yet, call parse, parse_string or parse_sync first")
        return self.root

    def _tag_name(self, tag: str) -> str:
        match = self._retag.match(tag)
        if match is None:
            raise ValueError(f"XML element {tag!r} has no namespace")
        return match.group(2)

    def _text(self, el: ET.Element) -> str:
        if el.text is None:
            raise ValueError(f"XML element {el.tag!r} is empty")
        return el.text

    def _first_child(self, el: ET.Element) -> ET.Element:
        child = el.find("*")
        if child is None:
            raise ValueError(f"XML element {el.tag!r} has no child element")
        return child

    def get_used_namespaces(self) -> list[str]:
        """
        Return the used namespace uris in this import file
        """
        namespaces_uris = []
        for child in self._get_root():
            tag = self._tag_name(child.tag)
            if tag == "NamespaceUris":
                namespaces_uris = [self._text(ns_element) for ns_element in child]
                break
        return namespaces_uris

    def get_aliases(self) -> dict[str, str]:
        """
        Return the used node aliases in this import file
        """
        aliases = {}
        for child in self._get_root():
            tag = self._tag_name(child.tag)
            if tag == "Aliases":
                for el in child:
                    aliases[el.attrib["Alias"]] = self._text(el)
                break
        return aliases

    def get_node_datas(self, include_design_tool_only: bool = False) -> list[NodeData]:
        nodes = []
        for child in self._get_root():
            tag = self._tag_name(child.tag)
            if tag in ["Aliases", "NamespaceUris", "Extensions", "Models"]:  # these XML tags don't contain nodes
                continue
            if not include_design_tool_only and _to_bool(child.attrib.get("DesignToolOnly", "false")):
                continue
            nodes.append(self._parse_node(tag, child))
        return nodes

    def _parse_node(self, nodetype: str, child: ET.Element) -> NodeData:
        """
        Parse a XML node and create a NodeData object.
        """
        obj = NodeData()
        obj.nodetype = nodetype
        for key, val in child.attrib.items():
            self._set_attr(key, val, obj)
        self.logger.debug("Parsing node: %s %s", obj.nodeid, obj.browsename)
        obj.displayname = child.attrib.get("BrowseName")  # give a default value to display name
        for el in child:
            self._parse_attr(el, obj)
        return obj

    def _set_attr(self, key: str, val: str, obj: NodeData) -> None:
        if key == "NodeId":
            obj.nodeid = val
        elif key == "BrowseName":
            obj.browsename = val
        elif key == "SymbolicName":
            obj.symname = val
        elif key == "ParentNodeId":
            obj.parent = val
        elif key == "DataType":
            obj.datatype = val
        elif key == "IsAbstract":
            obj.abstract = _to_bool(val)
        elif key == "Executable":
            obj.executable = _to_bool(val)
        elif key == "EventNotifier":
            obj.eventnotifier = int(val)
        elif key == "ValueRank":
            obj.rank = int(val)
        elif key == "ArrayDimensions":
            obj.dimensions = [int(i) for i in val.split(",")]
        elif key == "MinimumSamplingInterval":
            obj.minsample = float(val)
        elif key == "AccessLevel":
            obj.accesslevel = int(val)
        elif key == "UserAccessLevel":
            obj.useraccesslevel = int(val)
        elif key == "Symmetric":
            obj.symmetric = _to_bool(val)
        elif key == "Historizing":
            obj.historizing = _to_bool(val)
        else:
            self.logger.info("Attribute not implemented: %s:%s", key, val)

    def _parse_attr(self, el: ET.Element, obj: NodeData) -> None:
        tag = self._tag_name(el.tag)

        if tag == "DisplayName":
            obj.displayname = el.text
        elif tag == "Description":
            obj.desc = el.text
        elif tag == "References":
            self._parse_refs(el, obj)
        elif tag == "Value":
            self._parse_contained_value(el, obj)
        elif tag == "InverseName":
            obj.inversename = el.text
        elif tag == "Definition":
            obj.has_definition = True
            if _to_bool(el.attrib.get("IsUnion", "false")):
                obj.struct_type = "IsUnion"
            elif _to_bool(el.attrib.get("IsOptional", "false")):
                obj.struct_type = "IsOptional"
            for field_el in el:
                field = self._parse_field(field_el)
                obj.definitions.append(field)
        elif tag == "Documentation" or tag == "Category":
            # Only for documentation
            pass
        else:
            self.logger.info("Not implemented tag: %s", el)

    def _parse_field(self, el: ET.Element) -> Field:
        field = Field(el)
        for child in el:
            self._parse_field_attr(child, field)
        return field

    def _parse_field_attr(self, el: ET.Element, field: Field) -> None:
        tag = self._tag_name(el.tag)
        if tag == "DisplayName":
            field.displayname = el.text
        elif tag == "Description":
            field.desc = el.text
        else:
            self.logger.info("Not implemented field tag: %s", el)

    def _parse_contained_value(self, el: ET.Element, obj: NodeData) -> None:
        """
        Parse the child of el as a constant.
        """
        val_el = el.find(".//")  # should be only one child
        self._parse_value(val_el, obj)

    def _parse_value(self, val_el: ET.Element | None, obj: NodeData) -> None:
        """
        Parse the node val_el as a constant.
        """
        ntag = "Null" if val_el is None else self._tag_name(val_el.tag)
        is_empty = val_el is None or (val_el.text is None and not len(val_el))
        if val_el is None or (is_empty and not ntag.startswith("ListOf")):
            obj.valuetype = "Null"
            obj.value = None
            return

        obj.valuetype = ntag
        if ntag == "Null":
            obj.value = None
        elif hasattr(Primitives1, ntag):
            # Elementary types have their parsing directly relying on ua_type_to_python.
            obj.value = ua_type_to_python(self._text(val_el), ntag)
        elif ntag == "DateTime":
            obj.value = ua_type_to_python(self._text(val_el), ntag)
            # According to specs, DateTime should be either UTC or with a timezone.
            if obj.value.tzinfo is None or obj.value.tzinfo.utcoffset(obj.value) is None:
                obj.value = obj.value.replace(tzinfo=UTC)
        elif ntag == "ByteString":
            if val_el.text is None:
                mytext = b""
            else:
                mytext = val_el.text.encode()
                mytext = base64.b64decode(mytext)
            obj.value = mytext
        elif ntag == "String" or ntag == "XmlElement":
            # String and XMLElement are identical only type is different
            text = val_el.text
            if text is None:
                # Support importing null strings.
                text = ""
            if ntag == "XmlElement":
                obj.value = ua.XmlElement(text)
            else:
                obj.value = text
        elif ntag == "Guid":
            self._parse_contained_value(val_el, obj)
            # Override parsed string type to guid.
            obj.valuetype = ntag
        elif ntag == "NodeId":
            id_el = val_el.find("uax:Identifier", self.ns)
            if id_el is not None:
                obj.value = id_el.text
        elif ntag == "ExpandedNodeId":
            id_el = val_el.find("uax:Identifier", self.ns)
            if id_el is not None:
                obj.value = ua.ExpandedNodeId.from_string(self._text(id_el))
        elif ntag == "ExtensionObject":
            obj.value = self._parse_ext_obj(val_el)
        elif ntag == "LocalizedText":
            obj.value = self._parse_body(val_el)
        elif ntag == "ListOfLocalizedText":
            obj.value = self._parse_list_of_localized_text(val_el)
        elif ntag == "ListOfExtensionObject":
            obj.value = self._parse_list_of_extension_object(val_el)
        elif ntag == "StatusCode":
            code_el = val_el.find("uax:Code", self.ns)
            val = self._text(code_el) if code_el is not None else "0"
            obj.value = ua.StatusCode(string_to_val(val, ua.VariantType.UInt32))
        elif ntag == "QualifiedName":
            obj.value = self._parse_qualifed_name(val_el)
        elif ntag.startswith("ListOf"):
            # Default case for "ListOf" types.
            # Should stay after particular cases (e.g.: "ListOfLocalizedText").
            obj.value = []
            for val_el in val_el:
                tmp = NodeData()
                self._parse_value(val_el, tmp)
                obj.value.append(tmp.value)
        else:
            # Missing according to ua.VariantType (also missing in string_to_val):
            # DataValue, Variant, DiagnosticInfo.
            self.logger.warning("Parsing value of type '%s' not implemented", ntag)

    def _get_text(self, el: ET.Element) -> str:
        txtlist = [txt.strip() for txt in el.itertext()]
        return "".join(txtlist)

    def _parse_list_of_localized_text(self, el: ET.Element) -> list[Any]:
        value: list[Any] = []
        for localized_text in el:
            if self._tag_name(localized_text.tag) == "ListOfLocalizedText":
                value.append(self._parse_list_of_localized_text(localized_text))
                continue
            mylist = self._parse_body(localized_text)
            # each localized text is in a dictionary with "Locale" and "Text" keys
            item: dict[str, Any] = {"Text": None, "Locale": None}
            for name, val in mylist:
                item.update({str(name): val})
            # value is an array of dictionaries with localized texts
            value.append(item)
        return value

    def _parse_list_of_extension_object(self, el: ET.Element) -> list[Any]:
        """
        Parse an uax:ListOfExtensionObject Value
        Return a list of ExtObj, nested for a multi-dimensional array
        """
        value: list[Any] = []
        for extension_object in el:
            if self._tag_name(extension_object.tag) == "ListOfExtensionObject":
                value.append(self._parse_list_of_extension_object(extension_object))
                continue
            ext_obj = self._parse_ext_obj(extension_object)
            value.append(ext_obj)
        return value

    def _parse_ext_obj(self, el: ET.Element) -> ExtObj:
        ext = ExtObj()
        for extension_object_part in el:
            ntag = self._tag_name(extension_object_part.tag)
            if ntag == "TypeId":
                ntag = self._tag_name(self._first_child(extension_object_part).tag)
                ext.typeid = self._get_text(extension_object_part)
            elif ntag == "Body":
                ext.objname = self._tag_name(self._first_child(extension_object_part).tag)
                ext.body = self._parse_body(extension_object_part)
            else:
                self.logger.warning("Unknown ntag: %s", ntag)
        return ext

    def _parse_body(self, el: ET.Element) -> list[tuple[str, Any]]:
        body = []
        for body_item in el:
            otag = self._tag_name(body_item.tag)
            childs = [i for i in body_item]
            val: str | list[tuple[str, Any]]
            if not childs:
                val = self._get_text(body_item)
            else:
                val = self._parse_body(body_item)
            if val:
                body.append((otag, val))
        return body

    def _parse_qualifed_name(self, el: ET.Element) -> ua.QualifiedName:
        name = None
        ns = 0
        nval = el.find("uax:Name", self.ns)
        if nval is not None:
            name = nval.text
        nsval = el.find("uax:NamespaceIndex", self.ns)
        if nsval is not None:
            ns = string_to_val(self._text(nsval), ua.VariantType.UInt16)
        v = ua.QualifiedName(name, ns)
        return v

    def _parse_refs(self, el: ET.Element, obj: NodeData) -> None:
        parent, parentlink = obj.parent, None

        for ref in el:
            struct = RefStruct()
            struct.forward = "IsForward" not in ref.attrib or ref.attrib["IsForward"] not in ("false", "False")
            struct.target = ref.text
            struct.reftype = ref.attrib["ReferenceType"]
            obj.refs.append(struct)

            if ref.attrib["ReferenceType"] == "HasTypeDefinition":
                obj.typedef = ref.text
            elif not struct.forward:
                parent, parentlink = struct.target, struct.reftype
                if obj.parent == parent or (obj.parent != parent and not obj.parentlink):
                    obj.parentlink = parentlink

        if obj.parent and not obj.parentlink:
            # the case of asimple parent attribute without any reverse link
            obj.parentlink = "HasComponent"
        if not obj.parent:
            obj.parent, obj.parentlink = parent, parentlink
        if not obj.parent:
            self.logger.info("Could not find parent for node '%s'", obj.nodeid)

    def list_required_models(self) -> list[dict[str, str]]:
        return [child.attrib for child in self._get_root().iter() if child.tag.endswith("RequiredModel")]

    def get_nodeset_namespaces(self) -> list[tuple[str, ua.String, ua.DateTime]]:
        """
        Get all namespaces that are registered with version and date_time
        """
        ns = []
        for model in self._get_root().findall("base:Models/base:Model", self.ns):
            uri = model.attrib.get("ModelUri")
            if uri is not None:
                version = model.attrib.get("Version", "")
                publication_date = model.attrib.get("PublicationDate")
                if publication_date is None:
                    date_time = ua.DateTime(1, 1, 1)
                elif publication_date[-1] == "Z":
                    date_time = ua.DateTime.strptime(publication_date, "%Y-%m-%dT%H:%M:%SZ")
                else:
                    date_time = ua.DateTime.strptime(publication_date, "%Y-%m-%dT%H:%M:%S%z")
                ns.append((uri, version, date_time))
        return ns
