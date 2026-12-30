"""
Generate address space code from xml file specification
xmlparser.py is a requirement.
It is in asyncua folder, but to avoid importing all code, developer can link xmlparser.py in current directory
"""

from __future__ import annotations

import asyncio
import datetime
import glob
import logging
import os
import sys
from dataclasses import fields
from pathlib import Path
from typing import IO, Any

from asyncua.common import xmlparser
from asyncua.ua.uatypes import type_string_from_type

BASE_DIR = Path.cwd().parent


def _to_val(objs: list[str], attr: str, val: str) -> str:
    from asyncua import ua

    cls = getattr(ua, objs[0])
    for o in objs[1:]:
        cls = getattr(ua, _get_uatype_name(cls, o))
    if cls == ua.NodeId:
        return f"NodeId.from_string('{val}')"
    return ua_type_to_python(val, _get_uatype_name(cls, attr))


def _get_uatype_name(cls: type, attname: str) -> str:
    for field in fields(cls):
        if field.name == attname:
            return type_string_from_type(field.type)
    raise Exception(f"Could not find attribute {attname} in obj {cls}")


def ua_type_to_python(val: str, uatype: str) -> str:
    if uatype == "String":
        return f"'{val}'"
    elif uatype in ("Bytes", "Bytes", "ByteString", "ByteArray"):
        return f"b'{val}'"
    else:
        return val


def bname_code(string: str) -> str:
    if ":" in string:
        idx_s, name = string.split(":", 1)
        idx = int(idx_s)
    else:
        idx = 0
        name = string
    return f'QualifiedName("{name}", {idx})'


def nodeid_code(string: str) -> str:
    line = string.split(";")
    identifier = None
    namespace = 0
    ntype = None
    srv_set = False
    srv_idx = None
    for el in line:
        if not el:
            continue
        k, v = el.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k == "ns":
            namespace = v
        elif k == "i":
            ntype = "NumericNodeId"
            identifier = v
        elif k == "s":
            ntype = "StringNodeId"
            identifier = f"'{v}'"
        elif k == "g":
            ntype = "GuidNodeId"
            identifier = f"b'{v}'"
        elif k == "b":
            ntype = "ByteStringNodeId"
            identifier = f"b'{v}'"
        elif k == "srv":
            srv_idx = v
            srv_set = True
        elif k == "nsu":
            namespace = v
    if identifier is None:
        raise Exception("Could not find identifier in string: " + string)
    if srv_set:
        return f"{ntype}({identifier}, {namespace}, {srv_idx})"
    return f"{ntype}({identifier}, {namespace})"


class CodeGenerator:
    def __init__(self, input_path: Path, output_path: Path) -> None:
        self.input_path = input_path
        self.output_path = output_path
        self.output_file: IO[str] | None = None
        self.part = self.input_path.parts[-1].split(".")[-2]
        self.parser: xmlparser.XMLParser | None = None
        self.nodes: dict[str, Any] = {}

    async def run(self) -> None:
        sys.stderr.write(f"Generating Python code {self.output_path} for XML file {self.input_path}\n")
        file_count = 1
        file_item_count = 0

        def check_chunk_split() -> None:
            nonlocal file_item_count, file_count
            file_item_count += 1
            if file_item_count > 500:
                file_item_count = 0
                file_count += 1
                self.create_output(file_count)

        self.remove_outputs()
        self.create_output(file_count)
        self.parser = xmlparser.XMLParser()
        self.parser.parse_sync(self.input_path)

        for node in self.parser.get_node_datas(include_design_tool_only=True):
            if node.nodetype == "UAObject":
                self.make_object_code(node)
            elif node.nodetype == "UAObjectType":
                self.make_object_type_code(node)
            elif node.nodetype == "UAVariable":
                self.make_variable_code(node)
            elif node.nodetype == "UAVariableType":
                self.make_variable_type_code(node)
            elif node.nodetype == "UAReferenceType":
                self.make_reference_code(node)
            elif node.nodetype == "UADataType":
                self.make_datatype_code(node)
            elif node.nodetype == "UAMethod":
                self.make_method_code(node)
            else:
                sys.stderr.write(f"Not implemented node type: {node.nodetype}\n")

            check_chunk_split()

        for obj in self.nodes.values():
            self.make_refs_code(obj, "   ")
            check_chunk_split()

        # Avoid syntax error if last chunk had no node
        indent = "   "
        if file_item_count == 0:
            self.writecode(indent, "pass")

        self.create_output(None)
        imports = [
            f"from .standard_address_space_services_{i} import create_standard_address_space_Services_{i}"
            for i in range(1, file_count + 1)
        ]
        self.make_header("", "\n".join(imports))
        for i in range(1, file_count + 1):
            self.writecode(indent, f"create_standard_address_space_Services_{i}(server)")
        if self.output_file is not None:
            self.output_file.close()

    def remove_outputs(self) -> None:
        dir = os.path.dirname(self.output_path)
        basename = os.path.basename(self.output_path)
        basename, ext = os.path.splitext(basename)
        existing_files = glob.glob(os.path.join(dir, f"{basename}*{ext}"))
        for file in existing_files:
            os.remove(file)

    def create_output(self, chunk_index: int | None) -> None:
        if self.output_file is not None:
            self.output_file.close()
        root, ext = os.path.splitext(self.output_path)
        if chunk_index is not None:
            suffix = f"_{chunk_index}"
        else:
            suffix = ""
        filename = f"{root}{suffix}{ext}"
        self.output_file = open(filename, "w", encoding="utf-8")
        if suffix != "":
            self.make_header(suffix)
            self.writecode("    attrs: ua.NodeAttributes")

    def writecode(self, *args: str) -> None:
        if self.output_file is None:
            raise RuntimeError("Output file not open. Call create_output() first.")
        self.output_file.write(f"{' '.join(args)}\n")

    def make_header(self, suffix: str, imports: str = "") -> None:
        tree = xmlparser.ET.parse(self.input_path)
        model: Any = None
        for child in tree.iter():
            if child.tag.endswith("Model"):
                # check if ModelUri X, in Version Y from time Z was already imported
                model = child
                break
        if model is None:
            raise RuntimeError(f"No <Model> element found in {self.input_path}")

        self.writecode(
            f"""# -*- coding: utf-8 -*-\n"""
            f'''"""\n'''
            f"""DO NOT EDIT THIS FILE!\n"""
            f"""It is automatically generated from opcfoundation.org schemas.\n"""
            f""""""
            f"""Model Uri:{model.attrib["ModelUri"]}\n"""
            f"""Version:{model.attrib["Version"]}\n"""
            f"""Publication date:{model.attrib["PublicationDate"]}\n"""
            f"""\n"""
            f"""File creation Date:{datetime.datetime.now(datetime.timezone.utc)}\n"""
            f'''"""\n'''
            f"""import datetime\n"""
            f"""from dateutil.tz import tzutc\n"""
            f""""""
            f"""from asyncua import ua\n"""
            f"""from asyncua.ua import NodeId, QualifiedName, NumericNodeId, StringNodeId, GuidNodeId\n"""
            f"""from asyncua.ua import NodeClass, LocalizedText\n"""
            f"""from typing import TYPE_CHECKING\n"""
            f"""\n"""
            f"""if TYPE_CHECKING:\n"""
            f"""    from .standard_address_space import PostponeReferences\n"""
            f"""\n"""
            f"""{imports}\n"""
            f"""\n"""
            f"""def create_standard_address_space_{self.part!s}{suffix}(server: "PostponeReferences") -> None:"""
        )

    def make_node_code(self, obj: Any, indent: str) -> None:
        self.nodes[obj.nodeid] = obj
        self.writecode(
            f"""    node = ua.AddNodesItem(\n"""
            f"""        RequestedNewNodeId={nodeid_code(obj.nodeid)},\n"""
            f"""        BrowseName={bname_code(obj.browsename)},\n"""
            f"""        NodeClass=NodeClass.{obj.nodetype[2:]},"""
        )
        if obj.parent and obj.parentlink:
            self.writecode(
                f"""        ParentNodeId={nodeid_code(obj.parent)},\n"""
                f"""        ReferenceTypeId={self.to_ref_type(obj.parentlink)},"""
            )
        if obj.typedef:
            self.writecode(indent, "    TypeDefinition={},".format(nodeid_code(obj.typedef)))
        self.writecode(f"        NodeAttributes=attrs,\n    )\n    server.add_nodes([node])")

    @staticmethod
    def to_data_type(nodeid: str | None) -> str:
        if not nodeid:
            return "ua.NodeId(ua.ObjectIds.BaseDataType)"
        if "=" in nodeid:
            return nodeid_code(nodeid)
        else:
            return f"ua.NodeId(ua.ObjectIds.{nodeid})"

    def to_ref_type(self, nodeid: str) -> str:
        if "=" not in nodeid:
            assert self.parser is not None
            nodeid = self.parser.get_aliases()[nodeid]
        return nodeid_code(nodeid)

    def make_object_code(self, obj: Any) -> None:
        indent = "   "
        self.writecode()
        self.writecode(indent, "attrs = ua.ObjectAttributes(")
        if obj.desc:
            self.writecode(indent, '    Description=LocalizedText("{0}"),'.format(obj.desc))
        self.writecode(
            f'''        DisplayName=LocalizedText("{obj.displayname}"),\n'''
            f"""        EventNotifier={obj.eventnotifier},\n"""
            f"""        )"""
        )
        self.make_node_code(obj, indent)

    def make_object_type_code(self, obj: Any) -> None:
        indent = "   "
        self.writecode()
        self.writecode(indent, "attrs = ua.ObjectTypeAttributes(")
        if obj.desc:
            self.writecode(indent, '   Description=LocalizedText("{0}"),'.format(obj.desc))
        self.writecode(
            f'''        DisplayName=LocalizedText("{obj.displayname}"),\n'''
            f"""        IsAbstract={obj.abstract},\n"""
            """        )"""
        )
        self.make_node_code(obj, indent)

    def make_common_variable_code(self, indent: str, obj: Any) -> None:
        if obj.desc:
            self.writecode(indent, '    Description=LocalizedText("{0}"),'.format(obj.desc))
        self.writecode(indent, '    DisplayName=LocalizedText("{0}"),'.format(obj.displayname))
        self.writecode(indent, "    DataType={0},".format(self.to_data_type(obj.datatype)))
        if obj.value is not None:
            if obj.valuetype == "ListOfExtensionObject":
                self.writecode(indent, "    Value=ua.Variant([")
                for ext in obj.value:
                    self.make_ext_obj_code(indent + "        ", ext)
                self.writecode(indent, "        ],")
                self.writecode(indent, "        ua.VariantType.ExtensionObject),")
            elif obj.valuetype == "ExtensionObject":
                self.writecode(indent, "    Value=ua.Variant(")
                self.make_ext_obj_code(indent + "    ", obj.value)
                self.writecode(indent, "    ua.VariantType.ExtensionObject),")
            elif obj.valuetype == "ListOfLocalizedText":
                value = ["LocalizedText({0})".format(repr(d["Text"])) for d in obj.value]
                self.writecode(
                    indent, "    Value=ua.Variant([{}], ua.VariantType.LocalizedText),".format(", ".join(value))
                )
            elif obj.valuetype == "LocalizedText":
                self.writecode(
                    indent,
                    '    Value=ua.Variant(LocalizedText("{0}"), ua.VariantType.LocalizedText),'.format(obj.value[1][1]),
                )
            else:
                if obj.valuetype.startswith("ListOf"):
                    obj.valuetype = obj.valuetype[6:]
                self.writecode(indent, f"    Value=ua.Variant({obj.value!r}, ua.VariantType.{obj.valuetype}),")
        if obj.rank:
            self.writecode(indent, f"    ValueRank={obj.rank},")
        if obj.accesslevel:
            self.writecode(indent, f"    AccessLevel={obj.accesslevel},")
        if obj.useraccesslevel:
            self.writecode(indent, f"    UserAccessLevel={obj.useraccesslevel},")
        if obj.dimensions:
            self.writecode(indent, f"    ArrayDimensions={obj.dimensions},")
        self.writecode(indent, "    )")

    def make_ext_obj_code(self, indent: str, extobj: Any, prefix: str = "") -> None:
        self.writecode(indent, f"{prefix}ua.{extobj.objname}(")
        for name, val in extobj.body:
            for k, v in val:
                if type(v) is str:
                    val = _to_val([extobj.objname], k, v)
                    self.writecode(indent, f"    {k}={val},")
                else:
                    if k == "DataType":  # hack for strange nodeid xml format
                        self.writecode(indent, "    {0}={1},".format(k, nodeid_code(v[0][1])))
                        continue
                    if k == "ArrayDimensions":  # hack for v1.04 - Ignore UInt32 tag?
                        self.writecode(indent, "    ArrayDimensions=[{0}],".format(v[0][1]))
                        continue
                    # hack for Locale
                    dic = {k2: _to_val([extobj.objname, k], k2, v2) for k2, v2 in v}
                    text = dic.get("Text", "''")
                    locale = dic.get("Locale", None)
                    self.writecode(indent, f"    {k}=LocalizedText(Text={text}, Locale={locale}),")
        self.writecode(indent, "    ),")

    def make_variable_code(self, obj: Any) -> None:
        indent = "   "
        self.writecode()
        self.writecode(indent, "attrs = ua.VariableAttributes(")
        if obj.minsample:
            self.writecode(indent, f"    MinimumSamplingInterval={obj.minsample},")
        self.make_common_variable_code(indent, obj)
        self.make_node_code(obj, indent)

    def make_variable_type_code(self, obj: Any) -> None:
        indent = "   "
        self.writecode()
        self.writecode(indent, "attrs = ua.VariableTypeAttributes(")
        if obj.desc:
            self.writecode(indent, '   Description=LocalizedText("{0}"),'.format(obj.desc))
        self.writecode(indent, f"    IsAbstract={obj.abstract},")
        self.make_common_variable_code(indent, obj)
        self.make_node_code(obj, indent)

    def make_method_code(self, obj: Any) -> None:
        indent = "   "
        self.writecode()
        self.writecode(indent, "attrs = ua.MethodAttributes(")
        if obj.desc:
            self.writecode(indent, '    Description=LocalizedText("{0}"),'.format(obj.desc))
        self.writecode(f'        DisplayName=LocalizedText("{obj.displayname}"),\n    )')
        self.make_node_code(obj, indent)

    def make_reference_code(self, obj: Any) -> None:
        indent = "   "
        self.writecode()
        self.writecode(indent, "attrs = ua.ReferenceTypeAttributes(")
        if obj.desc:
            self.writecode(indent, '    Description=LocalizedText("{0}"),'.format(obj.desc))
        self.writecode(indent, '    DisplayName=LocalizedText("{0}"),'.format(obj.displayname))
        if obj.inversename:
            self.writecode(indent, '    InverseName=LocalizedText("{0}"),'.format(obj.inversename))
        self.writecode(indent, f"    IsAbstract={obj.abstract},")
        self.writecode(indent, f"    Symmetric={obj.symmetric},")
        self.writecode(indent, "    )")
        self.make_node_code(obj, indent)

    def make_datatype_code(self, obj: Any) -> None:
        indent = "   "
        self.writecode()
        self.writecode(indent, "attrs = ua.DataTypeAttributes(")
        if obj.desc:
            self.writecode(indent, '    Description=LocalizedText("{0}"),'.format(obj.desc))
        self.writecode(indent, '    DisplayName=LocalizedText("{0}"),'.format(obj.displayname))
        self.writecode(indent, f"    IsAbstract={obj.abstract},")
        self.writecode(indent, "    )")
        self.make_node_code(obj, indent)

    def make_refs_code(self, obj: Any, indent: str) -> None:
        if not obj.refs:
            return
        self.writecode()
        self.writecode(indent, "refs = []")
        for ref in obj.refs:
            target_obj = self.nodes[ref.target]
            self.writecode(
                f"""    ref = ua.AddReferencesItem(\n"""
                f"""        IsForward={ref.forward},\n"""
                f"""        ReferenceTypeId={self.to_ref_type(ref.reftype)},\n"""
                f"""        SourceNodeId={nodeid_code(obj.nodeid)},\n"""
                f"""        TargetNodeClass=NodeClass.{target_obj.nodetype[2:]},\n"""
                f"""        TargetNodeId={nodeid_code(ref.target)},\n"""
                f"""        )\n"""
                f"""    refs.append(ref)"""
            )
        self.writecode(indent, "server.add_references(refs)")


def save_aspace_to_disk() -> None:
    path = BASE_DIR / "asyncua" / "binary_address_space.pickle"
    print("Saving standard address space to:", path)

    # standard_address_space_services is already loaded by asyncua/__init__.py
    # reload and attach it to get the new version
    import asyncua.server.standard_address_space.standard_address_space_services
    import importlib

    importlib.reload(asyncua.server.standard_address_space.standard_address_space_services)
    asyncua.server.standard_address_space.standard_address_space.create_standard_address_space_Services = (
        asyncua.server.standard_address_space.standard_address_space_services.create_standard_address_space_Services
    )

    from asyncua.server.standard_address_space import standard_address_space
    from asyncua.server.address_space import NodeManagementService, AddressSpace

    a_space = AddressSpace()
    standard_address_space.fill_address_space(NodeManagementService(a_space))
    a_space.dump(path)


async def main() -> None:
    logging.basicConfig(level=logging.WARN)
    xml_path = BASE_DIR / "schemas" / "UA-Nodeset-master" / "Schema" / f"Opc.Ua.NodeSet2.Services.xml"
    py_path = BASE_DIR / "asyncua" / "server" / "standard_address_space" / "standard_address_space_services.py"
    await CodeGenerator(xml_path, py_path).run()
    save_aspace_to_disk()


if __name__ == "__main__":
    asyncio.run(main())
