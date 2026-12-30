from __future__ import annotations
from pathlib import Path
from typing import IO, Optional, TYPE_CHECKING
import datetime

if TYPE_CHECKING:
    from generate_model_from_nodeset import Enum, Field, Model, Struct

BASE_DIR = Path(__file__).absolute().parent.parent

IgnoredEnums = ["NodeIdType"]
IgnoredStructs = [
    "QualifiedName",
    "NodeId",
    "ExpandedNodeId",
    "Variant",
    "DataValue",
    "ExtensionObject",
    "XmlElement",
    "LocalizedText",
    "RelativePath",
    "RelativePathElement",
]
NullDateTimeFields = [("ViewDescription", "Timestamp")]
NullableArrayFieldNames = {"ArrayDimensions"}
FieldTypeAliases = {"ExpandedNodeId": "ExpandedNodeIdField"}
ExtensionObjectFieldBases = {
    ("ActivateSessionParameters", "UserIdentityToken"): "ua.UserIdentityToken",
    ("AddNodesItem", "NodeAttributes"): "ua.NodeAttributes",
    ("ContentFilterElement", "FilterOperands"): "ua.FilterOperand",
    ("HistoryReadParameters", "HistoryReadDetails"): "ua.HistoryReadDetails",
    ("HistoryReadResult", "HistoryData"): "ua.HistoryData | ua.HistoryEvent",
    ("HistoryUpdateParameters", "HistoryUpdateDetails"): "ua.HistoryUpdateDetails",
    ("MonitoredItemCreateResult", "FilterResult"): "ua.MonitoringFilterResult",
    ("MonitoredItemModifyResult", "FilterResult"): "ua.MonitoringFilterResult",
    ("MonitoringParameters", "Filter"): "ua.MonitoringFilter",
    ("NotificationMessage", "NotificationData"): "ua.NotificationData",
    ("RegisterServer2Parameters", "DiscoveryConfiguration"): "ua.DiscoveryConfiguration",
}


class CodeGenerator:
    """Generate uaprotocol from UA nodeset."""

    def __init__(self, model: Model, output: Path) -> None:
        self.model = model
        self.output_path = output
        self.output_file: IO[str] | None = None
        self.indent = "    "
        self.iidx = 0  # indent index

    def run(self) -> None:
        """Generate and write out code."""
        print("Writing python protocol code to ", self.output_path)
        self.output_file = open(self.output_path, "w", encoding="utf-8")
        self.make_header()
        for alias in self.model.aliases.values():
            self.write("")
            self.write("")
            self.write(f"{alias.name} = {alias.real_type}")
        for enum in self.model.enums:
            if enum.name not in IgnoredEnums:
                self.generate_enum_code(enum)
        for struct in self.model.structs:
            if struct.name in IgnoredStructs:
                continue
            if struct.name.endswith("Node"):
                continue
            self.generate_struct_code(struct)

        self.iidx = 0
        self.write("")
        self.write("")

        # Most Json structs do not have a DefaultBinary Encoding in ObjectIds,
        # but I know of three exceptions:
        json_to_keep = (
            "JsonWriterGroupMessageDataType",
            "JsonDataSetWriterMessageDataType",
            "JsonDataSetReaderMessageDataType",
        )
        for struct in self.model.structs:
            if struct.name in IgnoredStructs:
                continue
            if struct.name.endswith("Node"):
                continue
            if struct.do_not_register:
                continue
            # FIXME: might filter out too many things but these do not have
            if not struct.name.startswith("Json") or struct.name in json_to_keep:
                self.write(f"nid = FourByteNodeId(ObjectIds.{struct.name}_Encoding_DefaultBinary)")
                self.write(f"extension_objects_by_typeid[nid] = {struct.name}")
                self.write(f"typeid_by_extension_objects[{struct.name}] = nid")

    def write(self, line: str) -> None:
        """Write a properly indented line with newline."""
        if self.output_file is None:
            raise RuntimeError("Output file not opened. Call run() first.")
        if line:
            line = f"{self.indent * self.iidx}{line}"
        self.output_file.write(f"{line}\n")

    def make_header(self) -> None:
        """Write file header."""
        self.write("from __future__ import annotations")
        self.write('"""')
        self.write(f"Autogenerate code from xml spec\nDate:{datetime.datetime.now(datetime.timezone.utc)}")
        self.write('"""')
        self.write("")
        self.write("from datetime import datetime, timezone")
        self.write("from enum import IntEnum, IntFlag")
        self.write("from dataclasses import dataclass, field")
        self.write("from typing import TYPE_CHECKING")
        self.write("")
        self.write("if TYPE_CHECKING:")
        self.write("    from asyncua import ua")
        self.write("")
        self.write("from asyncua.ua.uatypes import SByte, Byte, Bytes, ByteString, Int16, Int32, Int64, UInt16, UInt32")
        self.write(
            "from asyncua.ua.uatypes import UInt64, Boolean, Float, Double, Null, String, CharArray, DateTime, Guid"
        )
        self.write("from asyncua.ua.uatypes import AccessLevel, EventNotifier, get_win_epoch")
        self.write("from asyncua.ua.uatypes import LocalizedText, Variant, QualifiedName, StatusCode, DataValue")
        self.write("from asyncua.ua.uatypes import RelativePath, RelativePathElement")
        self.write(
            "from asyncua.ua.uatypes import NodeId, FourByteNodeId, ExpandedNodeId, ExtensionObject, DiagnosticInfo"
        )
        self.write("from asyncua.ua.uatypes import typeid_by_extension_objects, extension_objects_by_typeid")
        self.write("from asyncua.ua.object_ids import ObjectIds")

    def generate_enum_code(self, enum: Enum) -> None:
        """Write IntFlag class definition for an Enum."""
        self.write("")
        self.write("")
        if enum.is_option_set:
            self.write(f"class {enum.name}(IntFlag):")
            self.iidx = 1
            self.write('"""')
            if enum.doc:
                self.write(enum.doc)
                self.write("")
            for val in enum.fields:
                self.write(f":ivar {val.name}:")
                self.write(f":vartype {val.name}: Bit: {val.value}")
            self.write('"""')
            for val in enum.fields:
                self.write(f"{val.name} = 1<<{val.value}")
            self.write("")
            self.write("@staticmethod")
            self.write("def datatype() -> str:")
            self.write(f'    return "{enum.base_type}"')
            self.iidx = 0
        else:
            self.write(f"class {enum.name}(IntEnum):")
            self.iidx = 1
            self.write('"""')
            if enum.doc:
                self.write(enum.doc)
                self.write("")
            for val in enum.fields:
                self.write(f":ivar {val.name}:")
                self.write(f":vartype {val.name}: {val.value}")
            self.write('"""')
            for val in enum.fields:
                self.write(f"{val.name} = {val.value}")
            self.iidx = 0

    def generate_struct_code(self, obj: Struct) -> None:
        """Write dataclass definition for a Struct."""
        self.write("")
        self.write("")
        self.iidx = 0
        self.write("@dataclass(slots=True)")
        if obj.basetype:
            self.write(f"class {obj.name}({obj.basetype}):")
        else:
            self.write(f"class {obj.name}:")
        self.iidx += 1
        self.write('"""')
        if obj.doc:
            self.write(obj.doc)
            self.write("")
        for field in obj.fields:
            self.write(f":ivar {field.name}:")
            self.write(f":vartype {field.name}: {field.data_type}")
        self.write('"""')

        if obj.is_data_type:
            self.write("")
            self.write(f"data_type = NodeId(ObjectIds.{obj.name})")

        if obj.fields:
            self.write("")

        if obj.has_optional:
            self.write("Encoding: 'ua.UInt32' = field(default=0, repr=False, init=False, compare=False)")

        for field in obj.fields:
            typestring = self.get_type_string(obj, field)
            if field.allow_subtypes and field.data_type != "ExtensionObject":
                typestring = f"ua.AllowSubtypes[{typestring}]"
            if field.is_array():
                typestring = f"list[{typestring}]"
                if field.name in NullableArrayFieldNames:
                    typestring = f"ua.Nullable[{typestring}]"
            elif not field.is_optional and self.get_default_value(obj, field) is None:
                typestring = f"ua.Nullable[{typestring}]"
            if field.is_optional:
                typestring = f"{typestring} | None"
            fieldname = field.name

            if field.data_type == obj.name:  # help!!! self referencing class
                # FIXME: Might not be good enough
                self.write(f"{fieldname}: 'Optional[ExtensionObject]' = None")
            elif (
                obj.name not in ("ExtensionObject") and field.name == "TypeId"
            ):  # and ( obj.name.endswith("Request") or obj.name.endswith("Response")):
                if obj.name.startswith("Json"):
                    self.write(f"TypeId: 'ua.NodeId' = FourByteNodeId(ObjectIds.{obj.name}_Encoding_DefaultJson)")
                else:
                    self.write(f"TypeId: 'ua.NodeId' = FourByteNodeId(ObjectIds.{obj.name}_Encoding_DefaultBinary)")
            else:
                self.write(
                    f"{fieldname}: '{typestring}' = {'field(default_factory=list)' if field.is_array() else self.get_default_value(obj, field)}"
                )

        self.iidx = 0

    def get_type_string(self, obj: Struct, field: Field) -> str:
        """Get the annotation of a field, without list and optional wrappers."""
        if field.data_type != "ExtensionObject":
            return f"ua.{FieldTypeAliases.get(field.data_type, field.data_type)}"
        base = ExtensionObjectFieldBases.get((obj.name, field.name))
        if base is None:
            return "ua.AnyExtensionObjectField"
        return f"ua.ExtensionObjectField[{base}]"

    def get_default_value(self, obj: Struct, field: Field) -> Optional[str]:
        """Get default value for a field."""
        if field.is_optional:
            return None
        if (obj.name, field.name) in NullDateTimeFields:
            return "field(default_factory=get_win_epoch)"
        dtype = field.data_type
        if dtype in self.model.enum_list:
            enum = self.model.get_enum(dtype)
            if enum.is_option_set:
                return f"field(default_factory=lambda:{enum.name}(0))"
            return f"field(default_factory=lambda:{enum.name}.{enum.fields[0].name})"

        al = self.model.get_alias(dtype)
        if al is not None:
            dtype = al.real_type

        if dtype == "String":
            return None
        if dtype in ("ByteString", "CharArray", "Char"):
            return None
        if dtype == "Boolean":
            return "True"
        if dtype == "Guid":
            return "Guid(int=0)"
        if dtype == "DateTime":
            return "field(default_factory=lambda: datetime.now(timezone.utc))"
        if dtype in ("Int16", "Int32", "Int64", "UInt16", "UInt32", "UInt64", "Double", "Float", "Byte"):
            return "0"
        if dtype in "ExtensionObject":
            return "ExtensionObject()"
        return f"field(default_factory=lambda: {dtype}())"


if __name__ == "__main__":
    import generate_model_from_nodeset as gm

    xml_path = BASE_DIR.joinpath("schemas", "UA-Nodeset-master", "Schema", "Opc.Ua.NodeSet2.Services.xml")
    protocol_path = BASE_DIR.joinpath("asyncua", "ua", "uaprotocol_auto.py")
    p = gm.Parser(xml_path)
    model = p.parse()
    gm.nodeid_to_names(model)
    gm.split_requests(model)
    gm.fix_names(model)
    gm.reorder_structs(model)
    c = CodeGenerator(model, protocol_path)
    c.run()
