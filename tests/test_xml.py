import datetime
import logging
import pathlib
import uuid
from typing import Any
from xml.etree import ElementTree as ET

import pytest
from pytz import timezone

from asyncua import Client, Node, XmlExporter, new_enum, new_struct, new_struct_field, ua, uamethod
from asyncua.common.structures104 import new_enum_field, new_enum_with_id, new_struct_with_id
from asyncua.ua import uaerrors

_logger = logging.getLogger("asyncua.common.xmlimporter")
_logger.setLevel(logging.DEBUG)
_logger = logging.getLogger("asyncua.common.xmlparser")
_logger.setLevel(logging.DEBUG)

pytestmark = pytest.mark.asyncio

BASE_DIR = pathlib.Path(__file__).parent.absolute()
CUSTOM_NODES_XML_PATH = BASE_DIR / "custom_nodes.xml"
CUSTOM_NODES_NS_XML_PATH = BASE_DIR / "custom_nodesns.xml"
CUSTOM_NODES_NS_XML_PATH1 = BASE_DIR / "custom_nodesns_2.xml"
CUSTOM_NODES_NS_XML_PATH2 = BASE_DIR / "custom_nodesns_3.xml"
CUSTOM_NODES_NS_XML_PATH3 = BASE_DIR / "custom_nodesns_4.xml"
CUSTOM_NS_META_ADD_XML_PATH = BASE_DIR / "custom_ns_meta_add.xml"
CUSTOM_REQ_XML_PASS_PATH = BASE_DIR / "test_requirement_pass.xml"
CUSTOM_REQ_XML_FAIL_PATH = BASE_DIR / "test_requirement_fail.xml"
NODESET_DIR = BASE_DIR.parents[0] / "nodeset"
REQUIRED_UA_MODEL = '<RequiredModel ModelUri="http://opcfoundation.org/UA/" PublicationDate="2020-04-13T04:54:44Z"/>'
NODESET_DI = NODESET_DIR / "DI" / "Opc.Ua.Di.NodeSet2.xml"
NODESET_SCALES = NODESET_DIR / "Scales" / "Opc.Ua.Scales.NodeSet2.xml"
NODESET_PACK = NODESET_DIR / "PackML" / "Opc.Ua.PackML.NodeSet2.xml"
NODESET_TMC = NODESET_DIR / "TMC" / "Opc.Ua.TMC.NodeSet2.xml"
NODESET_IA = NODESET_DIR / "IA" / "Opc.Ua.IA.NodeSet2.xml"
NODESET_MACHINERY = NODESET_DIR / "Machinery" / "Opc.Ua.Machinery.NodeSet2.xml"
NODESET_VISION = NODESET_DIR / "MachineVision" / "Opc.Ua.MachineVision.NodeSet2.xml"
NODESET_PLASTIC_RUBBER = (
    NODESET_DIR / "PlasticsRubber" / "GeneralTypes" / "1.03" / "Opc.Ua.PlasticsRubber.GeneralTypes.NodeSet2.xml"
)


@uamethod
def func(parent, value, string):
    return value * 2


async def test_xml_import(opc):
    nodes = await opc.opc.import_xml(CUSTOM_NODES_XML_PATH)
    o = opc.opc.nodes.objects
    v = await o.get_child_from_string("1:MyXMLFolder/1:MyXMLObject/1:MyXMLVariable")
    val = await v.read_value()
    assert "StringValue" == val
    node_path = ["Types", "DataTypes", "BaseDataType", "Enumeration", "1:MyEnum", "0:EnumStrings"]
    o = await opc.opc.nodes.root.get_child(
        ua.RelativePath.from_browse_names([ua.QualifiedName.from_string(name) for name in node_path])
    )
    assert 3 == len(await o.read_value())
    # Check if method is imported
    node_path = ["Types", "ObjectTypes", "BaseObjectType", "1:MyObjectType", "1:MyMethod"]
    o = await opc.opc.nodes.root.get_child(
        ua.RelativePath.from_browse_names([ua.QualifiedName.from_string(name) for name in node_path])
    )
    assert 4 == len(await o.get_referenced_nodes())
    # Check if InputArgs are imported and can be read
    node_path = ["Types", "ObjectTypes", "BaseObjectType", "1:MyObjectType", "1:MyMethod", "InputArguments"]
    o = await opc.opc.nodes.root.get_child(
        ua.RelativePath.from_browse_names([ua.QualifiedName.from_string(name) for name in node_path])
    )
    input_arg = (await o.read_data_value()).Value.Value[0]
    assert "Context" == input_arg.Name
    await opc.opc.delete_nodes([v])
    for nodeid in nodes:
        await opc.opc.delete_nodes([opc.opc.get_node(nodeid)])


async def test_xml_import_companion_specifications(opc):
    # if not already shift the new namespaces
    await opc.server.register_namespace("http://placeholder.toincrease.nsindex")
    nodesets = [NODESET_DI, NODESET_IA, NODESET_MACHINERY, NODESET_PACK, NODESET_SCALES]
    if opc.opc == opc.server:
        # Only load in server testcase takes to long if the networklayer is involved
        nodesets += [NODESET_PLASTIC_RUBBER, NODESET_VISION]
    imported = [await opc.opc.import_xml(nodeset) for nodeset in nodesets]
    for nodeids in reversed(imported):
        for nodeid in nodeids:
            await opc.opc.delete_nodes([opc.opc.get_node(nodeid)])


async def test_xml_import_additional_ns(opc):
    # if not already shift the new namespaces
    await opc.server.register_namespace("http://placeholder.toincrease.nsindex")
    # "tests/custom_nodes.xml" isn't created with namespaces in mind, provide new test file
    # the ns=1 in to file now should be mapped to ns=2
    z = await opc.opc.import_xml(CUSTOM_NODES_NS_XML_PATH)
    ns = await opc.opc.get_namespace_index("http://examples.freeopcua.github.io/")
    o = opc.opc.nodes.objects
    o2 = await o.get_child_from_string(f"{ns}:MyBaseObject")
    assert o2 is not None
    v1 = await o.get_child_from_string(f"{ns}:MyBaseObject/{ns}:MyVar")
    assert v1 is not None
    r1 = (await o2.get_references(refs=ua.NodeIds.HasComponent))[0]
    assert ns == r1.NodeId.NamespaceIndex
    r3 = (await v1.get_references(refs=ua.NodeIds.HasComponent))[0]
    assert ns == r3.NodeId.NamespaceIndex
    for nodeid in z:
        await opc.opc.delete_nodes([opc.opc.get_node(nodeid)])


async def test_xml_import_ns_dependencies(opc):
    a = await opc.opc.import_xml(CUSTOM_NODES_NS_XML_PATH)
    b = await opc.opc.import_xml(CUSTOM_NODES_NS_XML_PATH1)
    c = await opc.opc.import_xml(CUSTOM_NODES_NS_XML_PATH2)
    d = await opc.opc.import_xml(CUSTOM_NODES_NS_XML_PATH3)
    ns = await opc.opc.get_namespace_index("http://examples.freeopcua.github.io/")
    ns2 = await opc.opc.get_namespace_index("http://examples.freeopcua.github.io/xmlfile_1/")
    ns3 = await opc.opc.get_namespace_index("http://examples.freeopcua.github.io/xmlfile_2/")
    ns4 = await opc.opc.get_namespace_index("http://examples.freeopcua.github.io/xmlfile_3/")
    o = opc.opc.nodes.objects
    o2 = await o.get_child_from_string(f"{ns}:MyBaseObject")
    assert o2 is not None
    o3 = await o2.get_child_from_string(f"{ns2}:MySecondLevel")
    assert o3 is not None
    o4 = await o3.get_child_from_string(f"{ns3}:MyThirdLevel")
    assert o4 is not None
    o5 = await o4.get_child_from_string(f"{ns4}:MyForthLevel")
    assert o5 is not None
    for imported_nodes in [a, b, c, d]:
        for nodeid in imported_nodes:
            await opc.opc.delete_nodes([opc.opc.get_node(nodeid)])


async def test_xml_export_ns_dependencies(opc, tmpdir):
    first_ns = await opc.opc.register_namespace("first_ns")
    data_type_node = await opc.opc.get_node(ua.NodeIds.UInt32).add_data_type(first_ns, "MyCustomUint32")
    second_ns = await opc.opc.register_namespace("seconds_ns")
    node = await opc.opc.nodes.objects.add_variable(
        second_ns, "xmlcustomunit32", 0, varianttype=ua.VariantType.UInt32, datatype=data_type_node.nodeid
    )
    await _test_xml_var_type(opc, tmpdir, node, "cuint32")


async def test_xml_export_reference_type_ns(opc: Any, tmpdir: Any) -> None:
    tmp_path = tmpdir.join("tmp_test_export-reftype_ns.xml").strpath
    ref_ns = await opc.opc.register_namespace("xml_reftype_ns")
    ns = await opc.opc.register_namespace("xml_reftype_user_ns")
    parent = opc.opc.get_node(ua.NodeIds.NonHierarchicalReferences)
    ref_type = await parent.add_reference_type(ref_ns, "XmlFeeds")
    pump = await opc.opc.nodes.objects.add_object(ns, "xmlpump")
    tank = await opc.opc.nodes.objects.add_object(ns, "xmltank")
    await pump.add_reference(tank.nodeid, ref_type.nodeid)
    await opc.opc.export_xml([pump, tank], tmp_path)
    await opc.opc.delete_nodes([pump, tank])
    await opc.opc.import_xml(tmp_path)
    assert await pump.get_referenced_nodes(ref_type.nodeid) == [tank]
    await opc.opc.delete_nodes([pump, tank, ref_type])


async def test_xml_method(opc, tmpdir):
    await opc.opc.register_namespace("foo")
    await opc.opc.register_namespace("bar")
    o = await opc.opc.nodes.objects.add_object(2, "xmlexportmethod")
    m = await o.add_method(
        2,
        "callme",
        func,
        [ua.Argument.scalar(ua.NodeIds.Double), ua.Argument.scalar(ua.NodeIds.String)],
        [ua.Argument.scalar(ua.NodeIds.Float)],
    )
    # set an arg dimension to a list to test list export
    inputs = await m.get_child_from_string("0:InputArguments")
    val = await inputs.read_value()
    val[0].ArrayDimensions = [2, 2]
    desc = "My nce description"
    val[0].Description = ua.LocalizedText(desc)
    await inputs.write_value(val)
    # get all nodes and export
    nodes = [o, m]
    nodes.extend(await m.get_children())
    tmp_path = tmpdir.join("tmp_test_export.xml").strpath
    await opc.opc.export_xml(nodes, tmp_path, export_values=True)
    await opc.opc.delete_nodes(nodes)
    await opc.opc.import_xml(tmp_path)
    # now see if our nodes are here
    val = await inputs.read_value()
    assert 2 == len(val)
    assert [2, 2] == val[0].ArrayDimensions
    assert desc == val[0].Description.Text


async def test_xml_vars(opc, tmpdir):
    tmp_path = tmpdir.join("tmp_test_export-vars.xml").strpath
    await opc.opc.register_namespace("foo")
    await opc.opc.register_namespace("bar")
    o = await opc.opc.nodes.objects.add_object(2, "xmlexportobj")
    v = await o.add_variable(3, "myxmlvar", 6.78, ua.VariantType.Double)
    a = await o.add_variable(3, "myxmlvar-array", [6, 1], ua.VariantType.UInt16)
    a2 = await o.add_variable(3, "myxmlvar-2dim", [[1, 2], [3, 4]], ua.VariantType.UInt32)
    a3 = await o.add_variable(3, "myxmlvar-2dim2", [[]], ua.VariantType.ByteString)
    nodes = [o, v, a, a2, a3]
    await opc.opc.export_xml(nodes, tmp_path, export_values=True)
    await opc.opc.delete_nodes(nodes)
    await opc.opc.import_xml(tmp_path)
    assert 6.78 == await v.read_value()
    assert ua.NodeIds.Double == await v.read_data_type()
    assert ua.NodeIds.UInt16 == await a.read_data_type()
    assert await a.read_value_rank() in (0, 1)
    assert [6, 1] == await a.read_value()
    assert [[1, 2], [3, 4]] == await a2.read_value()
    assert ua.NodeIds.UInt32 == await a2.read_data_type()
    assert await a2.read_value_rank() in (0, 2)
    assert [2, 2] == (await a2.read_attribute(ua.AttributeIds.ArrayDimensions)).Value.Value
    # assert a3.read_value(), [[]])  # would require special code ...
    assert ua.NodeIds.ByteString == await a3.read_data_type()
    assert await a3.read_value_rank() in (0, 2)
    assert [1, 0] == (await a3.read_attribute(ua.AttributeIds.ArrayDimensions)).Value.Value


@pytest.mark.parametrize(
    ("variant_type", "values"),
    [
        (ua.VariantType.String, ["a", None, "b"]),
        (ua.VariantType.ByteString, [None, b"a", None]),
        (ua.VariantType.ByteString, [[None, b"a"], [b"b", b"c"]]),
    ],
)
async def test_xml_export_keeps_null_array_items(
    opc: Any, tmp_path: pathlib.Path, variant_type: ua.VariantType, values: list[Any]
) -> None:
    await opc.opc.register_namespace("http://examples.freeopcua.github.io/nullitems")
    node = await opc.opc.nodes.objects.add_variable(2, "xml_null_items", values, variant_type)
    await opc.opc.export_xml([node], tmp_path / "null_items.xml", export_values=True)
    await opc.opc.delete_nodes([node])
    await opc.opc.import_xml(tmp_path / "null_items.xml")
    imported = await node.read_value()
    await opc.opc.delete_nodes([node])
    assert imported == values


async def test_xml_export_null_xml_element(opc: Any, tmp_path: pathlib.Path) -> None:
    await opc.opc.register_namespace("http://examples.freeopcua.github.io/nullitems")
    node = await opc.opc.nodes.objects.add_variable(2, "xml_null_element", ua.XmlElement(None))
    await opc.opc.export_xml([node], tmp_path / "null_element.xml", export_values=True)
    await opc.opc.delete_nodes([node])
    assert "<uax:XmlElement />" in (tmp_path / "null_element.xml").read_text()


_ARRAY_ITEMS = [
    (ua.VariantType.Int32, [1, 2]),
    (ua.VariantType.String, ["a", "b"]),
    (ua.VariantType.Guid, [uuid.UUID(int=1), uuid.UUID(int=2)]),
    (ua.VariantType.NodeId, [ua.NodeId(1, 2), ua.NodeId("b", 2)]),
    (ua.VariantType.ExpandedNodeId, [ua.ExpandedNodeId(1, 2), ua.ExpandedNodeId("b", 2)]),
    (ua.VariantType.QualifiedName, [ua.QualifiedName("a", 2), ua.QualifiedName("b", 2)]),
    (ua.VariantType.LocalizedText, [ua.LocalizedText("a", "en"), ua.LocalizedText("b")]),
    (ua.VariantType.StatusCode, [ua.StatusCode(), ua.StatusCode(ua.StatusCodes.BadTimeout)]),
    (ua.VariantType.XmlElement, [ua.XmlElement("<a/>"), ua.XmlElement("<b/>")]),
    (ua.VariantType.ExtensionObject, [ua.Range(1.0, 2.0), ua.Range(3.0, 4.0)]),
]


@pytest.mark.parametrize(("variant_type", "items"), _ARRAY_ITEMS, ids=[vtype.name for vtype, _ in _ARRAY_ITEMS])
@pytest.mark.parametrize("shape", ["empty", "matrix"])
async def test_xml_array_values(
    opc: Any, tmp_path: pathlib.Path, variant_type: ua.VariantType, items: list[Any], shape: str
) -> None:
    await opc.opc.register_namespace("http://examples.freeopcua.github.io/arrayvalues")
    values: list[Any] = [] if shape == "empty" else [items, items[::-1], items]
    datatype = ua.NodeIds.Range if variant_type == ua.VariantType.ExtensionObject else None
    node = await opc.opc.nodes.objects.add_variable(2, "xml_array_value", values, variant_type, datatype)
    await opc.opc.export_xml([node], tmp_path / "array.xml", export_values=True)
    await opc.opc.delete_nodes([node])
    await opc.opc.import_xml(tmp_path / "array.xml")
    imported = (await node.read_data_value()).Value
    await opc.opc.delete_nodes([node])
    assert imported.VariantType == variant_type
    assert imported.is_array
    assert imported.Value == values


async def test_xml_ns(opc, tmpdir):
    """
    This test is far too complicated but catches a lot of things...
    """
    ns_array = await opc.opc.get_namespace_array()
    if len(ns_array) < 3:
        await opc.opc.register_namespace("dummy_ns")
    ref_ns = await opc.opc.register_namespace("ref_namespace")
    new_ns = await opc.opc.register_namespace("my_new_namespace")
    bname_ns = await opc.opc.register_namespace("bname_namespace")
    o = await opc.opc.nodes.objects.add_object(0, "xmlns0")
    onew = await opc.opc.nodes.objects.add_object(new_ns, "xmlns_new")
    vnew = await onew.add_variable(new_ns, "xmlns_new_var", 9.99)
    o_no_export = await opc.opc.nodes.objects.add_object(ref_ns, "xmlns_parent")
    v_no_parent = await o_no_export.add_variable(new_ns, "xmlns_new_var_no_parent", 9.99)
    o_bname = await onew.add_object_with_id(ua.NodeId(4000, new_ns), ua.QualifiedName("BNAME", bname_ns))
    nodes = [o, onew, vnew, v_no_parent, o_bname]
    tmp_path = tmpdir.join("tmp_test_export-ns.xml").strpath
    await opc.opc.export_xml(nodes, tmp_path, export_values=True)
    # delete node and change index og new_ns before re-importing
    await opc.opc.delete_nodes(nodes)
    ns_node = opc.opc.get_node(ua.NodeIds.Server_NamespaceArray)
    nss = await ns_node.read_value()
    nss.remove("my_new_namespace")
    # nss.remove("ref_namespace")
    nss.remove("bname_namespace")
    await ns_node.write_value(nss)
    new_ns = await opc.opc.register_namespace("my_new_namespace_offsett")
    new_ns = await opc.opc.register_namespace("my_new_namespace")
    _ = await opc.opc.import_xml(tmp_path)
    with pytest.raises(uaerrors.BadNodeIdUnknown):
        await onew.read_browse_name()
    # since my_new_namesspace2 is referenced byt a node it should have been reimported
    nss = await opc.opc.get_namespace_array()
    assert "bname_namespace" in nss
    # get index of namespaces after import
    new_ns = await opc.opc.register_namespace("my_new_namespace")
    bname_ns = await opc.opc.register_namespace("bname_namespace")

    nnode = Node(onew.session, ua.NodeId(Identifier=onew.nodeid.Identifier, NamespaceIndex=new_ns))
    await nnode.read_browse_name()
    vnew2 = (await nnode.get_children())[0]
    assert vnew2.nodeid.NamespaceIndex == new_ns


async def test_xml_import_binary_encoded_extension_object(opc: Any) -> None:
    xml = """
    <UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd" xmlns:uax="http://opcfoundation.org/UA/2008/02/Types.xsd">
      <NamespaceUris>
        <Uri>http://examples.freeopcua.github.io/binaryextobj</Uri>
      </NamespaceUris>
      <UAVariable NodeId="ns=1;i=6001" BrowseName="1:BinaryRange" DataType="i=884" ParentNodeId="i=85">
        <DisplayName>BinaryRange</DisplayName>
        <References>
          <Reference ReferenceType="i=47" IsForward="false">i=85</Reference>
          <Reference ReferenceType="i=40">i=63</Reference>
        </References>
        <Value>
          <uax:ExtensionObject>
            <uax:TypeId>
              <uax:Identifier>i=886</uax:Identifier>
            </uax:TypeId>
            <uax:Body>
              <uax:ByteString>AAAAAAAAJMAAAAAAAFBvQA==</uax:ByteString>
            </uax:Body>
          </uax:ExtensionObject>
        </Value>
      </UAVariable>
    </UANodeSet>
    """
    nodes = [opc.opc.get_node(nodeid) for nodeid in await opc.opc.import_xml_string(xml)]
    assert await nodes[0].read_value() == ua.Range(Low=-10.0, High=250.5)
    await opc.opc.delete_nodes(nodes)


async def test_xml_import_binary_encoded_extension_object_unknown_type(opc: Any) -> None:
    uri = "http://examples.freeopcua.github.io/binaryextobj_unknown"
    xml = f"""
    <UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd" xmlns:uax="http://opcfoundation.org/UA/2008/02/Types.xsd">
      <NamespaceUris>
        <Uri>{uri}</Uri>
      </NamespaceUris>
      <UAVariable NodeId="ns=1;i=6002" BrowseName="1:BinaryUnknown" DataType="i=22" ParentNodeId="i=85">
        <DisplayName>BinaryUnknown</DisplayName>
        <References>
          <Reference ReferenceType="i=47" IsForward="false">i=85</Reference>
          <Reference ReferenceType="i=40">i=63</Reference>
        </References>
        <Value>
          <uax:ExtensionObject>
            <uax:TypeId>
              <uax:Identifier>ns=1;i=5005</uax:Identifier>
            </uax:TypeId>
            <uax:Body>
              <uax:ByteString>AQID</uax:ByteString>
            </uax:Body>
          </uax:ExtensionObject>
        </Value>
      </UAVariable>
    </UANodeSet>
    """
    nodes = [opc.opc.get_node(nodeid) for nodeid in await opc.opc.import_xml_string(xml)]
    ns = await opc.opc.get_namespace_index(uri)
    value = await nodes[0].read_value()
    assert value == ua.ExtensionObject(TypeId=ua.NodeId(5005, ns), Body=b"\x01\x02\x03")


async def test_xml_import_values_without_whitespace(opc: Any) -> None:
    xml = (
        '<UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd"'
        ' xmlns:uax="http://opcfoundation.org/UA/2008/02/Types.xsd">'
        "<NamespaceUris><Uri>http://examples.freeopcua.github.io/compactvalues</Uri></NamespaceUris>"
        '<UAVariable NodeId="ns=1;i=7001" BrowseName="1:CompactQualifiedName" DataType="i=20" ParentNodeId="i=85">'
        "<DisplayName>CompactQualifiedName</DisplayName>"
        '<References><Reference ReferenceType="i=47" IsForward="false">i=85</Reference></References>'
        "<Value><uax:QualifiedName><uax:NamespaceIndex>0</uax:NamespaceIndex>"
        "<uax:Name>Foo</uax:Name></uax:QualifiedName></Value>"
        "</UAVariable>"
        '<UAVariable NodeId="ns=1;i=7002" BrowseName="1:CompactLocalizedText" DataType="i=21" ParentNodeId="i=85">'
        "<DisplayName>CompactLocalizedText</DisplayName>"
        '<References><Reference ReferenceType="i=47" IsForward="false">i=85</Reference></References>'
        "<Value><uax:LocalizedText><uax:Locale>en</uax:Locale>"
        "<uax:Text>Hello</uax:Text></uax:LocalizedText></Value>"
        "</UAVariable>"
        '<UAVariable NodeId="ns=1;i=7003" BrowseName="1:CompactList" DataType="i=6" ValueRank="1"'
        ' ParentNodeId="i=85">'
        "<DisplayName>CompactList</DisplayName>"
        '<References><Reference ReferenceType="i=47" IsForward="false">i=85</Reference></References>'
        "<Value><uax:ListOfInt32><uax:Int32>1</uax:Int32><uax:Int32>2</uax:Int32></uax:ListOfInt32></Value>"
        "</UAVariable>"
        "</UANodeSet>"
    )
    nodes = [opc.opc.get_node(nodeid) for nodeid in await opc.opc.import_xml_string(xml)]
    qualified_name, localized_text, int_list = sorted(nodes, key=lambda node: node.nodeid.Identifier)
    assert await qualified_name.read_value() == ua.QualifiedName("Foo", 0)
    assert await localized_text.read_value() == ua.LocalizedText("Hello", "en")
    assert await int_list.read_value() == [1, 2]
    await opc.opc.delete_nodes(nodes)


async def test_xml_import_maps_namespaces_of_values(opc: Any) -> None:
    await opc.opc.register_namespace("http://examples.freeopcua.github.io/valuens_other")
    uri = "http://examples.freeopcua.github.io/valuens"
    qualified_name = "<uax:NamespaceIndex>1</uax:NamespaceIndex><uax:Name>Lock</uax:Name>"
    node_id = "<uax:Identifier>ns=1;s=target</uax:Identifier>"
    values = [
        f"<uax:QualifiedName>{qualified_name}</uax:QualifiedName>",
        f"<uax:ListOfQualifiedName><uax:QualifiedName>{qualified_name}</uax:QualifiedName></uax:ListOfQualifiedName>",
        f"<uax:NodeId>{node_id}</uax:NodeId>",
        f"<uax:ListOfNodeId><uax:NodeId>{node_id}</uax:NodeId></uax:ListOfNodeId>",
        f"<uax:ExpandedNodeId>{node_id}</uax:ExpandedNodeId>",
        (
            "<uax:ExtensionObject><uax:TypeId><uax:Identifier>i=601</uax:Identifier></uax:TypeId><uax:Body>"
            f"<uax:SimpleAttributeOperand><uax:BrowsePath><uax:QualifiedName>{qualified_name}</uax:QualifiedName>"
            "</uax:BrowsePath></uax:SimpleAttributeOperand></uax:Body></uax:ExtensionObject>"
        ),
    ]
    variables = "".join(
        f'<UAVariable NodeId="ns=1;i={i}" BrowseName="1:Value{i}" DataType="i=24" ParentNodeId="i=85">'
        f"<DisplayName>Value{i}</DisplayName>"
        '<References><Reference ReferenceType="i=47" IsForward="false">i=85</Reference></References>'
        f"<Value>{value}</Value></UAVariable>"
        for i, value in enumerate(values, 7101)
    )
    nodeids = await opc.opc.import_xml_string(
        '<UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd"'
        ' xmlns:uax="http://opcfoundation.org/UA/2008/02/Types.xsd">'
        f"<NamespaceUris><Uri>{uri}</Uri></NamespaceUris>{variables}</UANodeSet>"
    )
    ns = await opc.opc.get_namespace_index(uri)
    assert ns != 1
    nodes = [opc.opc.get_node(nodeid) for nodeid in nodeids]
    name, names, nodeid, nodeid_list, expanded, operand = [await node.read_value() for node in nodes]
    assert name == ua.QualifiedName("Lock", ns)
    assert names == [ua.QualifiedName("Lock", ns)]
    assert nodeid == ua.NodeId("target", ns)
    assert nodeid_list == [ua.NodeId("target", ns)]
    assert expanded == ua.ExpandedNodeId("target", ns)
    assert operand.BrowsePath == [ua.QualifiedName("Lock", ns)]
    await opc.opc.delete_nodes(nodes)


@pytest.mark.parametrize("name", ["Default Binary", "Default XML", "Default JSON"])
async def test_xml_import_encoding_object_without_parent(opc: Any, name: str) -> None:
    xml = f"""
    <UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd">
      <NamespaceUris>
        <Uri>http://examples.freeopcua.github.io/encodingwithoutparent</Uri>
      </NamespaceUris>
      <UAObject NodeId="ns=1;i=5001" BrowseName="{name}">
        <DisplayName>{name}</DisplayName>
        <References>
          <Reference ReferenceType="i=40">i=76</Reference>
        </References>
      </UAObject>
      <UAObject NodeId="ns=1;i=5002" BrowseName="1:AfterEncoding" ParentNodeId="i=85">
        <DisplayName>AfterEncoding</DisplayName>
        <References>
          <Reference ReferenceType="i=35" IsForward="false">i=85</Reference>
          <Reference ReferenceType="i=40">i=58</Reference>
        </References>
      </UAObject>
    </UANodeSet>
    """
    await opc.opc.import_xml_string(xml)
    idx = await opc.opc.get_namespace_index("http://examples.freeopcua.github.io/encodingwithoutparent")
    node = opc.opc.get_node(ua.NodeId(5002, idx))
    assert await node.read_browse_name() == ua.QualifiedName("AfterEncoding", idx)
    await opc.opc.delete_nodes([node])


async def test_xml_import_skips_design_tool_only_nodes(opc: Any) -> None:
    xml = """
    <UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd">
      <NamespaceUris><Uri>http://examples.freeopcua.github.io/designtoolonly</Uri></NamespaceUris>
      <UAObject NodeId="ns=1;i=7101" BrowseName="1:OnlyForDesignTools" DesignToolOnly="true">
        <DisplayName>OnlyForDesignTools</DisplayName>
        <References><Reference ReferenceType="i=40">i=58</Reference></References>
      </UAObject>
      <UAObject NodeId="ns=1;i=7102" BrowseName="1:InAddressSpace" ParentNodeId="i=85">
        <DisplayName>InAddressSpace</DisplayName>
        <References>
          <Reference ReferenceType="i=40">i=58</Reference>
          <Reference ReferenceType="i=35" IsForward="false">i=85</Reference>
        </References>
      </UAObject>
    </UANodeSet>
    """
    nodes = [opc.opc.get_node(nodeid) for nodeid in await opc.opc.import_xml_string(xml)]
    assert [(await node.read_browse_name()).Name for node in nodes] == ["InAddressSpace"]
    await opc.opc.delete_nodes(nodes)


async def test_xml_import_parent_node_id_uses_reference_from_parent(opc: Any) -> None:
    xml = """
    <UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd">
      <NamespaceUris><Uri>http://examples.freeopcua.github.io/parentnodeid</Uri></NamespaceUris>
      <UAObject NodeId="ns=1;i=7201" BrowseName="1:Folder">
        <DisplayName>Folder</DisplayName>
        <References>
          <Reference ReferenceType="i=40">i=61</Reference>
          <Reference ReferenceType="i=35" IsForward="false">i=85</Reference>
          <Reference ReferenceType="i=35">ns=1;i=7202</Reference>
        </References>
      </UAObject>
      <UAObject NodeId="ns=1;i=7202" BrowseName="1:Child" ParentNodeId="ns=1;i=7201">
        <DisplayName>Child</DisplayName>
        <References><Reference ReferenceType="i=40">i=61</Reference></References>
      </UAObject>
    </UANodeSet>
    """
    nodes = [opc.opc.get_node(nodeid) for nodeid in await opc.opc.import_xml_string(xml)]
    folder, child = sorted(nodes, key=lambda node: node.nodeid.Identifier)
    refs = await folder.get_references(ua.NodeIds.HierarchicalReferences, ua.BrowseDirection.Forward)
    assert [(ref.NodeId.Identifier, ref.ReferenceTypeId.Identifier) for ref in refs] == [(7202, ua.ObjectIds.Organizes)]
    assert await folder.get_children() == [child]
    await opc.opc.delete_nodes(nodes)


async def test_xml_import_reference_type_symmetric(opc: Any) -> None:
    xml = """
    <UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd">
      <NamespaceUris>
        <Uri>http://examples.freeopcua.github.io/reftypes</Uri>
      </NamespaceUris>
      <UAReferenceType NodeId="ns=1;i=5001" BrowseName="1:HasPlainRef">
        <DisplayName>HasPlainRef</DisplayName>
        <References>
          <Reference ReferenceType="i=45" IsForward="false">i=32</Reference>
        </References>
      </UAReferenceType>
      <UAReferenceType NodeId="ns=1;i=5002" BrowseName="1:HasSymmetricRef" Symmetric="true">
        <DisplayName>HasSymmetricRef</DisplayName>
        <References>
          <Reference ReferenceType="i=45" IsForward="false">i=32</Reference>
        </References>
      </UAReferenceType>
    </UANodeSet>
    """
    nodes = [opc.opc.get_node(nodeid) for nodeid in await opc.opc.import_xml_string(xml)]
    plain, symmetric = sorted(nodes, key=lambda node: node.nodeid.Identifier)
    assert (await plain.read_attribute(ua.AttributeIds.IsAbstract)).Value.Value is False
    assert (await plain.read_attribute(ua.AttributeIds.Symmetric)).Value.Value is False
    assert (await symmetric.read_attribute(ua.AttributeIds.Symmetric)).Value.Value is True
    await opc.opc.delete_nodes(nodes)


async def test_xml_import_struct_default_encoding_is_binary(opc: Any, restore_ua_registry: Any) -> None:
    name = f"BinaryEncodingLastStruct{type(opc.opc).__name__}"
    xml = f"""
    <UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd">
      <NamespaceUris>
        <Uri>http://examples.freeopcua.github.io/binaryencodinglast</Uri>
      </NamespaceUris>
      <UADataType NodeId="ns=1;i=3001" BrowseName="1:{name}">
        <DisplayName>{name}</DisplayName>
        <References>
          <Reference ReferenceType="i=38">ns=1;i=5001</Reference>
          <Reference ReferenceType="i=38">ns=1;i=5002</Reference>
          <Reference ReferenceType="i=38">ns=1;i=5003</Reference>
          <Reference ReferenceType="i=45" IsForward="false">i=22</Reference>
        </References>
        <Definition Name="1:{name}">
          <Field Name="Number" DataType="i=6"/>
        </Definition>
      </UADataType>
      <UAObject NodeId="ns=1;i=5001" BrowseName="Default XML">
        <DisplayName>Default XML</DisplayName>
        <References>
          <Reference ReferenceType="i=38" IsForward="false">ns=1;i=3001</Reference>
          <Reference ReferenceType="i=40">i=76</Reference>
        </References>
      </UAObject>
      <UAObject NodeId="ns=1;i=5002" BrowseName="Default JSON">
        <DisplayName>Default JSON</DisplayName>
        <References>
          <Reference ReferenceType="i=38" IsForward="false">ns=1;i=3001</Reference>
          <Reference ReferenceType="i=40">i=76</Reference>
        </References>
      </UAObject>
      <UAObject NodeId="ns=1;i=5003" BrowseName="Default Binary">
        <DisplayName>Default Binary</DisplayName>
        <References>
          <Reference ReferenceType="i=38" IsForward="false">ns=1;i=3001</Reference>
          <Reference ReferenceType="i=40">i=76</Reference>
        </References>
      </UAObject>
    </UANodeSet>
    """
    nodes = [opc.opc.get_node(nodeid) for nodeid in await opc.opc.import_xml_string(xml)]
    idx = await opc.opc.get_namespace_index("http://examples.freeopcua.github.io/binaryencodinglast")
    datatype = opc.opc.get_node(ua.NodeId(3001, idx))
    binary_encoding = ua.NodeId(5003, idx)
    assert (await datatype.read_data_type_definition()).DefaultEncodingId == binary_encoding
    assert ua.extension_objects_by_typeid[binary_encoding] is getattr(ua, name)
    await opc.opc.delete_nodes(nodes)


async def test_xml_roundtrip_historizing(opc, tmpdir):
    tmp_path = tmpdir.join("tmp_test_export-historizing.xml").strpath
    v = await opc.opc.nodes.objects.add_variable(await opc.opc.register_namespace("xmlhist"), "xmlhistorizing", 1)
    await v.write_attribute(ua.AttributeIds.Historizing, ua.DataValue(ua.Variant(True, ua.VariantType.Boolean)))
    await opc.opc.export_xml([v], tmp_path, export_values=True)
    await opc.opc.delete_nodes([v])
    await opc.opc.import_xml(tmp_path)
    assert (await v.read_attribute(ua.AttributeIds.Historizing)).Value.Value is True
    await opc.opc.delete_nodes([v])


async def test_xml_invalid_ns(opc, tmpdir):
    # Import a XML where a namespace index does not relate to a namespace URI
    xml = """
    <UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd" xmlns:uax="http://opcfoundation.org/UA/2008/02/Types.xsd" xmlns:xsd="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
      <NamespaceUris>
      </NamespaceUris>
      <Aliases>
        <Alias Alias="Boolean">i=1</Alias>
        <Alias Alias="String">i=12</Alias>
        <Alias Alias="HasTypeDefinition">i=40</Alias>
        <Alias Alias="HasComponent">i=47</Alias>
      </Aliases>
      <UAVariable BrowseName="50:xmlstring" DataType="String" NodeId="ns=50;s=test_xml.string.nillable" ParentNodeId="i=85">
        <DisplayName>xmlstring</DisplayName>
        <Description>xmlstring</Description>
        <References>
          <Reference IsForward="false" ReferenceType="HasComponent">i=85</Reference>
          <Reference ReferenceType="HasTypeDefinition">i=63</Reference>
        </References>
        <Value>
            <uax:String></uax:String>
        </Value>
      </UAVariable>
    </UANodeSet>
    """
    with pytest.raises(ua.UaError):
        _ = await opc.opc.import_xml_string(xml)
    # Export a XML where a namespace index does not relate to a registered namespace
    o50 = await opc.opc.nodes.objects.add_object(50, "xmlns50")
    tmp_path = tmpdir.join("tmp_test_export-ns.xml").strpath
    with pytest.raises(ua.UaError):
        await opc.opc.export_xml([o50], tmp_path, export_values=True)


async def test_xml_float(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(2, "xmlfloat", 5.67)
    dtype = await o.read_data_type()
    dv = await o.read_data_value()
    tmp_path = tmpdir.join("tmp_test_export-float.xml").strpath
    await opc.opc.export_xml([o], tmp_path, export_values=True)
    await opc.opc.delete_nodes([o])
    new_nodes = await opc.opc.import_xml(tmp_path)
    o2 = opc.opc.get_node(new_nodes[0])
    assert o2 == o
    assert await o2.read_data_type() == dtype
    assert (await o2.read_data_value()).Value == dv.Value
    await opc.opc.delete_nodes([o, o2])


async def test_xml_bool(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(2, "xmlbool", True)
    await _test_xml_var_type(opc, tmpdir, o, "bool")
    await opc.opc.delete_nodes([o])


async def test_xml_string(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(2, "xmlstring", "mystring")
    await _test_xml_var_type(opc, tmpdir, o, "string")
    await opc.opc.delete_nodes([o])


async def test_xml_string_with_null_description(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(2, "xmlstring", "mystring")
    await o.write_attribute(ua.AttributeIds.Description, ua.DataValue(ua.Variant.from_python(ua.LocalizedText())))
    o2 = await _test_xml_var_type(opc, tmpdir, o, "string")
    assert await o.read_description() == await o2.read_description()
    await opc.opc.delete_nodes([o, o2])


async def test_xml_string_array(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(2, "xmlstringarray", ["mystring2", "mystring3"])
    node2 = await _test_xml_var_type(opc, tmpdir, o, "stringarray")
    _ = await node2.read_data_value()
    await opc.opc.delete_nodes([o, node2])


async def test_xml_guid(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(2, "xmlguid", uuid.uuid4())
    await _test_xml_var_type(opc, tmpdir, o, "guid")
    await opc.opc.delete_nodes([o])


async def test_xml_guid_array(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(2, "xmlguid", [uuid.uuid4(), uuid.uuid4()])
    await _test_xml_var_type(opc, tmpdir, o, "guid_array")
    await opc.opc.delete_nodes([o])


async def test_xml_datetime(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(
        3, "myxmlvar-dt", datetime.datetime.now(datetime.UTC), ua.VariantType.DateTime
    )
    await _test_xml_var_type(opc, tmpdir, o, "datetime")
    await opc.opc.delete_nodes([o])


async def test_xml_datetime_array(opc, tmpdir):
    naive = datetime.datetime.now()
    values = [naive, datetime.datetime.now(datetime.UTC), datetime.datetime.now(timezone("Asia/Tokyo"))]
    o = await opc.opc.nodes.objects.add_variable(3, "myxmlvar-array", values, ua.VariantType.DateTime)
    node2 = await _test_xml_var_type(opc, tmpdir, o, "datetime_array", test_equality=False)
    assert await node2.read_value() == [naive.replace(tzinfo=datetime.UTC), *values[1:]]
    await opc.opc.delete_nodes([node2])


async def test_xml_datetime_export_format(opc):
    idx = await opc.opc.register_namespace("http://examples.freeopcua.github.io/datetime_format")
    dt = datetime.datetime(2021, 9, 22, 8, 30, 15, 250000, tzinfo=datetime.UTC)
    o = await opc.opc.nodes.objects.add_variable(idx, "myxmlvar-dt-format", dt, ua.VariantType.DateTime)
    exporter = XmlExporter(opc.opc, export_values=True)
    await exporter.build_etree([o])
    await opc.opc.delete_nodes([o])
    values = [el.text for el in exporter.etree.iter("uax:DateTime")]
    assert values == ["2021-09-22T08:30:15.250000+00:00"]


async def test_xml_qualifiedname(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(2, "xmlltext", ua.QualifiedName("mytext", 5))
    await _test_xml_var_type(opc, tmpdir, o, "qualified_name")
    await opc.opc.delete_nodes([o])


async def test_xml_qualifiedname_array(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(
        2, "xmlltext_array", [ua.QualifiedName("erert", 5), ua.QualifiedName("erert33", 6)]
    )
    await _test_xml_var_type(opc, tmpdir, o, "qualified_name_array")
    await opc.opc.delete_nodes([o])


async def test_xml_xmlelement(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(2, "xmllxmlelement", ua.XmlElement("XMLElem"))
    await _test_xml_var_type(opc, tmpdir, o, "xmlelement")
    await opc.opc.delete_nodes([o])


async def test_xml_xmlelement_array(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(
        2, "xmllxmlelement_array", [ua.XmlElement("XMLElem1"), ua.XmlElement("XMLElem2")], ua.VariantType.XmlElement
    )
    await _test_xml_var_type(opc, tmpdir, o, "xmlelement_array")
    await opc.opc.delete_nodes([o])


async def test_xml_expanded_nodeid(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(
        2, "xmllexpandednodeid", ua.ExpandedNodeId(32, 1, None, "urn://testxml", 1)
    )
    await _test_xml_var_type(opc, tmpdir, o, "expanded_nodeid")
    await opc.opc.delete_nodes([o])


async def test_xml_expanded_nodeid_array(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(
        2,
        "xmllexpandednodeid_array",
        [ua.ExpandedNodeId(32, 1, None, "urn://testxml", 1), ua.ExpandedNodeId(33, 5, None, "urn://testxml2", 2)],
    )
    await _test_xml_var_type(opc, tmpdir, o, "expanded_nodeid_array")
    await opc.opc.delete_nodes([o])


async def test_xml_expanded_nodeid_in_namespace_zero(opc, tmpdir):
    # ns=0 is always in the export namespace table
    o = await opc.opc.nodes.objects.add_variable(
        2, "xmlexpandednodeid_ns0", ua.ExpandedNodeId(70000, 0, None, "urn://testxml", 1)
    )
    o2 = await _test_xml_var_type(opc, tmpdir, o, "expanded_nodeid_ns0")
    # ExpandedNodeId equality ignores NamespaceUri and ServerIndex, so check them
    val = await o2.read_value()
    assert (val.NamespaceUri, val.ServerIndex) == ("urn://testxml", 1)
    await opc.opc.delete_nodes([o2])


async def test_xml_nodeid_array(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(
        2, "xmlnodeid_array", [ua.NodeId(1, 0), ua.NodeId("x", 0)], ua.VariantType.NodeId
    )
    await _test_xml_var_type(opc, tmpdir, o, "nodeid_array")
    await opc.opc.delete_nodes([o])


async def test_xml_bytestring(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(2, "xmlltext", b"mytext", ua.VariantType.ByteString)
    await _test_xml_var_type(opc, tmpdir, o, "bytestring")
    await opc.opc.delete_nodes([o])


async def test_xml_statuscode(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(
        2, "xmllstatuscode", ua.StatusCode(value=ua.StatusCodes.BadNodeIdInvalid)
    )
    await _test_xml_var_type(opc, tmpdir, o, "statuscode")
    await opc.opc.delete_nodes([o])


async def test_xml_statuscode_array(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(
        2,
        "xmllstatuscode_array",
        [ua.StatusCode(value=ua.StatusCodes.BadNodeIdInvalid), ua.StatusCode(value=ua.StatusCodes.BadNodeIdExists)],
    )
    await _test_xml_var_type(opc, tmpdir, o, "statuscode_array")
    await opc.opc.delete_nodes([o])


async def test_xml_bytestring_array(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(
        2, "xmlltext_array", [b"mytext", b"errsadf"], ua.VariantType.ByteString
    )
    await _test_xml_var_type(opc, tmpdir, o, "bytestring_array")
    await opc.opc.delete_nodes([o])


async def test_xml_localizedtext(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(2, "xmlltext", ua.LocalizedText("mytext"))
    await _test_xml_var_type(opc, tmpdir, o, "localized_text")
    await opc.opc.delete_nodes([o])


async def test_xml_localizedtext_with_locale(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(2, "xmlltext", ua.LocalizedText("mytext", "en-US"))
    await _test_xml_var_type(opc, tmpdir, o, "localized_text")
    await opc.opc.delete_nodes([o])


async def test_xml_localizedtext_array(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(
        2, "xmlltext_array", [ua.LocalizedText("erert"), ua.LocalizedText("erert33")]
    )
    await _test_xml_var_type(opc, tmpdir, o, "localized_text_array")
    await opc.opc.delete_nodes([o])


async def test_xml_localizedtext_array_with_locale(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(
        2,
        "xmlltext_array",
        [ua.LocalizedText(Text="erert", Locale="en"), ua.LocalizedText(Text="erert33", Locale="de")],
    )
    await _test_xml_var_type(opc, tmpdir, o, "localized_text_array")
    await opc.opc.delete_nodes([o])


async def test_xml_value_in_other_namespace(opc: Any, tmpdir: Any) -> None:
    node_ns = await opc.opc.register_namespace("http://examples.freeopcua.github.io/export_value")
    values = [
        ua.QualifiedName("name", 1),
        ua.NodeId("id", 1),
        [ua.NodeId("id", 1), ua.NodeId("id", node_ns)],
        ua.SimpleAttributeOperand(BrowsePath=[ua.QualifiedName("name", 1)]),
        ua.Argument(Name="arg", DataType=ua.NodeId("id", 1)),
    ]
    for value in values:
        node = await opc.opc.nodes.objects.add_variable(node_ns, "xmlvalue", value)
        node = await _test_xml_var_type(opc, tmpdir, node, "value_ns")
        await opc.opc.delete_nodes([node])


async def test_xml_variable_type_value_in_other_namespace(opc: Any, tmpdir: Any) -> None:
    node_ns = await opc.opc.register_namespace("http://examples.freeopcua.github.io/export_type_value")
    value = [ua.NodeId("id", 1), ua.NodeId("id", node_ns)]
    item = ua.AddNodesItem(
        RequestedNewNodeId=ua.NodeId("xmlvaluetype", node_ns),
        BrowseName=ua.QualifiedName("xmlvaluetype", node_ns),
        NodeClass=ua.NodeClass.VariableType,
        ParentNodeId=ua.NodeIds.BaseDataVariableType,
        ReferenceTypeId=ua.NodeIds.HasSubtype,
        NodeAttributes=ua.VariableTypeAttributes(
            DisplayName=ua.LocalizedText("xmlvaluetype"),
            DataType=ua.NodeIds.NodeId,
            Value=ua.Variant(value, ua.VariantType.NodeId),
        ),
    )
    results = await opc.opc.nodes.objects.session.add_nodes([item])
    vtype = opc.opc.get_node(results[0].AddedNodeId)
    path = tmpdir.join("tmp_test_export-type_value_ns.xml").strpath
    await opc.opc.export_xml([vtype], path)
    await opc.opc.delete_nodes([vtype])
    await opc.opc.import_xml(path)
    assert await vtype.read_value() == value
    await opc.opc.delete_nodes([vtype])


@pytest.mark.parametrize(
    "datatype, value, rank",
    [
        ("Double", 0.0, ua.ValueRank.Scalar),
        ("Byte", 0, ua.ValueRank.Scalar),
        ("Boolean", False, ua.ValueRank.Scalar),
        ("Int32", [], ua.ValueRank.OneDimension),
    ],
)
async def test_xml_variable_type_falsy_value(
    opc: Any, tmpdir: Any, datatype: str, value: Any, rank: ua.ValueRank
) -> None:
    idx = await opc.opc.register_namespace("http://examples.freeopcua.github.io/falsy_value")
    parent = opc.opc.get_node(ua.NodeIds.BaseDataVariableType)
    vtype = await parent.add_variable_type(idx, "xmlfalsyvalue", getattr(ua.NodeIds, datatype))
    await vtype.write_value_rank(rank)
    await vtype.write_value(value, ua.VariantType[datatype])
    node = await _test_xml_var_type(opc, tmpdir, vtype, "falsy_value")
    await opc.opc.delete_nodes([node])


async def test_xml_nodeid(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(2, "xmlnodeid", ua.NodeId("mytext", 1))
    await _test_xml_var_type(opc, tmpdir, o, "nodeid")
    await opc.opc.delete_nodes([o])


async def test_xml_ext_obj(opc, tmpdir):
    arg = ua.Argument()
    arg.DataType = ua.NodeIds.Float
    arg.Description = ua.LocalizedText("Nice description")
    arg.ArrayDimensions = [1, 2, 3]
    arg.Name = "MyArg"
    node = await opc.opc.nodes.objects.add_variable(2, "xmlexportobj2", arg)
    node2 = await _test_xml_var_type(opc, tmpdir, node, "ext_obj", test_equality=False)
    arg2 = await node2.read_value()
    assert arg.Name == arg2.Name
    assert arg.ArrayDimensions == arg2.ArrayDimensions
    assert arg.Description == arg2.Description
    assert arg.DataType == arg2.DataType
    await opc.opc.delete_nodes([node, node2])


async def test_xml_ext_obj_array(opc, tmpdir):
    arg = ua.Argument()
    arg.DataType = ua.NodeIds.Float
    arg.Description = ua.LocalizedText("Nice description")
    arg.ArrayDimensions = [1, 2, 3]
    arg.Name = "MyArg"
    arg2 = ua.Argument()
    arg2.DataType = ua.NodeIds.Int32
    arg2.Description = ua.LocalizedText("Nice description2")
    arg2.ArrayDimensions = [4, 5, 6]
    arg2.Name = "MyArg2"
    args = [arg, arg2]
    node = await opc.opc.nodes.objects.add_variable(2, "xmlexportobj2", args)
    node2 = await _test_xml_var_type(opc, tmpdir, node, "ext_obj_array", test_equality=False)
    read_args = await node2.read_value()
    for i, arg in enumerate(read_args):
        assert args[i].Name == read_args[i].Name
        assert args[i].ArrayDimensions == read_args[i].ArrayDimensions
        assert args[i].Description == read_args[i].Description
        assert args[i].DataType == read_args[i].DataType
    await opc.opc.delete_nodes([node, node2])


async def test_xml_enum(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(
        2, "xmlenum", 0, varianttype=ua.VariantType.Int32, datatype=ua.NodeIds.ApplicationType
    )
    await _test_xml_var_type(opc, tmpdir, o, "enum")
    await opc.opc.delete_nodes([o])


async def test_xml_enumvalues(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(
        2, "xmlenumvalues", 0, varianttype=ua.VariantType.UInt32, datatype=ua.NodeIds.AttributeWriteMask
    )
    await _test_xml_var_type(opc, tmpdir, o, "enumvalues")
    await opc.opc.delete_nodes([o])


async def test_xml_enum_fields(opc, tmpdir):
    idx = 1
    field_0 = new_enum_field("tata", "My nice description.")
    field_1 = new_enum_field("titi")
    my_enum = await new_enum(
        opc.opc,
        idx,
        "MyEnum",
        [
            field_0,
            "titi",
        ],
    )
    tmp_path = tmpdir.join("export-enum-fields.xml").strpath
    await opc.opc.export_xml([my_enum], tmp_path, export_values=True)
    await opc.opc.delete_nodes([my_enum])
    new_nodes = await opc.opc.import_xml(tmp_path)
    imported_my_enum = opc.opc.get_node(new_nodes[0])
    assert my_enum == imported_my_enum
    imported_edef = await imported_my_enum.read_data_type_definition()
    for i, field in enumerate([field_0, field_1]):
        assert imported_edef.Fields[i].Name == field.Name
        assert imported_edef.Fields[i].Description.Text == field.Description.Text


async def test_xml_custom_uint32(opc, tmpdir):
    # t = opc.opc.nodes. create_custom_data_type(2, 'MyCustomUint32', ua.NodeIds.UInt32)
    t = await opc.opc.get_node(ua.NodeIds.UInt32).add_data_type(2, "MyCustomUint32")
    o = await opc.opc.nodes.objects.add_variable(
        2, "xmlcustomunit32", 0, varianttype=ua.VariantType.UInt32, datatype=t.nodeid
    )
    await _test_xml_var_type(opc, tmpdir, o, "cuint32")
    await opc.opc.delete_nodes([o, t])


async def test_xml_var_nillable(opc):
    xml = """
    <UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd" xmlns:uax="http://opcfoundation.org/UA/2008/02/Types.xsd" xmlns:xsd="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
      <NamespaceUris>
      </NamespaceUris>
      <Aliases>
        <Alias Alias="Boolean">i=1</Alias>
        <Alias Alias="String">i=12</Alias>
        <Alias Alias="HasTypeDefinition">i=40</Alias>
        <Alias Alias="HasComponent">i=47</Alias>
      </Aliases>
      <UAVariable BrowseName="1:xmlstring" DataType="String" NodeId="ns=1;s=test_xml.string.nillable" ParentNodeId="i=85">
        <DisplayName>xmlstring</DisplayName>
        <Description>xmlstring</Description>
        <References>
          <Reference IsForward="false" ReferenceType="HasComponent">i=85</Reference>
          <Reference ReferenceType="HasTypeDefinition">i=63</Reference>
        </References>
        <Value>
            <uax:String></uax:String>
        </Value>
      </UAVariable>

     <UAVariable BrowseName="1:xmlbool" DataType="Boolean" NodeId="ns=1;s=test_xml.bool.nillable" ParentNodeId="i=85">
        <DisplayName>xmlbool</DisplayName>
        <Description>xmlbool</Description>
        <References>
          <Reference IsForward="false" ReferenceType="HasComponent">i=85</Reference>
          <Reference ReferenceType="HasTypeDefinition">i=63</Reference>
        </References>
        <Value>
          <uax:Boolean></uax:Boolean>
        </Value>
      </UAVariable>

    </UANodeSet>
    """
    _ = await opc.opc.import_xml_string(xml)
    var_string = opc.opc.get_node(ua.NodeId("test_xml.string.nillable", 1))
    var_bool = opc.opc.get_node(ua.NodeId("test_xml.bool.nillable", 1))
    assert await var_string.read_value() is None
    assert await var_bool.read_value() is None
    await opc.opc.delete_nodes([var_string, var_bool])


async def _test_xml_var_type(opc, tmpdir, node: Node, typename: str, test_equality: bool = True):
    dtype = await node.read_data_type()
    dv = await node.read_data_value()
    rank = await node.read_value_rank()
    dim = await node.read_array_dimensions()
    nclass = await node.read_node_class()
    tmp_path = tmpdir.join(f"tmp_test_export-{typename}.xml").strpath
    await opc.opc.export_xml([node], tmp_path, export_values=True)
    await opc.opc.delete_nodes([node])
    new_nodes = await opc.opc.import_xml(tmp_path)
    node2 = opc.opc.get_node(new_nodes[0])
    assert node == node
    assert dtype == await node2.read_data_type()
    if test_equality:
        _logger.debug(node, dv, node2, await node2.read_value())
        _ = await node2.read_value()
        assert dv.Value == (await node2.read_data_value()).Value
    assert rank == await node2.read_value_rank()
    assert dim == await node2.read_array_dimensions()
    assert nclass == await node2.read_node_class()
    return node2


@pytest.mark.parametrize(
    "datatype, value",
    [
        (ua.ObjectIds.BaseDataType, ua.Variant(5, ua.VariantType.Int32)),
        (ua.ObjectIds.BaseDataType, ua.Variant.from_python("text")),
        (ua.ObjectIds.BaseDataType, ua.Variant.from_python(ua.LocalizedText("text", "en"))),
        (ua.ObjectIds.BaseDataType, ua.Variant([1, 2, 3], ua.VariantType.UInt16)),
        (ua.ObjectIds.BaseDataType, ua.Variant.from_python(ua.Range(1.0, 2.0))),
        (ua.ObjectIds.Number, ua.Variant.from_python(1.5)),
        (ua.ObjectIds.Integer, ua.Variant(-7, ua.VariantType.Int64)),
        (ua.ObjectIds.UInteger, ua.Variant(7, ua.VariantType.UInt32)),
        (ua.ObjectIds.Structure, ua.Variant.from_python([ua.Range(1.0, 2.0), ua.Range(3.0, 4.0)])),
        (ua.ObjectIds.Structure, ua.Variant.from_python([ua.Argument(Name="arg"), ua.EUInformation(UnitId=3)])),
    ],
)
async def test_xml_var_with_abstract_datatype(opc, tmpdir, datatype, value):
    idx = await opc.opc.register_namespace("http://examples.freeopcua.github.io/abstract_datatype")
    o = await opc.opc.nodes.objects.add_variable_with_id(
        ua.NodeId(NamespaceIndex=idx), ua.QualifiedName("abstract_datatype", idx), value, datatype=ua.NodeId(datatype)
    )
    await _test_xml_var_type(opc, tmpdir, o, "abstract_datatype")
    await opc.opc.delete_nodes([o])


@pytest.mark.parametrize(
    "datatype, value",
    [
        (ua.ObjectIds.Duration, ua.Variant([1.5, 2.5], ua.VariantType.Double)),
        (ua.ObjectIds.LocaleId, ua.Variant(["en", "fr"], ua.VariantType.String)),
        (ua.ObjectIds.ApplicationType, ua.Variant([0, 1], ua.VariantType.Int32)),
        (ua.ObjectIds.AttributeWriteMask, ua.Variant([1, 2], ua.VariantType.UInt32)),
    ],
)
async def test_xml_array_with_derived_datatype(opc: Any, tmpdir: Any, datatype: int, value: ua.Variant) -> None:
    idx = await opc.opc.register_namespace("http://examples.freeopcua.github.io/derived_array")
    o = await opc.opc.nodes.objects.add_variable_with_id(
        ua.NodeId(NamespaceIndex=idx), ua.QualifiedName("derived_array", idx), value, datatype=ua.NodeId(datatype)
    )
    await _test_xml_var_type(opc, tmpdir, o, "derived_array")
    await opc.opc.delete_nodes([o])


async def test_xml_array_with_string_datatype_nodeid(opc: Any, tmpdir: Any) -> None:
    idx = await opc.opc.register_namespace("http://examples.freeopcua.github.io/string_id_array")
    dtype = await opc.opc.get_node(ua.NodeIds.Double).add_data_type_with_id(
        ua.NodeId("|type|MyDouble", idx), ua.QualifiedName("MyDouble", idx)
    )
    o = await opc.opc.nodes.objects.add_variable_with_id(
        ua.NodeId(NamespaceIndex=idx),
        ua.QualifiedName("string_id_array", idx),
        ua.Variant([1.5, 2.5], ua.VariantType.Double),
        datatype=dtype.nodeid,
    )
    await _test_xml_var_type(opc, tmpdir, o, "string_id_array")
    await opc.opc.delete_nodes([o, dtype])


async def test_xml_struct_array_with_string_datatype_nodeid(opc: Any, tmpdir: Any, restore_ua_registry: Any) -> None:
    idx = await opc.opc.register_namespace("http://examples.freeopcua.github.io/string_id_struct_array")
    dtype, encodings = await new_struct_with_id(
        opc.opc,
        ua.NodeId("|type|MyStringIdStruct", idx),
        ua.QualifiedName("MyStringIdStruct", idx),
        [new_struct_field("MyInt", ua.NodeIds.Int32)],
    )
    await opc.opc.load_data_type_definitions()
    o = await opc.opc.nodes.objects.add_variable_with_id(
        ua.NodeId(NamespaceIndex=idx),
        ua.QualifiedName("string_id_struct_array", idx),
        ua.Variant.from_python([ua.MyStringIdStruct(MyInt=1), ua.MyStringIdStruct(MyInt=2)]),
        datatype=dtype.nodeid,
    )
    await _test_xml_var_type(opc, tmpdir, o, "string_id_struct_array")
    await opc.opc.delete_nodes([o, dtype, *encodings])


async def test_xml_var_with_abstract_datatype_custom_struct(opc, tmpdir):
    idx = await opc.opc.register_namespace("http://examples.freeopcua.github.io/abstract_datatype")
    name = f"MyAbstractDatatypeStruct{type(opc.opc).__name__}"
    struct, _ = await new_struct(opc.opc, idx, name, [new_struct_field("MyInt32", ua.NodeIds.Int32)])
    await opc.opc.load_data_type_definitions()
    o = await opc.opc.nodes.objects.add_variable(
        idx,
        "abstract_datatype_struct",
        ua.get_type(struct.nodeid)(MyInt32=5),
        datatype=ua.NodeIds.BaseDataType,
    )
    await _test_xml_var_type(opc, tmpdir, o, "abstract_datatype_struct")
    await opc.opc.delete_nodes([o])


async def test_xml_byte(opc, tmpdir):
    o = await opc.opc.nodes.objects.add_variable(2, "byte", 255, ua.VariantType.Byte)
    dtype = await o.read_data_type()
    dv = await o.read_data_value()
    tmp_path = tmpdir.join("export-byte.xml").strpath
    await opc.opc.export_xml([o], tmp_path, export_values=True)
    await opc.opc.delete_nodes([o])
    new_nodes = await opc.opc.import_xml(tmp_path)
    o2 = opc.opc.get_node(new_nodes[0])
    assert o == o2
    assert dtype == await o2.read_data_type()
    assert dv.Value == (await o2.read_data_value()).Value
    await opc.opc.delete_nodes([o2])


async def test_xml_union(opc, tmpdir):
    idx = 1
    o, _ = await new_struct(
        opc.opc,
        idx,
        "MyUnionStruct2",
        [
            new_struct_field("MyString", ua.NodeIds.String),
            new_struct_field("MyInt64", ua.NodeIds.Int64),
        ],
        is_union=True,
    )
    tmp_path = tmpdir.join("export-union.xml").strpath
    await opc.opc.export_xml([o], tmp_path, export_values=True)
    await opc.opc.delete_nodes([o])
    new_nodes = await opc.opc.import_xml(tmp_path)
    o2 = opc.opc.get_node(new_nodes[0])
    assert o == o2
    await opc.opc.load_data_type_definitions()
    t = ua.MyUnionStruct2()
    t.MyString = "abc"
    assert t.MyString == "abc"
    assert t.MyInt64 is None


async def test_xml_struct_fields(opc, tmpdir):
    idx = 1
    field = new_struct_field("int_value", ua.NodeIds.Int64, description="My nice description.")
    my_struct, _ = await new_struct(
        opc.opc,
        idx,
        "MyStruct",
        [
            field,
        ],
    )
    tmp_path = tmpdir.join("export-struct-fields.xml").strpath
    await opc.opc.export_xml([my_struct], tmp_path, export_values=True)
    await opc.opc.delete_nodes([my_struct])
    new_nodes = await opc.opc.import_xml(tmp_path)
    imported_my_struct = opc.opc.get_node(new_nodes[0])
    assert my_struct == imported_my_struct
    imported_sdef = await imported_my_struct.read_data_type_definition()
    assert imported_sdef.Fields[0].Name == field.Name
    assert imported_sdef.Fields[0].DataType == field.DataType
    assert imported_sdef.Fields[0].Description.Text == field.Description.Text


async def test_xml_struct_optional(opc, tmpdir):
    idx = 1
    o, _ = await new_struct(
        opc.opc,
        idx,
        "MyOptionalStruct2",
        [
            new_struct_field("MyString", ua.NodeIds.String, optional=True),
            new_struct_field("MyInt64", ua.NodeIds.Int64, optional=True),
        ],
    )
    tmp_path = tmpdir.join("export-optional.xml").strpath
    await opc.opc.export_xml([o], tmp_path, export_values=True)
    await opc.opc.delete_nodes([o])
    new_nodes = await opc.opc.import_xml(tmp_path)
    o2 = opc.opc.get_node(new_nodes[0])
    assert o == o2
    await opc.opc.load_data_type_definitions()
    t = ua.MyOptionalStruct2()
    t.MyInt64 = 5
    assert t.MyString is None
    assert t.MyInt64 == 5


async def test_xml_struct_optional_fields_unset_with_value(opc, tmpdir):
    idx = 1
    kinds = ("NodeId", "ExpandedNodeId", "QualifiedName", "StatusCode", "XmlElement", "Guid", "Boolean")
    await new_struct(
        opc.opc,
        idx,
        "MyOptionalUnsetStruct",
        [new_struct_field("MyInt32", ua.NodeIds.Int32)]
        + [new_struct_field(f"My{kind}", getattr(ua.NodeIds, kind), optional=True) for kind in kinds],
    )
    await opc.opc.load_data_type_definitions()
    valnode = await opc.opc.nodes.objects.add_variable(
        idx, "my_optional_unset", ua.MyOptionalUnsetStruct(MyInt32=1), ua.VariantType.ExtensionObject
    )
    node2 = await _test_xml_var_type(opc, tmpdir, valnode, "optional_unset")
    await opc.opc.delete_nodes([node2])


async def test_xml_struct_with_value(opc, tmpdir):
    idx = 1
    my_struct, _ = await new_struct(
        opc.opc,
        idx,
        "MyStructWithValue",
        [
            new_struct_field("int_value", ua.NodeIds.Int64, optional=False),
        ],
    )
    await opc.opc.load_data_type_definitions()
    valnode = await opc.opc.nodes.objects.add_variable(
        idx, "my_struct", ua.MyStructWithValue(), ua.VariantType.ExtensionObject
    )

    new_value = ua.MyStructWithValue()
    new_value.int_value = 14
    await valnode.write_value(new_value, ua.VariantType.ExtensionObject)

    tmp_path = tmpdir.join("export-struct-with-value.xml").strpath
    await opc.opc.export_xml([my_struct, valnode], tmp_path, export_values=True)
    await opc.opc.delete_nodes([my_struct, valnode])
    new_nodes = await opc.opc.import_xml(tmp_path)
    imported_my_struct = opc.opc.get_node(new_nodes[0])
    imported_valnode = opc.opc.get_node(new_nodes[1])
    assert my_struct == imported_my_struct
    assert valnode == imported_valnode
    await opc.opc.load_data_type_definitions()

    value = await valnode.read_value()
    imported_value = await imported_valnode.read_value()
    assert value == imported_value


async def test_xml_struct_bytestring_fields(opc, tmpdir):
    idx = 1
    await new_struct(
        opc.opc,
        idx,
        "MyBytesStruct",
        [
            new_struct_field("MyBytes", ua.NodeIds.ByteString),
            new_struct_field("MyBytesList", ua.NodeIds.ByteString, array=True),
        ],
    )
    await opc.opc.load_data_type_definitions()
    value = ua.MyBytesStruct(MyBytes=b"\x00\xffab", MyBytesList=[b"cd", b"\x01\x02"])
    valnode = await opc.opc.nodes.objects.add_variable(idx, "my_bytes_struct", value, ua.VariantType.ExtensionObject)
    node2 = await _test_xml_var_type(opc, tmpdir, valnode, "struct_bytestring")
    assert (await node2.read_value()) == value
    await opc.opc.delete_nodes([node2])


async def test_xml_struct_with_struct_array_field(opc, tmpdir):
    idx = 1
    item, _ = await new_struct(
        opc.opc,
        idx,
        "MyArrayItem",
        [
            new_struct_field("A", ua.NodeIds.Int32),
            new_struct_field("Names", ua.NodeIds.String, array=True),
        ],
    )
    await new_struct(
        opc.opc,
        idx,
        "MyArrayHolder",
        [
            new_struct_field("Items", item.nodeid, array=True),
            new_struct_field("Single", item.nodeid),
        ],
    )
    await opc.opc.load_data_type_definitions()
    value = ua.MyArrayHolder(
        Items=[ua.MyArrayItem(A=1, Names=["x", "y"]), ua.MyArrayItem(A=2, Names=["z"])],
        Single=ua.MyArrayItem(A=3, Names=["w"]),
    )
    valnode = await opc.opc.nodes.objects.add_variable(idx, "my_array_holder", value, ua.VariantType.ExtensionObject)
    node2 = await _test_xml_var_type(opc, tmpdir, valnode, "struct_with_struct_array")
    assert (await node2.read_value()) == value
    await opc.opc.delete_nodes([node2])


async def test_xml_struct_guid_fields(opc, tmpdir):
    idx = 1
    await new_struct(
        opc.opc,
        idx,
        "MyGuidStruct",
        [
            new_struct_field("MyGuid", ua.NodeIds.Guid),
            new_struct_field("MyOptGuid", ua.NodeIds.Guid, optional=True),
        ],
    )
    await opc.opc.load_data_type_definitions()
    value = ua.MyGuidStruct(
        MyGuid=uuid.UUID("72962b91-fa75-4ae6-8d28-b404dc7daf63"),
        MyOptGuid=uuid.UUID("00000000-0000-0000-0000-000000000007"),
    )
    valnode = await opc.opc.nodes.objects.add_variable(idx, "my_guid_struct", value, ua.VariantType.ExtensionObject)
    node2 = await _test_xml_var_type(opc, tmpdir, valnode, "struct_guid")
    assert (await node2.read_value()) == value
    await opc.opc.delete_nodes([node2])


async def test_xml_struct_guid_field_needs_a_string_element():
    from asyncua.common.xmlimporter import XmlImporter

    importer = XmlImporter.__new__(XmlImporter)
    with pytest.raises(ValueError):
        importer._set_attr(ua.Guid, {}, "MyGuid", [("Other", "72962b91-fa75-4ae6-8d28-b404dc7daf63")])


async def test_xml_struct_statuscode_fields(opc, tmpdir):
    idx = 1
    await new_struct(
        opc.opc,
        idx,
        "MyStatusCodeStruct",
        [
            new_struct_field("MyStatus", ua.NodeIds.StatusCode),
            new_struct_field("MyGoodStatus", ua.NodeIds.StatusCode),
            new_struct_field("MyOptStatus", ua.NodeIds.StatusCode, optional=True),
        ],
    )
    await opc.opc.load_data_type_definitions()
    value = ua.MyStatusCodeStruct(
        MyStatus=ua.StatusCode(ua.StatusCodes.BadInternalError),
        MyGoodStatus=ua.StatusCode(ua.StatusCodes.Good),
        MyOptStatus=ua.StatusCode(ua.StatusCodes.UncertainInitialValue),
    )
    valnode = await opc.opc.nodes.objects.add_variable(
        idx, "my_statuscode_struct", value, ua.VariantType.ExtensionObject
    )
    node2 = await _test_xml_var_type(opc, tmpdir, valnode, "struct_statuscode")
    assert (await node2.read_value()) == value
    await opc.opc.delete_nodes([node2])


async def test_xml_struct_custom_enum_fields(opc: Any, tmpdir: Any, restore_ua_registry: Any) -> None:
    idx1 = await opc.opc.register_namespace("http://examples.freeopcua.github.io/custom_enum_a")
    idx2 = await opc.opc.register_namespace("http://examples.freeopcua.github.io/custom_enum_b")
    suffix = type(opc.opc).__name__
    enum_name = f"SharedModeEnum{suffix}"
    opt_set_name = f"MyOptionSetFlags{suffix}"
    struct_name = f"MyCustomEnumStruct{suffix}"
    first_enum = await new_enum(opc.opc, idx1, enum_name, ["Zero", "One"])
    second_enum = await new_enum_with_id(
        opc.opc,
        ua.NodeId(enum_name, idx2),
        ua.QualifiedName(enum_name, idx2),
        ["Alpha", "Beta", "Gamma"],
    )
    opt_set = await new_enum_with_id(
        opc.opc,
        ua.NodeId(opt_set_name, idx2),
        ua.QualifiedName(opt_set_name, idx2),
        ["FlagA", "FlagB", "FlagC"],
        option_set=True,
    )
    my_struct, encodings = await new_struct(
        opc.opc,
        idx2,
        struct_name,
        [
            new_struct_field("MyEnum", second_enum.nodeid),
            new_struct_field("MyOptEnum", second_enum.nodeid, optional=True),
            new_struct_field("MyUnsetOptEnum", second_enum.nodeid, optional=True),
            new_struct_field("MyEnumList", second_enum.nodeid, array=True),
            new_struct_field("MyFlags", opt_set.nodeid),
            new_struct_field("MyFlagsList", opt_set.nodeid, array=True),
            new_struct_field("AfterEnum", ua.NodeIds.Int32),
        ],
    )
    created_nodes: list[Node] = [first_enum, second_enum, opt_set, my_struct, *encodings]
    try:
        await opc.opc.load_data_type_definitions()
        enum_cls = ua.enums_by_datatype[second_enum.nodeid]
        opt_set_cls = ua.enums_by_datatype[opt_set.nodeid]
        struct_cls = ua.extension_objects_by_datatype[my_struct.nodeid]
        value = struct_cls(
            MyEnum=enum_cls.Gamma,
            MyOptEnum=enum_cls.Beta,
            MyUnsetOptEnum=None,
            MyEnumList=[enum_cls.Alpha, enum_cls.Gamma],
            MyFlags=opt_set_cls.FlagA | opt_set_cls.FlagC,
            MyFlagsList=[opt_set_cls.FlagB, opt_set_cls.FlagA | opt_set_cls.FlagC],
            AfterEnum=42,
        )
        valnode = await opc.opc.nodes.objects.add_variable(
            idx2, f"my_custom_enum_struct_{suffix}", value, ua.VariantType.ExtensionObject
        )
        created_nodes.append(valnode)
        node2 = await _test_xml_var_type(opc, tmpdir, valnode, "struct_custom_enum")
        created_nodes.append(node2)
        imported = await node2.read_value()
        assert imported == value
        assert isinstance(imported.MyEnum, enum_cls)
        assert isinstance(imported.MyOptEnum, enum_cls)
        assert imported.MyUnsetOptEnum is None
        assert [type(item) for item in imported.MyEnumList] == [enum_cls, enum_cls]
        assert isinstance(imported.MyFlags, opt_set_cls)
        assert [type(item) for item in imported.MyFlagsList] == [opt_set_cls, opt_set_cls]
    finally:
        await opc.opc.delete_nodes(created_nodes, recursive=True)


async def test_xml_struct_statuscode_field_needs_a_code_element():
    from asyncua.common.xmlimporter import XmlImporter

    importer = XmlImporter.__new__(XmlImporter)
    with pytest.raises(ValueError):
        importer._set_attr(ua.StatusCode, {}, "MyStatus", [("Other", "2147614720")])


async def test_xml_struct_custom_enum_field_accepts_bare_names():
    from enum import IntEnum, IntFlag

    from asyncua.common.xmlimporter import XmlImporter

    class HandWrittenEnum(IntEnum):
        Alpha = 0
        Beta = 1
        Gamma = 2

    class HandWrittenFlags(IntFlag):
        FlagA = 1
        FlagC = 4

    importer = XmlImporter.__new__(XmlImporter)
    fargs: dict[str, Any] = {}
    importer._set_attr(HandWrittenEnum, fargs, "MyEnum", "Gamma")
    importer._set_attr(HandWrittenEnum | None, fargs, "MyOptEnum", "Beta")
    importer._set_attr(list[HandWrittenEnum], fargs, "MyEnumList", [("Int32", "Alpha"), ("Int32", "Gamma_2")])
    importer._set_attr(HandWrittenFlags, fargs, "MyFlags", "FlagC")
    assert fargs == {
        "MyEnum": HandWrittenEnum.Gamma,
        "MyOptEnum": HandWrittenEnum.Beta,
        "MyEnumList": [HandWrittenEnum.Alpha, HandWrittenEnum.Gamma],
        "MyFlags": HandWrittenFlags.FlagC,
    }


async def test_xml_struct_in_struct_with_value(opc, tmpdir):
    idx = 1
    inner_struct, _ = await new_struct(
        opc.opc,
        idx,
        "MyInnerStruct",
        [
            new_struct_field("int_value", ua.NodeIds.Int64, optional=False),
        ],
    )
    outer_struct, _ = await new_struct(
        opc.opc,
        idx,
        "MyOuterStruct",
        [
            new_struct_field("inner_struct_value", inner_struct.nodeid, optional=False),
        ],
    )
    await opc.opc.load_data_type_definitions()
    valnode = await opc.opc.nodes.objects.add_variable(
        idx, "my_outer_struct", ua.MyOuterStruct(), ua.VariantType.ExtensionObject
    )

    new_value = ua.MyOuterStruct()
    new_value.inner_struct_value.int_value = 42
    await valnode.write_value(new_value, ua.VariantType.ExtensionObject)

    tmp_path = tmpdir.join("export-struct-in-struct-with-value.xml").strpath
    await opc.opc.export_xml([outer_struct, inner_struct, valnode], tmp_path, export_values=True)
    await opc.opc.delete_nodes([outer_struct, inner_struct, valnode])
    new_nodes = await opc.opc.import_xml(tmp_path)
    imported_outer_struct = opc.opc.get_node(new_nodes[1])
    imported_inner_struct = opc.opc.get_node(new_nodes[0])
    imported_valnode = opc.opc.get_node(new_nodes[2])
    assert outer_struct == imported_outer_struct
    assert inner_struct == imported_inner_struct
    await opc.opc.load_data_type_definitions()

    value = await valnode.read_value()
    imported_value = await imported_valnode.read_value()
    assert value == imported_value


async def test_basetype_alias(opc):
    idx = 1
    # Alias double
    _ = await opc.opc.get_node(ua.NodeId(11)).add_data_type_with_id(
        ua.NodeId(NamespaceIndex=idx), ua.QualifiedName("MyDouble", 4)
    )
    await opc.opc.load_data_type_definitions()
    assert ua.MyDouble(4.0) == ua.Double(4.0)


async def test_xml_required_models_fail(opc):
    with pytest.raises(ValueError):
        await opc.opc.import_xml(CUSTOM_REQ_XML_FAIL_PATH)


def write_xml_requiring(tmpdir: Any, name: str, required_models: str) -> str:
    xml = CUSTOM_REQ_XML_PASS_PATH.read_text(encoding="utf-8")
    assert REQUIRED_UA_MODEL in xml
    path = tmpdir.join(f"{name}.xml")
    path.write_text(xml.replace(REQUIRED_UA_MODEL, required_models).replace("testenum104", name), encoding="utf-8")
    return str(path)


async def test_xml_same_required_model_twice(opc: Any, tmpdir: Any) -> None:
    await opc.opc.import_xml(write_xml_requiring(tmpdir, "testtwice", REQUIRED_UA_MODEL * 2))


async def test_xml_required_model_with_uri_only(opc: Any, tmpdir: Any) -> None:
    present = '<RequiredModel ModelUri="http://opcfoundation.org/UA/"/>'
    await opc.opc.import_xml(write_xml_requiring(tmpdir, "testurionly", present))


async def test_xml_missing_required_model_with_uri_only(opc: Any, tmpdir: Any) -> None:
    missing = '<RequiredModel ModelUri="http://example.org/missing/"/>'
    with pytest.raises(ValueError, match="required XML-Models"):
        await opc.opc.import_xml(write_xml_requiring(tmpdir, "testmissing", missing))


async def test_xml_required_models_pass(opc):
    await opc.opc.import_xml(CUSTOM_REQ_XML_PASS_PATH)
    # check if missing namespace infos are added
    urn = "http://yourorganisation.org/testenum104/"
    idx = await opc.opc.register_namespace(urn)
    o = await opc.opc.nodes.namespaces.get_child(ua.RelativePath.from_browse_names([ua.QualifiedName(urn, idx)]))
    assert await (await o.get_child_from_string("0:NamespaceUri")).read_value() == urn
    assert await (await o.get_child_from_string("0:NamespaceVersion")).read_value() == "1.0.0"
    dt = await (await o.get_child_from_string("0:NamespacePublicationDate")).read_value()
    assert dt.year == 2020
    assert dt.month == 8
    assert dt.day == 11


async def test_disable_xml_export_without_value(opc, tmpdir):
    # Test that a value of a node is not exportet when export_values = False
    o = await opc.opc.nodes.objects.add_variable(2, "byte_no_val", 255, ua.VariantType.Byte)
    dtype = await o.read_data_type()
    dv = await o.read_data_value()
    tmp_path = tmpdir.join("export-byte.xml").strpath
    await opc.opc.export_xml([o], tmp_path, export_values=False)
    await opc.opc.delete_nodes([o])
    new_nodes = await opc.opc.import_xml(tmp_path)
    o2 = opc.opc.get_node(new_nodes[0])
    assert o == o2
    assert dtype == await o2.read_data_type()
    v = await o2.read_data_value()
    assert dv.Value != v.Value
    assert v.Value.Value is None
    await opc.opc.delete_nodes([o2])


async def test_xml_namespace_meta_add(opc):
    with pytest.raises(ValueError):
        await opc.opc.get_namespace_index("http://foobar.org/struct_optional/")
    await opc.opc.import_xml(CUSTOM_NS_META_ADD_XML_PATH)
    assert await opc.opc.get_namespace_index("http://foobar.org/struct_optional/") > 0


async def test_xml_exporter_build_etree_chunked(server, client):
    clt = Client(client.server_url.geturl())
    async with clt:
        exporter = XmlExporter(clt)
        nodes = [clt.nodes.objects, clt.nodes.server, clt.nodes.types]

        await exporter.build_etree_chunked(nodes, chunk_size=2)

        browse_names = [el.attrib["BrowseName"] for el in exporter.etree.getroot() if "BrowseName" in el.attrib]
        assert browse_names == ["0:Objects", "0:Server", "0:Types"]


async def test_xml_import_method_ignores_variable_attributes(opc):
    xml = """
    <UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd" xmlns:uax="http://opcfoundation.org/UA/2008/02/Types.xsd">
      <NamespaceUris>
        <Uri>http://examples.freeopcua.github.io/method_with_variable_attributes</Uri>
      </NamespaceUris>
      <UAMethod NodeId="ns=1;i=7001" BrowseName="1:MethodWithSampling" ParentNodeId="i=85"
                MinimumSamplingInterval="100" AccessLevel="3" ArrayDimensions="2">
        <DisplayName>MethodWithSampling</DisplayName>
        <References>
          <Reference ReferenceType="HasComponent" IsForward="false">i=85</Reference>
        </References>
      </UAMethod>
    </UANodeSet>
    """
    nodes = [opc.opc.get_node(nodeid) for nodeid in await opc.opc.import_xml_string(xml)]
    assert await nodes[0].read_node_class() == ua.NodeClass.Method
    await opc.opc.delete_nodes(nodes)


@pytest.mark.parametrize(
    ("attributes", "access_level", "user_access_level"),
    [
        ("", 1, 1),
        ('AccessLevel="3"', 3, 3),
        ('AccessLevel="3" UserAccessLevel="1"', 3, 1),
        ('AccessLevel="3" UserAccessLevel="0"', 3, 0),
        ('AccessLevel="3" UserAccessLevel="3"', 3, 3),
    ],
)
async def test_xml_import_access_levels(opc, attributes: str, access_level: int, user_access_level: int) -> None:
    xml = f"""
    <UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd">
      <NamespaceUris>
        <Uri>http://examples.freeopcua.github.io/access_levels</Uri>
      </NamespaceUris>
      <UAVariable NodeId="ns=1;i=7101" BrowseName="1:Level" ParentNodeId="i=85" DataType="i=11" {attributes}>
        <DisplayName>Level</DisplayName>
        <References>
          <Reference ReferenceType="i=47" IsForward="false">i=85</Reference>
          <Reference ReferenceType="i=40">i=63</Reference>
        </References>
      </UAVariable>
    </UANodeSet>
    """
    nodes = [opc.opc.get_node(nodeid) for nodeid in await opc.opc.import_xml_string(xml)]
    try:
        assert (await nodes[0].read_attribute(ua.AttributeIds.AccessLevel)).to_python() == access_level
        assert (await nodes[0].read_attribute(ua.AttributeIds.UserAccessLevel)).to_python() == user_access_level
    finally:
        await opc.opc.delete_nodes(nodes)


async def test_user_can_write_imported_variable_with_write_access(server, client) -> None:
    xml = """
    <UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd">
      <NamespaceUris>
        <Uri>http://examples.freeopcua.github.io/user_write_access</Uri>
      </NamespaceUris>
      <UAVariable NodeId="ns=1;i=7102" BrowseName="1:Level" ParentNodeId="i=85" DataType="i=11" AccessLevel="3">
        <DisplayName>Level</DisplayName>
        <References>
          <Reference ReferenceType="i=47" IsForward="false">i=85</Reference>
          <Reference ReferenceType="i=40">i=63</Reference>
        </References>
      </UAVariable>
    </UANodeSet>
    """
    nodeids = await server.import_xml_string(xml)
    try:
        node = client.get_node(nodeids[0])
        await node.write_value(2.5, ua.VariantType.Double)
        assert await node.read_value() == 2.5
    finally:
        await server.delete_nodes([server.get_node(nodeid) for nodeid in nodeids])


@pytest.mark.parametrize(("access_level", "user_access_level"), [(1, 1), (3, 3), (3, 1), (3, 0), (1, 0)])
async def test_xml_export_does_not_keep_user_restrictions(
    opc, tmp_path, access_level: int, user_access_level: int
) -> None:
    """UserAccessLevel depends on the user, so a NodeSet only carries the AccessLevel (OPC 10000-6 F.8)."""
    idx = await opc.opc.register_namespace("http://examples.freeopcua.github.io/export_access_levels")
    node = await opc.opc.nodes.objects.add_variable(idx, "access_levels", 1.0)
    levels = {ua.AttributeIds.AccessLevel: access_level, ua.AttributeIds.UserAccessLevel: user_access_level}
    for attribute, level in levels.items():
        await node.write_attribute(attribute, ua.DataValue(ua.Variant(level, ua.VariantType.Byte)))
    path = tmp_path / "access_levels.xml"
    await opc.opc.export_xml([node], str(path))
    await opc.opc.delete_nodes([node])

    nodes = [opc.opc.get_node(nodeid) for nodeid in await opc.opc.import_xml(path)]
    try:
        for attribute in levels:
            assert (await nodes[0].read_attribute(attribute)).to_python() == access_level
    finally:
        await opc.opc.delete_nodes(nodes)


async def test_xml_exporter_build_etree_chunked_on_server(server):
    exporter = XmlExporter(server)
    nodes = [server.nodes.objects, server.nodes.server, server.nodes.types]

    await exporter.build_etree_chunked(nodes, chunk_size=2)

    browse_names = [el.attrib["BrowseName"] for el in exporter.etree.getroot() if "BrowseName" in el.attrib]
    assert browse_names == ["0:Objects", "0:Server", "0:Types"]


async def test_xml_importer_keeps_failed_references_outside_import(opc):
    from asyncua.common.xmlimporter import XmlImporter

    importer = XmlImporter(opc.opc)
    broken_ref = ua.AddReferencesItem(
        SourceNodeId=ua.NodeId(999999, 1),
        ReferenceTypeId=ua.NodeId(ua.ObjectIds.Organizes),
        IsForward=True,
        TargetNodeId=ua.NodeId(999998, 1),
    )
    await importer._add_references([broken_ref])
    assert importer.refs == [broken_ref]


async def test_xml_parser_requires_parsed_xml():
    from asyncua.common.xmlparser import XMLParser

    with pytest.raises(RuntimeError):
        XMLParser().get_node_datas()


async def test_xml_parser_rejects_elements_without_namespace():
    from asyncua.common.xmlparser import XMLParser

    parser = XMLParser()
    parser.parse_string("<UANodeSet><UAObject NodeId='i=1' BrowseName='Foo'/></UANodeSet>")
    with pytest.raises(ValueError):
        parser.get_node_datas()


async def test_xml_parser_reads_field_children_only_as_field_attributes():
    from asyncua.common.xmlparser import XMLParser

    parser = XMLParser()
    parser.parse_string(
        """
        <UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd">
          <UADataType NodeId="ns=1;i=3001" BrowseName="1:MyFieldStruct">
            <DisplayName>MyFieldStruct</DisplayName>
            <Definition Name="1:MyFieldStruct">
              <Field Name="Speed" DataType="i=11">
                <DisplayName>Speed</DisplayName>
                <Description>Speed in m/s</Description>
                <References>
                  <Reference ReferenceType="HasComponent">i=85</Reference>
                </References>
              </Field>
            </Definition>
          </UADataType>
        </UANodeSet>
        """
    )
    field = parser.get_node_datas()[0].definitions[0]
    assert field.displayname == "Speed"
    assert field.desc == "Speed in m/s"


_EMPTY_VALUE_VARIABLE = "<UAVariable NodeId='ns=1;i=1' BrowseName='1:V'><Value>{}</Value></UAVariable>"


@pytest.mark.parametrize(
    "content",
    [
        "<Aliases><Alias Alias='Int32'/></Aliases>",
        "<NamespaceUris><Uri/></NamespaceUris>",
        _EMPTY_VALUE_VARIABLE.format("<uax:StatusCode><uax:Code/></uax:StatusCode>"),
        _EMPTY_VALUE_VARIABLE.format("<uax:ExtensionObject><uax:Body/></uax:ExtensionObject>"),
    ],
)
async def test_xml_parser_rejects_empty_elements(content):
    from asyncua.common.xmlparser import XMLParser

    parser = XMLParser()
    parser.parse_string(
        '<UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd"'
        f' xmlns:uax="http://opcfoundation.org/UA/2008/02/Types.xsd">{content}</UANodeSet>'
    )
    with pytest.raises(ValueError):
        parser.get_used_namespaces()
        parser.get_aliases()
        parser.get_node_datas()


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2024-05-01T10:00:00", datetime.datetime(2024, 5, 1, 10, 0, tzinfo=datetime.UTC)),
        ("2024-05-01T10:00:00Z", datetime.datetime(2024, 5, 1, 10, 0, tzinfo=datetime.UTC)),
        (
            "2024-05-01T10:00:00+02:00",
            datetime.datetime(2024, 5, 1, 10, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=2))),
        ),
    ],
)
async def test_xml_parser_datetime_timezone(text: str, expected: datetime.datetime) -> None:
    from asyncua.common.xmlparser import XMLParser

    parser = XMLParser()
    parser.parse_string(
        '<UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd"'
        ' xmlns:uax="http://opcfoundation.org/UA/2008/02/Types.xsd">'
        + _EMPTY_VALUE_VARIABLE.format(f"<uax:DateTime>{text}</uax:DateTime>")
        + "</UANodeSet>"
    )
    (node_data,) = parser.get_node_datas()
    assert node_data.value == expected
    assert node_data.value.utcoffset() == expected.utcoffset()


async def test_xml_importer_rejects_extension_object_without_body():
    from asyncua.common.xmlimporter import XmlImporter
    from asyncua.common.xmlparser import ExtObj

    importer = XmlImporter.__new__(XmlImporter)
    with pytest.raises(ValueError):
        await importer._make_ext_obj(ExtObj())


async def test_xml_roundtrip_reference_type_attributes(opc, tmpdir):
    tmp_path = tmpdir.join("tmp_test_export-reftype.xml").strpath
    parent = opc.opc.get_node(ua.NodeId(ua.ObjectIds.NonHierarchicalReferences))
    ref = await parent.add_reference_type(await opc.opc.register_namespace("xmlref"), "XmlRoundTripRef", symmetric=True)
    await ref.write_attribute(ua.AttributeIds.IsAbstract, ua.DataValue(ua.Variant(True, ua.VariantType.Boolean)))
    await opc.opc.export_xml([ref], tmp_path)
    await opc.opc.delete_nodes([ref])
    await opc.opc.import_xml(tmp_path)
    assert (await ref.read_attribute(ua.AttributeIds.Symmetric)).Value.Value is True
    assert (await ref.read_attribute(ua.AttributeIds.IsAbstract)).Value.Value is True
    await opc.opc.delete_nodes([ref])


@pytest.mark.parametrize("false", ["false", "0"])
async def test_xml_import_struct_with_false_flags(opc: Any, tmpdir: Any, restore_ua_registry: Any, false: str) -> None:
    path = tmpdir.join("false-flags.xml")
    path.write(f"""<?xml version="1.0" encoding="utf-8"?>
    <UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd">
      <NamespaceUris><Uri>http://examples.freeopcua.github.io/false_flags</Uri></NamespaceUris>
      <UADataType NodeId="ns=1;s=FalseFlagsStruct" BrowseName="1:FalseFlagsStruct">
        <DisplayName>FalseFlagsStruct</DisplayName>
        <References><Reference ReferenceType="HasSubtype" IsForward="false">i=22</Reference></References>
        <Definition Name="1:FalseFlagsStruct" IsUnion="{false}" IsOptional="{false}">
          <Field Name="X" DataType="i=6" IsOptional="{false}" />
          <Field Name="Y" DataType="i=6" IsOptional="{false}" />
        </Definition>
      </UADataType>
    </UANodeSet>""")
    (nodeid,) = await opc.opc.import_xml(path.strpath)
    node = opc.opc.get_node(nodeid)
    sdef = await node.read_data_type_definition()
    await opc.opc.delete_nodes([node])
    assert sdef.StructureType == ua.StructureType.Structure
    assert [field.IsOptional for field in sdef.Fields] == [False, False]
    point = ua.get_type(nodeid)(X=1, Y=2)
    assert ua.ua_binary.struct_to_binary(point) == b"\x01\x00\x00\x00\x02\x00\x00\x00"


@pytest.mark.parametrize(
    ("listed", "imported", "exported"),
    [
        (["Size"], ["ID", "Size"], ["Size"]),
        (["ID", "Size"], ["ID", "Size"], ["Size"]),
        (["ID"], ["ID"], ["ID"]),
    ],
)
async def test_xml_struct_subtype_fields(
    opc: Any, tmpdir: Any, restore_ua_registry: Any, listed: list[str], imported: list[str], exported: list[str]
) -> None:
    fields = {
        "ID": '<Field Name="ID" DataType="i=12" IsOptional="true"/>',
        "Size": '<Field Name="Size" DataType="i=6"/>',
    }
    subtype_fields = "".join(fields[name] for name in listed)
    nodes = [
        opc.opc.get_node(nodeid)
        for nodeid in await opc.opc.import_xml_string(f"""<?xml version="1.0" encoding="utf-8"?>
    <UANodeSet xmlns="http://opcfoundation.org/UA/2011/03/UANodeSet.xsd">
      <NamespaceUris><Uri>http://examples.freeopcua.github.io/subtype_fields</Uri></NamespaceUris>
      <UADataType NodeId="ns=1;s=SubtypeStruct" BrowseName="1:SubtypeStruct">
        <DisplayName>SubtypeStruct</DisplayName>
        <References><Reference ReferenceType="HasSubtype" IsForward="false">ns=1;s=BaseStruct</Reference></References>
        <Definition Name="1:SubtypeStruct">{subtype_fields}</Definition>
      </UADataType>
      <UADataType NodeId="ns=1;s=BaseStruct" BrowseName="1:BaseStruct">
        <DisplayName>BaseStruct</DisplayName>
        <References><Reference ReferenceType="HasSubtype" IsForward="false">i=22</Reference></References>
        <Definition Name="1:BaseStruct">{fields["ID"]}</Definition>
      </UADataType>
    </UANodeSet>""")
    ]
    subtype = next(node for node in nodes if node.nodeid.Identifier == "SubtypeStruct")
    sdef = await subtype.read_data_type_definition()
    path = tmpdir.join("subtype-fields.xml").strpath
    await opc.opc.export_xml(nodes, path)
    await opc.opc.delete_nodes(nodes)
    assert [field.Name for field in sdef.Fields] == imported
    assert sdef.StructureType == ua.StructureType.StructureWithOptionalFields
    values = {"ID": "a", "Size": 2}
    value = ua.get_type(subtype.nodeid)(**{name: values[name] for name in imported})
    encoded = {"ID": b"\x01\x00\x00\x00a", "Size": b"\x02\x00\x00\x00"}
    assert ua.ua_binary.struct_to_binary(value) == b"\x01\x00\x00\x00" + b"".join(encoded[name] for name in imported)
    definitions = {
        element.get("Name"): [field.get("Name") for field in element]
        for element in ET.parse(path).iter("{http://opcfoundation.org/UA/2011/03/UANodeSet.xsd}Definition")
    }
    assert definitions == {"BaseStruct": ["ID"], "SubtypeStruct": exported}
