"""
Tests that will be run twice. Once on server side and once on
client side since we have been carefull to have the exact
same api on server and client side
"""

import asyncio
import contextlib
import math
import tempfile
from base64 import b64encode
from datetime import UTC, datetime, timedelta
from enum import IntFlag
from pathlib import Path
from typing import Any

import pytest

from asyncua import (
    Node,
    instantiate,
    new_enum,
    new_enum_with_id,
    new_struct,
    new_struct_field,
    new_struct_with_id,
    ua,
    uamethod,
)
from asyncua.common import ua_utils
from asyncua.common.copy_node_util import copy_node
from asyncua.common.methods import call_method_full
from asyncua.common.sql_injection import SqlInjectionError, validate_table_name
from asyncua.ua import Int16, NodeId, NodeIdType, String
from asyncua.ua.ua_binary import struct_from_binary, struct_to_binary, to_binary

pytestmark = pytest.mark.asyncio


async def add_server_methods(srv):
    @uamethod
    def func(parent, value):
        return value * 2

    o = srv.nodes.objects
    await o.add_method_with_id(
        ua.NodeId("ServerMethod", 2),
        ua.QualifiedName("ServerMethod", 2),
        func,
        [ua.Argument.scalar(ua.NodeIds.Int64)],
        [ua.Argument.scalar(ua.NodeIds.Int64)],
    )

    @uamethod
    def func_no_arg(parent):
        return 13

    o = srv.nodes.objects
    await o.add_method_with_id(
        ua.NodeId("ServerMethodNoArg", 2),
        ua.QualifiedName("ServerMethodNoArg", 2),
        func_no_arg,
    )

    @uamethod
    def func2(parent, methodname, value):
        if methodname == "panic":
            return ua.StatusCode.BadOutOfMemory
        if methodname != "sin":
            res = ua.CallMethodResult()
            res.StatusCode = ua.StatusCode.BadInvalidArgument
            res.InputArgumentResults = [
                ua.StatusCode.BadNotSupported,
                ua.StatusCode(),
            ]
            return res
        return math.sin(value)

    o = srv.nodes.objects
    await o.add_method_with_id(
        ua.NodeId("ServerMethodArray", 2),
        ua.QualifiedName("ServerMethodArray", 2),
        func2,
        [ua.Argument.scalar(ua.NodeIds.String), ua.Argument.scalar(ua.NodeIds.Int64)],
        [ua.Argument.scalar(ua.NodeIds.Int64)],
    )

    @uamethod
    def func3(parent, mylist):
        return [i * 2 for i in mylist]

    o = srv.nodes.objects
    await o.add_method_with_id(
        ua.NodeId("ServerMethodArray2", 2),
        ua.QualifiedName("ServerMethodArray2", 2),
        func3,
        [ua.Argument.scalar(ua.NodeIds.Int64)],
        [ua.Argument.scalar(ua.NodeIds.Int64)],
    )

    @uamethod
    def func4(parent):
        return None

    base_otype = srv.get_node(ua.NodeIds.BaseObjectType)
    custom_otype = await base_otype.add_object_type(2, "ObjectWithMethodsType")
    await custom_otype.add_method(2, "ServerMethodDefault", func4)
    await (await custom_otype.add_method(2, "ServerMethodMandatory", func4)).set_modelling_rule(True)
    await (await custom_otype.add_method(2, "ServerMethodOptional", func4)).set_modelling_rule(False)
    await (await custom_otype.add_method(2, "ServerMethodNone", func4)).remove_modelling_rule()
    await o.add_object(2, "ObjectWithMethods", custom_otype.nodeid)

    @uamethod
    def func5(parent):
        return 1, 2, 3

    o = srv.nodes.objects
    await o.add_method_with_id(
        ua.NodeId("ServerMethodTuple", 2),
        ua.QualifiedName("ServerMethodTuple", 2),
        func5,
        [],
        [
            ua.Argument.scalar(ua.NodeIds.Int64),
            ua.Argument.scalar(ua.NodeIds.Int64),
            ua.Argument.scalar(ua.NodeIds.Int64),
        ],
    )

    @uamethod
    async def func6(parent):
        await asyncio.sleep(0)

    o = srv.nodes.objects
    await o.add_method_with_id(
        ua.NodeId("ServerMethodAsync", 2),
        ua.QualifiedName("ServerMethodAsync", 2),
        func6,
        [],
        [],
    )

    @uamethod
    async def func7(parent, val, mybytes):
        return (val, [mybytes[0], mybytes[1]])

    o = srv.nodes.objects
    await o.add_method_with_id(
        ua.NodeId("ServerMethodByteArray", 2),
        ua.QualifiedName("ServerMethodByteArray", 2),
        func7,
        [ua.Argument.scalar(ua.NodeIds.Byte), ua.Argument.array(ua.NodeIds.Byte)],
        [ua.Argument.scalar(ua.NodeIds.Boolean), ua.Argument.array(ua.NodeIds.Byte)],
    )


async def test_find_servers(opc):
    await opc.opc.find_servers()
    # FIXME : finish


async def test_delete_nodes(opc):
    obj = opc.opc.nodes.objects
    fold = await obj.add_folder(2, "FolderToDelete")
    var = await fold.add_variable(2, "VarToDelete", 9.1)
    childs = await fold.get_children()
    assert var in childs
    await opc.opc.delete_nodes([var])
    with pytest.raises(ua.UaStatusCodeError):
        await var.write_value(7.8)
    with pytest.raises(ua.UaStatusCodeError):
        await obj.get_child_from_string("2:FolderToDelete/2:VarToDelete")
    childs = await fold.get_children()
    assert var not in childs
    await opc.opc.delete_nodes([fold])


async def test_node_bytestring(opc):
    obj = opc.opc.nodes.objects
    var = await obj.add_variable_with_id(
        ua.ByteStringNodeId(b"VarByteString", 2),
        ua.QualifiedName("toto", 2),
        ua.Variant.from_python(ua.UInt16(9)),
    )
    node = opc.opc.get_node_from_string("ns=2;b=VarByteString")
    assert node == var
    node = opc.opc.get_node_from_string(f"ns=2;b={b64encode(b'VarByteString').decode()}")
    assert node == var
    node = opc.opc.get_node_from_string(f"ns=2;b=0x{b'VarByteString'.hex()}")
    assert node == var


async def test_add_node_using_builtin(opc):
    obj = opc.opc.nodes.objects
    fold = await obj.add_folder(2, "FolderBuiltin")
    var = await fold.add_variable(2, "VarBuiltin", ua.UInt16(9))
    dv = await var.read_data_value()
    assert dv.Value.VariantType == ua.VariantType.UInt16
    data_type = await var.read_data_type()
    assert data_type.Identifier == ua.VariantType.UInt16.value == ua.ObjectIds.UInt16
    assert data_type.NamespaceIndex == 0
    await var.write_value(ua.UInt16(6))
    dv = await var.read_data_value()
    assert dv.Value.VariantType == ua.VariantType.UInt16
    assert dv.Value.Value == 6
    assert (await var.read_value()) == 6


async def test_delete_nodes_with_inverse_references(opc):
    obj = opc.opc.nodes.objects
    fold = await obj.add_folder(2, "FolderToDelete")
    var = await fold.add_variable(2, "VarToDelete", 9.1)
    var2 = await fold.add_variable(2, "VarWithReference", 9.2)
    childs = await fold.get_children()
    assert var in childs
    assert var2 in childs
    # add two references to var, this includes adding the inverse references to var2
    await var.add_reference(
        var2.nodeid,
        reftype=ua.NodeIds.HasDescription,
        forward=True,
        bidirectional=True,
    )
    await var.add_reference(var2.nodeid, reftype=ua.NodeIds.HasEffect, forward=True, bidirectional=True)
    await opc.opc.delete_nodes([var])
    childs = await fold.get_children()
    assert var not in childs
    has_desc_refs = await var2.get_referenced_nodes(
        refs=ua.NodeIds.HasDescription, direction=ua.BrowseDirection.Inverse
    )
    assert len(has_desc_refs) == 0
    has_effect_refs = await var2.get_referenced_nodes(refs=ua.NodeIds.HasEffect, direction=ua.BrowseDirection.Inverse)
    assert len(has_effect_refs) == 0
    await opc.opc.delete_nodes([fold])


async def test_delete_nodes_recursive(opc):
    obj = opc.opc.nodes.objects
    fold = await obj.add_folder(2, "FolderToDeleteR")
    var = await fold.add_variable(2, "VarToDeleteR", 9.1)
    await opc.opc.delete_nodes([fold, var])
    with pytest.raises(ua.UaStatusCodeError):
        await var.write_value(7.8)
    with pytest.raises(ua.UaStatusCodeError):
        await obj.get_child_from_string("2:FolderToDelete/2:VarToDelete")


async def test_delete_nodes_recursive2(opc):
    obj = opc.opc.nodes.objects
    fold = await obj.add_folder(2, "FolderToDeleteRoot")
    mynodes = []
    for i in range(7):
        nfold = await fold.add_folder(2, f"FolderToDeleteRoot{i}")
        var = await nfold.add_variable(2, "VarToDeleteR", 9.1)
        var = await nfold.add_property(2, "ProToDeleteR", 9.1)
        prop = await nfold.add_property(2, "ProToDeleteR2", 9.1)
        o = await nfold.add_object(3, "ObjToDeleteR")
        mynodes.append(nfold)
        mynodes.append(var)
        mynodes.append(prop)
        mynodes.append(o)
    await opc.opc.delete_nodes([fold], recursive=True)
    for node in mynodes:
        with pytest.raises(ua.UaStatusCodeError):
            await node.read_browse_name()
    await opc.opc.delete_nodes([fold])


async def test_get_node_from_string(opc):
    assert opc.opc.get_node_from_string("i=85") == opc.opc.nodes.objects
    assert opc.opc.get_node_from_string("ns=2;s=Name").nodeid == ua.NodeId.string("Name", 2)


async def test_delete_references(opc):
    newtype = await opc.opc.get_node(ua.NodeIds.HierarchicalReferences).add_reference_type(0, "HasSuperSecretVariable")

    obj = opc.opc.nodes.objects
    fold = await obj.add_folder(2, "FolderToRef")
    var = await fold.add_variable(2, "VarToRef", 42)

    await fold.add_reference(var.nodeid, newtype.nodeid)

    assert [fold] == await var.get_referenced_nodes(newtype.nodeid)
    assert [var] == await fold.get_referenced_nodes(newtype.nodeid)

    await fold.delete_reference(var.nodeid, newtype.nodeid)

    assert [] == await var.get_referenced_nodes(newtype.nodeid)
    assert [] == await fold.get_referenced_nodes(newtype.nodeid)

    await fold.add_reference(var.nodeid, newtype.nodeid, bidirectional=False)

    assert [] == await var.get_referenced_nodes(newtype.nodeid)
    assert [var] == await fold.get_referenced_nodes(newtype.nodeid)

    await fold.delete_reference(var.nodeid, newtype.nodeid)

    assert [] == await var.get_referenced_nodes(newtype.nodeid)
    assert [] == await fold.get_referenced_nodes(newtype.nodeid)

    await var.add_reference(fold.nodeid, newtype.nodeid, forward=False, bidirectional=False)

    assert [fold] == await var.get_referenced_nodes(newtype.nodeid)
    assert [] == await fold.get_referenced_nodes(newtype.nodeid)

    with pytest.raises(ua.UaStatusCodeError):
        await fold.delete_reference(var.nodeid, newtype.nodeid)

    assert [fold] == await var.get_referenced_nodes(newtype.nodeid)
    assert [] == await fold.get_referenced_nodes(newtype.nodeid)

    with pytest.raises(ua.UaStatusCodeError):
        await var.delete_reference(fold.nodeid, newtype.nodeid)

    assert [fold] == await var.get_referenced_nodes(newtype.nodeid)
    assert [] == await fold.get_referenced_nodes(newtype.nodeid)

    await var.delete_reference(fold.nodeid, newtype.nodeid, forward=False)

    assert [] == await var.get_referenced_nodes(newtype.nodeid)
    assert [] == await fold.get_referenced_nodes(newtype.nodeid)

    # clean-up
    await opc.opc.delete_nodes([fold, newtype], recursive=True)


async def test_readded_reference_preserves_target_type_definition(opc):
    parent = await opc.opc.nodes.objects.add_folder(2, "TypeDefinitionParent")
    obj_type = await opc.opc.nodes.base_object_type.add_object_type(2, "ReferenceTargetType")
    obj = await parent.add_object(2, "ReferenceTarget", obj_type.nodeid)
    var = await parent.add_variable(2, "ReferenceVariable", 42)

    for target, reference_type, expected_type in (
        (obj, ua.NodeIds.Organizes, obj_type.nodeid),
        (var, ua.NodeIds.HasComponent, ua.NodeIds.BaseDataVariableType),
    ):
        await parent.delete_reference(target.nodeid, reference_type)
        await parent.add_reference(target.nodeid, reference_type)
        refs = await parent.get_references(
            refs=reference_type,
            direction=ua.BrowseDirection.Forward,
        )
        ref = next(ref for ref in refs if ref.NodeId == target.nodeid)
        assert ref.TypeDefinition == expected_type
        inverse_refs = await target.get_references(
            refs=reference_type,
            direction=ua.BrowseDirection.Inverse,
        )
        inverse_ref = next(ref for ref in inverse_refs if ref.NodeId == parent.nodeid)
        assert inverse_ref.TypeDefinition == ua.NodeIds.FolderType

    await opc.opc.delete_nodes([parent, obj_type], recursive=True)


async def test_reference_with_nodeid_reftype(opc):
    """Test that add_reference/get_referenced_nodes/delete_reference accept ua.NodeId as reftype.

    Regression test for https://github.com/FreeOpcUa/opcua-asyncio/issues/1896
    where the type annotation enforced int.
    """
    newtype = await opc.opc.get_node(ua.NodeIds.HierarchicalReferences).add_reference_type(0, "HasNodeIdRefType")
    reftype_nodeid = newtype.nodeid  # ua.NodeId, not int

    obj = opc.opc.nodes.objects
    fold = await obj.add_folder(2, "FolderNodeIdRef")
    var = await fold.add_variable(2, "VarNodeIdRef", 42)

    # Use ua.NodeId as reftype (this is what issue #1896 requests)
    await fold.add_reference(var.nodeid, reftype_nodeid)
    assert [var] == await fold.get_referenced_nodes(reftype_nodeid)
    assert [fold] == await var.get_referenced_nodes(reftype_nodeid)

    await fold.delete_reference(var.nodeid, reftype_nodeid)
    assert [] == await fold.get_referenced_nodes(reftype_nodeid)

    # clean-up
    await opc.opc.delete_nodes([fold, newtype], recursive=True)


@pytest.mark.parametrize(
    "nodeid, is_abstract, symmetric",
    [
        (ua.NodeIds.References, True, True),
        (ua.NodeIds.HierarchicalReferences, True, False),
        (ua.NodeIds.Organizes, False, False),
        (ua.NodeIds.HasSubtype, False, False),
        (ua.NodeIds.AssociatedWith, False, True),
    ],
)
async def test_standard_reference_type_attributes(
    opc: Any, nodeid: ua.NodeId, is_abstract: bool, symmetric: bool
) -> None:
    node = opc.opc.get_node(nodeid)
    assert is_abstract == (await node.read_attribute(ua.AttributeIds.IsAbstract)).Value.Value
    assert symmetric == (await node.read_attribute(ua.AttributeIds.Symmetric)).Value.Value


@pytest.mark.parametrize(
    "nodeid, is_abstract",
    [
        (ua.NodeIds.BaseVariableType, True),
        (ua.NodeIds.BaseDataVariableType, False),
        (ua.NodeIds.PropertyType, False),
    ],
)
async def test_standard_variable_type_is_abstract(opc: Any, nodeid: ua.NodeId, is_abstract: bool) -> None:
    node = opc.opc.get_node(nodeid)
    assert is_abstract == (await node.read_attribute(ua.AttributeIds.IsAbstract)).Value.Value


async def test_server_node(opc):
    node = opc.opc.nodes.server
    assert ua.QualifiedName("Server", 0) == await node.read_browse_name()


async def test_root(opc):
    root = opc.opc.nodes.root
    assert ua.QualifiedName("Root", 0) == await root.read_browse_name()
    assert ua.LocalizedText("Root") == await root.read_display_name()
    nid = ua.NodeId(84, 0)
    assert nid == root.nodeid


async def test_objects(opc):
    objects = opc.opc.nodes.objects
    assert ua.QualifiedName("Objects", 0) == await objects.read_browse_name()
    nid = ua.NodeId(85, 0)
    assert nid == objects.nodeid


async def test_browse(opc):
    objects = opc.opc.nodes.objects
    obj = await objects.add_object(4, "browsetest")
    folder = await obj.add_folder(4, "folder")
    prop = await obj.add_property(4, "property", 1)
    prop2 = await obj.add_property(4, "property2", 2)
    var = await obj.add_variable(4, "variable", 3)
    obj2 = await obj.add_object(4, "obj")
    alle = await obj.get_children()
    assert prop in alle
    assert prop2 in alle
    assert var in alle
    assert folder in alle
    assert obj not in alle
    props = await obj.get_children(refs=ua.NodeIds.HasProperty)
    assert prop in props
    assert prop2 in props
    assert var not in props
    assert folder not in props
    assert obj2 not in props
    all_vars = await obj.get_children(nodeclassmask=ua.NodeClass.Variable)
    assert prop in all_vars
    assert var in all_vars
    assert folder not in props
    assert obj2 not in props
    all_objs = await obj.get_children(nodeclassmask=ua.NodeClass.Object)
    assert folder in all_objs
    assert obj2 in all_objs
    assert var not in all_objs
    await opc.opc.delete_nodes([folder, prop, prop2, var, obj2, obj])
    await opc.opc.delete_nodes(props)
    await opc.opc.delete_nodes(all_vars)
    await opc.opc.delete_nodes(all_objs)


async def test_browse_references(opc):
    objects = opc.opc.nodes.objects
    folder = await objects.add_folder(4, "folder")

    childs = await objects.get_referenced_nodes(
        refs=ua.NodeIds.Organizes,
        direction=ua.BrowseDirection.Forward,
        includesubtypes=False,
    )
    assert folder in childs

    childs = await objects.get_referenced_nodes(
        refs=ua.NodeIds.Organizes,
        direction=ua.BrowseDirection.Both,
        includesubtypes=False,
    )
    assert folder in childs

    childs = await objects.get_referenced_nodes(
        refs=ua.NodeIds.Organizes,
        direction=ua.BrowseDirection.Inverse,
        includesubtypes=False,
    )
    assert folder not in childs

    parents = await folder.get_referenced_nodes(
        refs=ua.NodeIds.Organizes,
        direction=ua.BrowseDirection.Inverse,
        includesubtypes=False,
    )
    assert objects in parents

    parents = await folder.get_referenced_nodes(
        refs=ua.NodeIds.HierarchicalReferences,
        direction=ua.BrowseDirection.Inverse,
        includesubtypes=True,
    )
    assert objects in parents

    parents = await folder.get_referenced_nodes(
        refs=ua.NodeIds.HierarchicalReferences,
        direction=ua.BrowseDirection.Inverse,
        includesubtypes=False,
    )
    assert objects not in parents

    assert await folder.get_parent() == objects


async def test_browsename_with_spaces(opc):
    o = opc.opc.nodes.objects
    v = await o.add_variable(3, "BNVariable with spaces and %+?", 1.3)
    v2 = await o.get_child_from_string("3:BNVariable with spaces and %+?")
    assert v == v2
    await opc.opc.delete_nodes([v])


async def test_non_existing_path(opc):
    root = opc.opc.nodes.root
    with pytest.raises(ua.UaStatusCodeError):
        await root.get_child_from_string("0:Objects/0:Server/0:nonexistingnode")


async def test_bad_attribute(opc):
    root = opc.opc.nodes.root
    with pytest.raises(ua.UaStatusCodeError):
        await root.write_value(99)


async def test_get_node_by_nodeid(opc):
    root = opc.opc.nodes.root
    server_time_node = await root.get_child_from_string("/Objects/Server/ServerStatus.CurrentTime")
    correct = opc.opc.get_node(ua.NodeIds.Server_ServerStatus_CurrentTime)
    assert server_time_node == correct


async def test_datetime_read_value(opc):
    time_node = opc.opc.get_node(ua.NodeIds.Server_ServerStatus_CurrentTime)
    dt = await time_node.read_value()
    utcnow = datetime.now(UTC)
    delta = utcnow - dt
    assert delta < timedelta(seconds=2)


async def test_datetime_write_value(opc):
    now = datetime.now(UTC)
    objects = opc.opc.nodes.objects
    v1 = await objects.add_variable(4, "test_datetime", now)
    tid = await v1.read_value()
    assert now == tid
    await opc.opc.delete_nodes([v1])


async def test_new_variable_keeps_the_dimensions_of_its_value(opc):
    objects = opc.opc.nodes.objects
    matrix = ua.Variant.array(ua.VariantType.Int32, [1, 2, 3, 4, 5, 6], dimensions=[2, 3])
    var = await objects.add_variable_with_id(ua.NodeId(0, 2), ua.QualifiedName("MatrixVariable", 2), matrix)
    stored = (await var.read_data_value()).Value
    assert stored.Dimensions == [2, 3]
    assert stored.is_array
    assert stored.VariantType == ua.VariantType.Int32
    assert stored is not matrix
    await opc.opc.delete_nodes([var])


async def test_read_null_array_dimensions_and_large_value_rank(opc):
    v = await opc.opc.nodes.objects.add_variable(3, "ScalarForDimensions", 1.0)
    assert [] == await v.read_array_dimensions()
    await v.write_value_rank(5)
    rank = await v.read_value_rank()
    assert 5 == rank
    assert type(rank) is int
    await opc.opc.delete_nodes([v])


async def test_variant_array_dim(opc):
    objects = opc.opc.nodes.objects
    arry = [
        [[1.0, 1.0, 1.0, 1.0], [2.0, 2.0, 2.0, 2.0], [3.0, 3.0, 3.0, 3.0]],
        [[5.0, 5.0, 5.0, 5.0], [7.0, 8.0, 9.0, 1.0], [1.0, 1.0, 1.0, 1.0]],
    ]
    v = await objects.add_variable(3, "variableWithDims", arry)

    await v.write_array_dimensions([0, 0, 0])
    dim = await v.read_array_dimensions()
    assert [0, 0, 0] == dim

    await v.write_value_rank(0)
    rank = await v.read_value_rank()
    assert 0 == rank

    v2 = await v.read_value()
    assert arry == v2
    dv = await v.read_data_value()
    assert [2, 3, 4] == dv.Value.Dimensions

    arry = [[[], [], []], [[], [], []]]
    v1 = await objects.add_variable(3, "variableWithDimsEmpty", arry, ua.VariantType.UInt32)
    v2 = await v1.read_value()
    assert arry == v2
    dv = await v1.read_data_value()
    assert [2, 3, 0] == dv.Value.Dimensions
    await opc.opc.delete_nodes([v, v1])


async def test_add_numeric_variable(opc):
    objects = opc.opc.nodes.objects
    v = await objects.add_variable_with_id(
        ua.NodeId.from_string("ns=3;i=888;"), ua.QualifiedName("numericnodefromstring", 3), ua.Variant.from_python(99)
    )
    nid = ua.NodeId(888, 3)
    qn = ua.QualifiedName("numericnodefromstring", 3)
    assert nid == v.nodeid
    assert qn == await v.read_browse_name()
    await opc.opc.delete_nodes([v])


async def test_add_string_variable(opc):
    objects = opc.opc.nodes.objects
    v = await objects.add_variable_with_id(
        ua.NodeId.from_string("ns=3;s=stringid"),
        ua.QualifiedName("stringnodefromstring", 3),
        ua.Variant.from_python([68]),
    )
    nid = ua.NodeId("stringid", 3)
    qn = ua.QualifiedName("stringnodefromstring", 3)
    assert nid == v.nodeid
    assert qn == await v.read_browse_name()
    await opc.opc.delete_nodes([v])


async def test_utf8(opc):
    objects = opc.opc.nodes.objects
    utf_string = "æøå@%&"
    bn = ua.QualifiedName(utf_string, 3)
    nid = ua.NodeId("æølå", 3)
    val = "æøå"
    v = await objects.add_variable_with_id(nid, bn, ua.Variant.from_python(val))
    assert nid == v.nodeid
    val2 = await v.read_value()
    assert val == val2
    bn2 = await v.read_browse_name()
    assert bn == bn2
    await opc.opc.delete_nodes([v])


async def test_null_variable(opc):
    objects = opc.opc.nodes.objects
    var = await objects.add_variable(3, "nullstring", "a string")
    await var.write_value(None, ua.VariantType.String)
    val = await var.read_value()
    assert val is None
    await var.write_value("")
    val = await var.read_value()
    assert val is not None
    assert "" == val
    await opc.opc.delete_nodes([var])


async def test_variable_data_type(opc):
    objects = opc.opc.nodes.objects
    var = await objects.add_variable(3, "stringfordatatype", "a string")
    val = await var.read_data_type_as_variant_type()
    assert ua.VariantType.String == val
    await opc.opc.delete_nodes([var])
    var = await objects.add_variable(3, "stringarrayfordatatype", ["a", "b"])
    val = await var.read_data_type_as_variant_type()
    assert ua.VariantType.String == val
    await opc.opc.delete_nodes([var])


async def test_variant_array_variable_data_type(opc):
    objects = opc.opc.nodes.objects
    empty = await objects.add_variable(3, "emptyvariantarray", [], ua.VariantType.Variant)
    mixed = await objects.add_variable(
        3,
        "mixedvariantarray",
        [ua.Variant.int32(1), ua.Variant.from_python("a")],
        ua.VariantType.Variant,
    )
    assert ua.NodeIds.BaseDataType == await empty.read_data_type()
    assert ua.NodeIds.BaseDataType == await mixed.read_data_type()
    assert [] == await empty.read_value()
    assert [ua.Variant.int32(1), ua.Variant.from_python("a")] == await mixed.read_value()
    await opc.opc.delete_nodes([empty, mixed])


async def test_add_string_array_variable(opc):
    objects = opc.opc.nodes.objects
    v = await objects.add_variable_with_id(
        ua.NodeId.from_string("ns=3;s=stringarrayid"),
        ua.QualifiedName("stringarray", 9),
        ua.Variant.from_python(["l", "b"]),
    )
    nid = ua.NodeId("stringarrayid", 3)
    qn = ua.QualifiedName("stringarray", 9)
    assert nid == v.nodeid
    assert qn == await v.read_browse_name()
    val = await v.read_value()
    assert ["l", "b"] == val
    await opc.opc.delete_nodes([v])


async def test_add_numeric_node(opc):
    objects = opc.opc.nodes.objects
    nid = ua.NodeId(9999, 3)
    qn = ua.QualifiedName("AddNodeVar1", 3)
    v1 = await objects.add_variable_with_id(nid, qn, ua.Variant.from_python(0))
    assert nid == v1.nodeid
    assert qn == await v1.read_browse_name()
    await opc.opc.delete_nodes([v1])


async def test_add_string_node(opc):
    objects = opc.opc.nodes.objects
    qn = ua.QualifiedName("AddNodeVar2", 3)
    nid = ua.NodeId("AddNodeVar2Id", 3)
    v2 = await objects.add_variable_with_id(nid, qn, ua.Variant.from_python(0))
    assert nid == v2.nodeid
    assert qn == await v2.read_browse_name()
    await opc.opc.delete_nodes([v2])


async def test_add_nodes_keep_name_verbatim(opc):
    objects = opc.opc.nodes.objects
    folder = await objects.add_folder(3, "2:NotAPrefix")
    assert ua.QualifiedName("2:NotAPrefix", 3) == await folder.read_browse_name()
    assert folder.nodeid.NamespaceIndex == 3
    await opc.opc.delete_nodes([folder])


async def test_add_nodes_with_id(opc):
    objects = opc.opc.nodes.objects
    folder = await objects.add_folder_with_id(ua.NodeId("WithIdFolder", 3), ua.QualifiedName("WithIdFolder", 4))
    obj = await folder.add_object_with_id(ua.NodeId("WithIdObject", 3), ua.QualifiedName("WithIdObject", 3))
    prop = await obj.add_property_with_id(
        ua.NodeId("WithIdProperty", 3), ua.QualifiedName("WithIdProperty", 3), ua.Variant.uint16(7)
    )
    var = await obj.add_variable_with_id(
        ua.NodeId("WithIdVariable", 3),
        ua.QualifiedName("WithIdVariable", 3),
        ua.Variant.int32(5),
        datatype=ua.NodeIds.Integer,
    )
    assert ua.NodeId("WithIdFolder", 3) == folder.nodeid
    assert ua.QualifiedName("WithIdFolder", 4) == await folder.read_browse_name()
    assert ua.NodeId("WithIdObject", 3) == obj.nodeid
    assert ua.VariantType.UInt16 == (await prop.read_data_value()).Value.VariantType
    assert ua.NodeIds.Integer == await var.read_data_type()
    assert 5 == await var.read_value()
    await opc.opc.delete_nodes([var, prop, obj, folder])


async def test_add_method_declares_arguments(opc):
    def func(parent, value):
        return [value]

    objects = opc.opc.nodes.objects
    inputs = [ua.Argument.scalar(ua.NodeIds.Int64, "value"), ua.Argument.array(ua.NodeIds.String)]
    outputs = [ua.Argument.scalar(ua.NodeIds.Int64)]
    method = await objects.add_method(3, "MethodWithArguments", func, inputs, outputs)
    declared_inputs = await (await method.get_child_from_string("0:InputArguments")).read_value()
    declared_outputs = await (await method.get_child_from_string("0:OutputArguments")).read_value()
    assert [(a.Name, a.DataType, a.ValueRank) for a in inputs] == [
        (a.Name, a.DataType, a.ValueRank) for a in declared_inputs
    ]
    assert [(a.Name, a.DataType, a.ValueRank) for a in outputs] == [
        (a.Name, a.DataType, a.ValueRank) for a in declared_outputs
    ]
    await opc.opc.delete_nodes([method])


@pytest.mark.parametrize("nodeid", ["ns=0;i=85", 85, "node"])
async def test_get_node_rejects_a_2x_nodeid(opc, nodeid):
    if nodeid == "node":
        nodeid = opc.opc.nodes.objects
    with pytest.raises(TypeError, match="from_string"):
        opc.opc.get_node(nodeid)


@pytest.mark.parametrize(
    "call",
    [
        lambda node: node.get_children(refs=ua.ObjectIds.HasComponent),
        lambda node: node.get_references(refs="i=47"),
        lambda node: node.get_referenced_nodes(refs=node),
        lambda node: node.get_children_descriptions(refs=ua.ObjectIds.Organizes),
        lambda node: node.add_reference(ua.NodeIds.Server, ua.ObjectIds.Organizes),
        lambda node: node.add_reference(node, ua.NodeIds.Organizes),
        lambda node: node.delete_reference(node, ua.NodeIds.Organizes),
        lambda node: node.delete_reference(ua.NodeIds.Server, ua.ObjectIds.Organizes),
    ],
)
async def test_reference_methods_reject_a_2x_nodeid(opc, call):
    with pytest.raises(TypeError, match="from_string"):
        await call(opc.opc.nodes.objects)


@pytest.mark.parametrize(
    ("call", "hint"),
    [
        (lambda top: top.nodes.objects.add_object("ns=2;s=Obj2x", "2:Obj2x"), "_with_id"),
        (
            lambda top: top.nodes.objects.add_variable(ua.NodeId("Var2x", 2), ua.QualifiedName("Var2x", 2), 1),
            "_with_id",
        ),
        (lambda top: top.nodes.objects.add_folder(2, ua.QualifiedName("Folder2x", 2)), "_with_id"),
        (lambda top: top.nodes.objects.add_object_with_id("ns=2;s=Obj2x", "2:Obj2x"), "from_string"),
        (
            lambda top: top.nodes.objects.add_variable_with_id(ua.NodeId("V2x", 2), "2:V2x", ua.Variant.int64(1)),
            "from_string",
        ),
        (
            lambda top: top.nodes.objects.add_variable_with_id(ua.NodeId("V2x", 2), ua.QualifiedName("V2x", 2), 1),
            "from_python",
        ),
        (
            lambda top: top.nodes.objects.add_variable(2, "V2x", 1, ua.VariantType.UInt16, ua.ObjectIds.UInt16),
            "from_string",
        ),
        (lambda top: top.nodes.objects.add_property(2, "P2x", 1, ua.VariantType.UInt16, "i=5"), "from_string"),
        (lambda top: top.nodes.objects.add_object(2, "Obj2x", ua.ObjectIds.BaseObjectType), "from_string"),
        (lambda top: top.nodes.objects.add_method(2, "M2x", lambda parent: [], [ua.VariantType.Int64]), "Argument"),
        (lambda top: instantiate(top.nodes.objects, top.nodes.base_object_type, bname="2:Inst2x"), "from_string"),
        (lambda top: new_struct(top, ua.NodeId("S2x", 2), ua.QualifiedName("S2x", 2), []), "_with_id"),
    ],
)
async def test_node_creation_rejects_2x_arguments(opc, call, hint):
    with pytest.raises(TypeError, match=hint):
        await call(opc.opc)


@pytest.mark.parametrize("datatype", [ua.VariantType.Int32, ua.ObjectIds.Int32, "i=6"])
async def test_new_struct_field_rejects_a_2x_datatype(datatype):
    with pytest.raises(TypeError, match="from_string"):
        new_struct_field("Field", datatype)


@pytest.mark.parametrize("path", ["0:Server", ["0:Server"], ua.QualifiedName("Server", 0)])
async def test_get_child_rejects_a_2x_path(opc, path):
    with pytest.raises(TypeError, match="get_child_from_string"):
        await opc.opc.nodes.objects.get_child(path)


async def test_get_child_by_path(opc):
    objects = opc.opc.nodes.objects
    folder = await objects.add_folder(3, "DescendantFolder")
    var = await folder.add_variable(3, "DescendantVariable", 1)
    found = await opc.opc.nodes.root.get_child_from_string("0:Objects/3:DescendantFolder/3:DescendantVariable")
    assert var == found
    assert var == await objects.get_child_from_string("/3:DescendantFolder/3:DescendantVariable")
    assert var == await objects.get_child(
        ua.RelativePath.from_browse_names(
            [ua.QualifiedName("DescendantFolder", 3), ua.QualifiedName("DescendantVariable", 3)]
        )
    )
    with pytest.raises(ua.uaerrors.BadNoMatch):
        await objects.get_child_from_string("3:DescendantFolder/3:Missing")
    await opc.opc.delete_nodes([var, folder])


async def test_get_child_with_reserved_characters(opc):
    objects = opc.opc.nodes.objects
    folder = await objects.add_folder(3, "Reserved/Folder")
    var = await folder.add_variable(3, "Reserved.<Var>:#!&", 1)
    found = await objects.get_child(
        ua.RelativePath.from_browse_names(
            [ua.QualifiedName("Reserved/Folder", 3), ua.QualifiedName("Reserved.<Var>:#!&", 3)]
        )
    )
    assert var == found
    assert var == await objects.get_child_from_string("3:Reserved&/Folder/3:Reserved&.&<Var&>&:&#&!&&")
    await opc.opc.delete_nodes([var, folder])


async def test_get_node_children_returns_new_list(opc):
    folder = await opc.opc.nodes.objects.add_folder(3, "ChildrenListFolder")
    sub = await folder.add_folder(3, "ChildrenListSub")
    var = await sub.add_variable(3, "ChildrenListVar", 1)
    assert [folder, sub, var] == await ua_utils.get_node_children(folder)
    assert [folder, sub, var] == await ua_utils.get_node_children(folder)
    await opc.opc.delete_nodes([var, sub, folder])


async def test_add_find_node_(opc):
    objects = opc.opc.nodes.objects
    o = await objects.add_object_with_id(ua.NodeId.from_string("ns=2;i=101;"), ua.QualifiedName("AddFindObject", 2))
    o2 = await objects.get_child_from_string("2:AddFindObject")
    assert o == o2
    await opc.opc.delete_nodes([o, o2])


async def test_node_path(opc):
    objects = opc.opc.nodes.objects
    o = await objects.add_object_with_id(ua.NodeId.from_string("ns=2;i=105;"), ua.QualifiedName("NodePathObject", 2))
    root = opc.opc.nodes.root
    o2 = await root.get_child_from_string("0:Objects/2:NodePathObject")
    assert o == o2
    await opc.opc.delete_nodes([o, o2])


async def test_add_read_node(opc):
    objects = opc.opc.nodes.objects
    o = await objects.add_object_with_id(ua.NodeId.from_string("ns=2;i=102;"), ua.QualifiedName("AddReadObject", 2))
    nid = ua.NodeId(102, 2)
    assert nid == o.nodeid
    qn = ua.QualifiedName("AddReadObject", 2)
    assert qn == await o.read_browse_name()
    await opc.opc.delete_nodes([o])


async def test_simple_value(opc):
    o = opc.opc.nodes.objects
    v = await o.add_variable(3, "VariableTestValue", 4.32)
    val = await v.read_value()
    assert 4.32 == val
    await opc.opc.delete_nodes([v])


async def test_add_exception(opc):
    objects = opc.opc.nodes.objects
    v = await objects.add_object_with_id(ua.NodeId.from_string("ns=2;i=103;"), ua.QualifiedName("AddReadObject", 2))
    with pytest.raises(ua.UaStatusCodeError):
        await objects.add_object_with_id(ua.NodeId.from_string("ns=2;i=103;"), ua.QualifiedName("AddReadObject", 2))
    await opc.opc.delete_nodes([v])


async def test_negative_value(opc):
    o = opc.opc.nodes.objects
    v = await o.add_variable(3, "VariableNegativeValue", 4.0)
    await v.write_value(-4.54)
    assert -4.54 == await v.read_value()
    await opc.opc.delete_nodes([v])


@pytest.mark.parametrize(
    "vtype, bit",
    [
        (ua.VariantType.SByte, 7),
        (ua.VariantType.Int16, 15),
        (ua.VariantType.Int32, 31),
        (ua.VariantType.Int64, 63),
    ],
)
async def test_attr_bit_signed_integer(opc, vtype, bit):
    o = opc.opc.nodes.objects
    v = await o.add_variable(3, f"VariableSignedBit{vtype.name}", 1, vtype)
    await v.set_attr_bit(ua.AttributeIds.Value, bit)
    assert 1 - (1 << bit) == await v.read_value()
    await v.unset_attr_bit(ua.AttributeIds.Value, bit)
    assert 1 == await v.read_value()
    await opc.opc.delete_nodes([v])


async def test_read_server_state(opc):
    statenode = opc.opc.get_node(ua.NodeIds.Server_ServerStatus_State)
    assert 0 == await statenode.read_value()


async def test_bad_node(opc):
    bad = opc.opc.get_node(ua.NodeId(999, 999))
    with pytest.raises(ua.UaStatusCodeError):
        await bad.read_browse_name()
    with pytest.raises(ua.UaStatusCodeError):
        await bad.write_value(89)
    with pytest.raises(ua.UaStatusCodeError):
        await bad.add_object(0, "myobj")
    with pytest.raises(ua.UaStatusCodeError):
        await bad.get_child_from_string("0:myobj")
    await opc.opc.delete_nodes([bad])


async def test_value(opc):
    o = opc.opc.nodes.objects
    var = ua.Variant.from_python(ua.Double(1.98))
    v = await o.add_variable(3, "VariableValue", 1.98)
    assert 1.98 == await v.read_value()
    dvar = ua.DataValue(var)
    dv = await v.read_data_value()
    assert ua.DataValue is type(dv)
    assert dvar.Value == dv.Value
    assert dvar.Value == var
    await opc.opc.delete_nodes([v])


async def test_write_value(opc):
    o = opc.opc.nodes.objects
    var = ua.Variant.double(1.98)
    dvar = ua.DataValue(var)
    v = await o.add_variable(3, "VariableValue", 1.98)
    await v.write_value(var.Value)
    v1 = await v.read_value()
    assert v1 == var.Value
    await v.write_value(var.Value, var.VariantType)
    v2 = await v.read_value()
    assert v2 == var.Value
    await v.write_data_value(dvar)
    v3 = await v.read_data_value()
    assert v3.Value == dvar.Value
    await opc.opc.delete_nodes([v])


async def test_read_value_as(opc):
    v = await opc.opc.nodes.objects.add_variable(3, "VariableReadAs", 1.5)
    value = await v.read_value_as(float)
    assert value == 1.5
    with pytest.raises(TypeError):
        await v.read_value_as(str)
    await opc.opc.delete_nodes([v])


async def test_write_value_sets_source_timestamp(opc):
    v = await opc.opc.nodes.objects.add_variable(3, "VariableSourceTimestamp", 1.5)
    await v.write_value(2.5)
    assert (await v.read_data_value()).SourceTimestamp is not None
    await opc.opc.delete_nodes([v])


async def test_write_value_statuscode_bad(opc):
    o = opc.opc.nodes.objects
    var = ua.Variant.from_python("Some value that should not be set!")
    dvar = ua.DataValue(None, StatusCode=ua.StatusCode.BadDeviceFailure)
    v = await o.add_variable(3, "VariableValueBad", var.Value)
    await v.write_data_value(dvar)
    with pytest.raises(ua.UaStatusCodeError) as error_read:
        await v.read_data_value()
    assert error_read.type.code == dvar.StatusCode.value
    await opc.opc.delete_nodes([v])


async def test_array_value(opc):
    o = opc.opc.nodes.objects
    v = await o.add_variable(3, "VariableArrayValue", [1, 2, 3])
    assert [1, 2, 3] == await v.read_value()
    await opc.opc.delete_nodes([v])


async def test_bool_variable(opc):
    o = opc.opc.nodes.objects
    v = await o.add_variable(3, "BoolVariable", True)
    dt = await v.read_data_type_as_variant_type()
    assert ua.VariantType.Boolean == dt
    val = await v.read_value()
    assert val is True
    await v.write_value(False)
    val = await v.read_value()
    assert val is False
    await opc.opc.delete_nodes([v])


async def test_array_size_one_value(opc):
    o = opc.opc.nodes.objects
    v = await o.add_variable(3, "VariableArrayValue2", [1, 2, 3])
    await v.write_value([1])
    assert [1] == await v.read_value()
    await opc.opc.delete_nodes([v])


async def test_use_namespace(opc):
    idx = await opc.opc.get_namespace_index("urn:freeopcua:python:server")
    assert 1 == idx
    root = opc.opc.nodes.root
    myvar = await root.add_variable(idx, "var_in_custom_namespace", [5])
    myid = myvar.nodeid
    assert idx == myid.NamespaceIndex
    await opc.opc.delete_nodes([myvar])


@pytest.mark.parametrize("method", ["2:ServerMethod", ua.QualifiedName("ServerMethod", 2), "node"])
async def test_call_method_rejects_a_2x_method(opc, method):
    o = opc.opc.nodes.objects
    if method == "node":
        method = await o.get_child_from_string("2:ServerMethod")
    with pytest.raises(TypeError, match="get_child_from_string"):
        await o.call_method(method, 2.1)


async def test_method(opc):
    o = opc.opc.nodes.objects
    m = await o.get_child_from_string("2:ServerMethod")
    result = await o.call_method(m.nodeid, 2.1)
    assert [4.2] == result
    with pytest.raises(ua.UaStatusCodeError):
        # FIXME: we should raise a more precise exception
        await o.call_method(m.nodeid, 2.1, 89, 9)
    with pytest.raises(ua.UaStatusCodeError):
        await o.call_method(ua.NodeId(999), 2.1)  # non existing method


async def test_method_no_arg(opc):
    o = opc.opc.nodes.objects
    m = await o.get_child_from_string("2:ServerMethodNoArg")
    result = await o.call_method(m.nodeid)
    assert [13] == result
    with pytest.raises(ua.UaStatusCodeError):
        # FIXME: we should raise a more precise exception
        await o.call_method(m.nodeid, 2.1, 89, 9)


async def test_method_array(opc):
    o = opc.opc.nodes.objects
    m = await o.get_child_from_string("2:ServerMethodArray")
    [result] = await o.call_method(m.nodeid, "sin", math.pi)
    assert result < 0.01
    with pytest.raises(ua.UaStatusCodeError) as exc_info:
        await o.call_method(m.nodeid, "cos", math.pi)
    assert ua.StatusCodes.BadInvalidArgument == exc_info.value.code
    with pytest.raises(ua.UaStatusCodeError) as exc_info:
        await o.call_method(m.nodeid, "panic", math.pi)
    assert ua.StatusCodes.BadOutOfMemory == exc_info.value.code


async def test_method_array2(opc):
    o = opc.opc.nodes.objects
    m = await o.get_child_from_string("2:ServerMethodArray2")
    result = await o.call_method(m.nodeid, [1.1, 3.4, 9])
    assert [[2.2, 6.8, 18]] == result
    result = await call_method_full(o, m.nodeid, [1.1, 3.4, 9])
    assert [[2.2, 6.8, 18]] == result.OutputArguments


async def test_method_tuple(opc):
    o = opc.opc.nodes.objects
    m = await o.get_child_from_string("2:ServerMethodTuple")
    result = await o.call_method(m.nodeid)
    assert [1, 2, 3] == result
    result = await call_method_full(o, m.nodeid)
    assert [1, 2, 3] == result.OutputArguments


async def test_method_none(opc):
    # this test calls the function linked to the type's method..
    o = await opc.opc.get_node(ua.NodeIds.BaseObjectType).get_child_from_string("2:ObjectWithMethodsType")
    m = await o.get_child_from_string("2:ServerMethodDefault")
    result = await o.call_method(m.nodeid)
    assert [] == result
    result = await call_method_full(o, m.nodeid)
    assert [] == result.OutputArguments


async def test_method_async(opc):
    o = opc.opc.nodes.objects
    m = await o.get_child_from_string("2:ServerMethodAsync")
    await o.call_method(m.nodeid)
    await call_method_full(o, m.nodeid)


async def test_call_method_full_returns_uncertain_result(opc: Any) -> None:
    def partly_failed(parent: ua.NodeId) -> ua.CallMethodResult:
        return ua.CallMethodResult(
            StatusCode=ua.StatusCode(ua.StatusCodes.Uncertain),
            OutputArguments=[ua.Variant.int64(7), ua.Variant.string("limit reached")],
        )

    method = await opc.server.nodes.objects.add_method(2, "PartlyFailed", partly_failed)
    o = opc.opc.nodes.objects
    result = await call_method_full(o, method.nodeid)
    with pytest.raises(ua.UaStatusCodeError) as exc_info:
        await o.call_method(method.nodeid)
    await opc.opc.delete_nodes([method])
    assert result.StatusCode == ua.StatusCode(ua.StatusCodes.Uncertain)
    assert result.OutputArguments == [7, "limit reached"]
    assert exc_info.value.code == ua.StatusCodes.Uncertain


async def test_call_method_full_raises_bad_status(opc: Any) -> None:
    o = opc.opc.nodes.objects
    m = await o.get_child_from_string("2:ServerMethodArray")
    with pytest.raises(ua.UaStatusCodeError) as exc_info:
        await call_method_full(o, m.nodeid, "panic", math.pi)
    assert exc_info.value.code == ua.StatusCodes.BadOutOfMemory


async def test_method_byte_array(opc):
    o = opc.opc.nodes.objects
    m = await o.get_child_from_string("2:ServerMethodByteArray")
    val, mybytes = await o.call_method(m.nodeid, 1, (2, 3, 4))
    assert val == 1
    assert mybytes == [2, 3]


async def test_method_with_variants(opc):
    o = opc.opc.nodes.objects
    m = await o.get_child_from_string("2:ServerMethodByteArray")
    val, mybytes = await o.call_method_with_variants(
        m.nodeid, [ua.Variant.byte(1), ua.Variant.array(ua.VariantType.Byte, [2, 3, 4])]
    )
    assert (1, ua.VariantType.Int64) == (val.Value, val.VariantType)
    assert ([2, 3], ua.VariantType.Int64) == (mybytes.Value, mybytes.VariantType)


async def test_add_node_ignores_unspecified_attributes(opc: Any) -> None:
    attributes = ua.ObjectAttributes(
        SpecifiedAttributes=ua.NodeAttributesMask.DisplayName,
        DisplayName=ua.LocalizedText("specified"),
        Description=ua.LocalizedText("not specified"),
    )
    item = ua.AddNodesItem(
        ParentNodeId=ua.NodeIds.ObjectsFolder,
        ReferenceTypeId=ua.NodeIds.Organizes,
        BrowseName=ua.QualifiedName("UnspecifiedAttributes", 3),
        NodeClass=ua.NodeClass.Object,
        NodeAttributes=attributes,
        TypeDefinition=ua.NodeIds.BaseObjectType,
    )
    [result] = await opc.opc.nodes.objects.session.add_nodes([item])
    result.StatusCode.check()
    node = opc.opc.get_node(result.AddedNodeId)
    display_name, description = await node.read_attributes([ua.AttributeIds.DisplayName, ua.AttributeIds.Description])
    await opc.opc.delete_nodes([node])
    assert display_name.Value.Value == ua.LocalizedText("specified")
    assert description.StatusCode.value == ua.StatusCodes.BadAttributeIdInvalid


@pytest.mark.parametrize("attributes_class", [ua.ObjectAttributes, ua.VariableAttributes])
async def test_add_node_reference_ignores_unspecified_display_name(
    opc: Any, attributes_class: type[ua.ObjectAttributes | ua.VariableAttributes]
) -> None:
    is_object = attributes_class is ua.ObjectAttributes
    item = ua.AddNodesItem(
        ParentNodeId=ua.NodeIds.ObjectsFolder,
        ReferenceTypeId=ua.NodeIds.Organizes,
        BrowseName=ua.QualifiedName("UnspecifiedDisplayName", 3),
        NodeClass=ua.NodeClass.Object if is_object else ua.NodeClass.Variable,
        NodeAttributes=attributes_class(
            SpecifiedAttributes=ua.NodeAttributesMask.Description,
            DisplayName=ua.LocalizedText("not specified"),
            Description=ua.LocalizedText("specified"),
        ),
        TypeDefinition=ua.NodeIds.BaseObjectType if is_object else ua.NodeIds.BaseDataVariableType,
    )
    [result] = await opc.opc.nodes.objects.session.add_nodes([item])
    result.StatusCode.check()
    node = opc.opc.get_node(result.AddedNodeId)
    display_name = await node.read_attribute(ua.AttributeIds.DisplayName, raise_on_bad_status=False)
    references = await opc.opc.nodes.objects.get_references(ua.NodeIds.Organizes)
    await opc.opc.delete_nodes([node])
    assert display_name.Value.Value == ua.LocalizedText("UnspecifiedDisplayName")
    [reference] = [ref for ref in references if ref.NodeId == node.nodeid]
    assert reference.DisplayName == ua.LocalizedText("UnspecifiedDisplayName")


@pytest.mark.parametrize(
    "attributes_class, parent, reference_type, expected",
    [
        (ua.ObjectAttributes, ua.ObjectIds.ObjectsFolder, ua.ObjectIds.Organizes, {"EventNotifier": 0}),
        (
            ua.VariableAttributes,
            ua.ObjectIds.ObjectsFolder,
            ua.ObjectIds.Organizes,
            {
                "Value": None,
                "DataType": ua.NodeId(ua.ObjectIds.BaseDataType),
                "ValueRank": ua.ValueRank.Any,
                "AccessLevel": ua.AccessLevel.CurrentRead.mask,
                "UserAccessLevel": ua.AccessLevel.CurrentRead.mask,
                "Historizing": False,
            },
        ),
        (
            ua.MethodAttributes,
            ua.ObjectIds.ObjectsFolder,
            ua.ObjectIds.HasComponent,
            {"Executable": False, "UserExecutable": False},
        ),
        (ua.ObjectTypeAttributes, ua.ObjectIds.BaseObjectType, ua.ObjectIds.HasSubtype, {"IsAbstract": False}),
        (
            ua.VariableTypeAttributes,
            ua.ObjectIds.BaseVariableType,
            ua.ObjectIds.HasSubtype,
            {"DataType": ua.NodeId(ua.ObjectIds.BaseDataType), "ValueRank": ua.ValueRank.Any, "IsAbstract": False},
        ),
        (
            ua.ReferenceTypeAttributes,
            ua.ObjectIds.References,
            ua.ObjectIds.HasSubtype,
            {"IsAbstract": False, "Symmetric": False},
        ),
        (ua.DataTypeAttributes, ua.ObjectIds.BaseDataType, ua.ObjectIds.HasSubtype, {"IsAbstract": False}),
        (
            ua.ViewAttributes,
            ua.ObjectIds.ViewsFolder,
            ua.ObjectIds.Organizes,
            {"ContainsNoLoops": False, "EventNotifier": 0},
        ),
    ],
)
async def test_add_node_sets_unspecified_mandatory_attributes(
    opc: Any, attributes_class: type[ua.NodeAttributes], parent: int, reference_type: int, expected: dict[str, Any]
) -> None:
    item = ua.AddNodesItem(
        ParentNodeId=ua.NodeId(parent),
        ReferenceTypeId=ua.NodeId(reference_type),
        BrowseName=ua.QualifiedName("UnspecifiedMandatoryAttributes", 3),
        NodeClass=ua.NodeClass[attributes_class.__name__.removesuffix("Attributes")],
        NodeAttributes=attributes_class(SpecifiedAttributes=0),
    )
    [result] = await opc.opc.nodes.objects.session.add_nodes([item])
    result.StatusCode.check()
    node = opc.opc.get_node(result.AddedNodeId)
    values = await node.read_attributes([ua.AttributeIds[name] for name in expected])
    optional = await node.read_attribute(ua.AttributeIds.Description, raise_on_bad_status=False)
    await opc.opc.delete_nodes([node])
    assert [value.Value.Value for value in values] == list(expected.values())
    assert optional.StatusCode.value == ua.StatusCodes.BadAttributeIdInvalid


async def test_add_node_ignores_attributes_of_other_node_classes(opc: Any) -> None:
    item = ua.AddNodesItem(
        ParentNodeId=ua.NodeIds.ObjectsFolder,
        ReferenceTypeId=ua.NodeIds.Organizes,
        BrowseName=ua.QualifiedName("AllAttributesSpecified", 3),
        NodeClass=ua.NodeClass.Object,
        NodeAttributes=ua.ObjectAttributes(
            SpecifiedAttributes=ua.NodeAttributesMask.All, DisplayName=ua.LocalizedText("specified")
        ),
        TypeDefinition=ua.NodeIds.BaseObjectType,
    )
    [result] = await opc.opc.nodes.objects.session.add_nodes([item])
    result.StatusCode.check()
    node = opc.opc.get_node(result.AddedNodeId)
    display_name = await node.read_display_name()
    access_level = await node.read_attribute(ua.AttributeIds.AccessLevel, raise_on_bad_status=False)
    await opc.opc.delete_nodes([node])
    assert display_name == ua.LocalizedText("specified")
    assert access_level.StatusCode.value == ua.StatusCodes.BadAttributeIdInvalid


async def test_add_nodes(opc):
    objects = opc.opc.nodes.objects
    f = await objects.add_folder(3, "MyFolder")
    child = await objects.get_child_from_string("3:MyFolder")
    assert child == f
    o = await f.add_object(3, "MyObject")
    child = await f.get_child_from_string("3:MyObject")
    assert child == o
    v = await f.add_variable(3, "MyVariable", 6)
    child = await f.get_child_from_string("3:MyVariable")
    assert child == v
    p = await f.add_property(3, "MyProperty", 10)
    child = await f.get_child_from_string("3:MyProperty")
    assert child == p
    childs = await f.get_children()
    assert o in childs
    assert v in childs
    assert p in childs
    await opc.opc.delete_nodes([f, o, v, p, child])


async def test_modelling_rules(opc):
    obj = await opc.opc.nodes.base_object_type.add_object_type(2, "MyFooObjectType")
    v = await obj.add_variable(2, "myvar", 1.1)
    await v.set_modelling_rule(True)
    p = await obj.add_property(2, "myvar2", 1.1)
    await p.set_modelling_rule(False)

    refs = await obj.get_referenced_nodes(refs=ua.NodeIds.HasModellingRule)
    assert 0 == len(refs)

    refs = await v.get_referenced_nodes(refs=ua.NodeIds.HasModellingRule)
    assert opc.opc.get_node(ua.NodeIds.ModellingRule_Mandatory) == refs[0]

    refs = await p.get_referenced_nodes(refs=ua.NodeIds.HasModellingRule)
    assert opc.opc.get_node(ua.NodeIds.ModellingRule_Optional) == refs[0]

    with pytest.raises(TypeError):
        await v.set_modelling_rule(None)
    refs = await v.get_referenced_nodes(refs=ua.NodeIds.HasModellingRule)
    assert refs == [opc.opc.get_node(ua.NodeIds.ModellingRule_Mandatory)]

    await p.remove_modelling_rule()
    refs = await p.get_referenced_nodes(refs=ua.NodeIds.HasModellingRule)
    assert 0 == len(refs)
    await opc.opc.delete_nodes([v, p])


async def test_incl_subtypes(opc):
    base_type = await opc.opc.nodes.root.get_child_from_string("0:Types/0:ObjectTypes/0:BaseObjectType")
    descs = await base_type.get_children_descriptions(includesubtypes=True)
    assert len(descs) > 10
    descs = await base_type.get_children_descriptions(includesubtypes=False)
    assert 0 == len(descs)


async def test_browse_reflects_written_display_name(opc):
    objects = opc.opc.nodes.objects
    f = await objects.add_folder(3, "MyFolder_BrowseRefresh")
    o = await f.add_object(3, "MyObject_BrowseRefresh", ua.NodeIds.BaseObjectType)

    await o.write_attribute(
        ua.AttributeIds.DisplayName,
        ua.DataValue(ua.Variant.localized_text(ua.LocalizedText("Renamed"))),
    )

    descs = await f.get_children_descriptions()
    desc = next(d for d in descs if d.NodeId == o.nodeid)
    assert ua.LocalizedText("Renamed") == desc.DisplayName
    assert ua.NodeIds.BaseObjectType == desc.TypeDefinition

    await opc.opc.delete_nodes([o, f])


async def test_add_node_with_type(opc):
    objects = opc.opc.nodes.objects
    f = await objects.add_folder(3, "MyFolder_TypeTest")

    o = await f.add_object(3, "MyObject1", ua.NodeIds.BaseObjectType)
    assert ua.NodeIds.BaseObjectType == await o.read_type_definition()

    o = await f.add_object(3, "MyObject2", ua.NodeId(ua.ObjectIds.BaseObjectType, 0))
    assert ua.NodeIds.BaseObjectType == await o.read_type_definition()

    base_otype = opc.opc.get_node(ua.NodeIds.BaseObjectType)
    custom_otype = await base_otype.add_object_type(2, "MyFooObjectType2")

    o = await f.add_object(3, "MyObject3", custom_otype.nodeid)
    assert custom_otype.nodeid == await o.read_type_definition()

    references = await o.get_references(refs=ua.NodeIds.HasTypeDefinition, direction=ua.BrowseDirection.Forward)
    assert 1 == len(references)
    assert custom_otype.nodeid == references[0].NodeId
    await opc.opc.delete_nodes([f, o])


async def test_references_for_added_nodes(opc):
    objects = opc.opc.nodes.objects
    o = await objects.add_object(3, "MyObject4")
    nodes = await objects.get_referenced_nodes(
        refs=ua.NodeIds.Organizes,
        direction=ua.BrowseDirection.Forward,
        includesubtypes=False,
    )
    assert o in nodes
    nodes = await o.get_referenced_nodes(
        refs=ua.NodeIds.Organizes,
        direction=ua.BrowseDirection.Inverse,
        includesubtypes=False,
    )
    assert objects in nodes
    assert objects == await o.get_parent()
    assert ua.NodeIds.BaseObjectType == await o.read_type_definition()
    assert [] == await o.get_references(ua.NodeIds.HasModellingRule)

    o2 = await o.add_object(3, "MySecondObject")
    nodes = await o.get_referenced_nodes(
        refs=ua.NodeIds.HasComponent,
        direction=ua.BrowseDirection.Forward,
        includesubtypes=False,
    )
    assert o2 in nodes
    nodes = await o2.get_referenced_nodes(
        refs=ua.NodeIds.HasComponent,
        direction=ua.BrowseDirection.Inverse,
        includesubtypes=False,
    )
    assert o in nodes
    assert o == await o2.get_parent()
    assert ua.NodeIds.BaseObjectType == await o2.read_type_definition()
    assert [] == await o2.get_references(ua.NodeIds.HasModellingRule)

    v = await o.add_variable(3, "MyVariable", 6)
    nodes = await o.get_referenced_nodes(
        refs=ua.NodeIds.HasComponent,
        direction=ua.BrowseDirection.Forward,
        includesubtypes=False,
    )
    assert v in nodes
    nodes = await v.get_referenced_nodes(
        refs=ua.NodeIds.HasComponent,
        direction=ua.BrowseDirection.Inverse,
        includesubtypes=False,
    )
    assert o in nodes
    assert o == await v.get_parent()
    assert ua.NodeIds.BaseDataVariableType == await v.read_type_definition()
    assert [] == await v.get_references(ua.NodeIds.HasModellingRule)

    p = await o.add_property(3, "MyProperty", 2)
    nodes = await o.get_referenced_nodes(
        refs=ua.NodeIds.HasProperty,
        direction=ua.BrowseDirection.Forward,
        includesubtypes=False,
    )
    assert p in nodes
    nodes = await p.get_referenced_nodes(
        refs=ua.NodeIds.HasProperty,
        direction=ua.BrowseDirection.Inverse,
        includesubtypes=False,
    )
    assert o in nodes
    assert o == await p.get_parent()
    assert ua.NodeIds.PropertyType == await p.read_type_definition()
    assert [] == await p.get_references(ua.NodeIds.HasModellingRule)

    m = await objects.get_child_from_string("2:ServerMethod")
    assert [] == await m.get_references(ua.NodeIds.HasModellingRule)


async def test_path(opc):
    of = await opc.opc.nodes.objects.add_folder(1, "titif")
    op = await of.add_object(3, "opath")
    path = await op.get_path()
    assert [opc.opc.nodes.root, opc.opc.nodes.objects, of, op] == path
    path = await op.get_path(2)
    assert [of, op] == path
    target = opc.opc.get_node_from_string("i=13387")
    path = await target.get_path()
    assert [
        opc.opc.nodes.root,
        opc.opc.nodes.types,
        opc.opc.nodes.object_types,
        opc.opc.nodes.base_object_type,
        opc.opc.nodes.folder_type,
        opc.opc.get_node(ua.NodeIds.FileDirectoryType),
        target,
    ] == path


async def test_get_endpoints(opc):
    endpoints = await opc.opc.get_endpoints()
    assert len(endpoints) > 0
    assert endpoints[0].EndpointUrl.startswith("opc.tcp://")


async def test_failed_instantiate_and_copy_raise(opc):
    objects = opc.opc.nodes.objects
    dev_t = await opc.opc.nodes.base_object_type.add_object_type(3, "FailingDeviceType")
    existing = await objects.add_object(3, "AlreadyThere")
    with pytest.raises(ua.uaerrors.BadNodeIdExists):
        await instantiate(objects, dev_t, nodeid=existing.nodeid)
    with pytest.raises(ua.uaerrors.BadNodeIdExists):
        await objects.add_object_with_id(existing.nodeid, ua.QualifiedName("Other", 3), dev_t.nodeid)
    with pytest.raises(ua.uaerrors.BadNodeIdExists):
        await copy_node(objects, dev_t, nodeid=existing.nodeid)
    await opc.opc.delete_nodes([existing, dev_t])


async def test_history_read_checks_status(opc):
    var = await opc.opc.nodes.objects.add_variable(3, "NotHistorized", 1.0)
    details = ua.ReadRawModifiedDetails(StartTime=ua.get_win_epoch(), EndTime=ua.get_win_epoch())
    with pytest.raises(ua.UaStatusCodeError):
        await var.history_read(details)
    await opc.opc.delete_nodes([var])


async def test_copy_node(opc):
    dev_t = await opc.opc.nodes.base_structure_type.add_object_type(0, "MyDevice")
    _ = await dev_t.add_variable(0, "sensor", 1.0)
    _ = await dev_t.add_property(0, "sensor_id", "0340")
    ctrl_t = await dev_t.add_object(0, "controller")
    prop_t = await ctrl_t.add_property(0, "state", "Running")
    # Create device sutype
    devd_t = await dev_t.add_object_type(0, "MyDeviceDerived")
    _ = await devd_t.add_variable(0, "childparam", 1.0)
    _ = await devd_t.add_property(0, "sensorx_id", "0340")
    nodes = await copy_node(opc.opc.nodes.objects, dev_t)
    mydevice = nodes[0]
    assert ua.NodeClass.ObjectType == await mydevice.read_node_class()
    assert 4 == len(await mydevice.get_children())
    _ = await mydevice.get_child_from_string("0:controller")
    prop = await mydevice.get_child_from_string("0:controller/0:state")
    assert ua.NodeIds.PropertyType == await prop.read_type_definition()
    assert "Running" == await prop.read_value()
    assert prop.nodeid != prop_t.nodeid


async def test_instantiate_1(opc):
    # Create device type
    dev_t = await opc.opc.nodes.base_object_type.add_object_type(0, "MyDevice")
    v_t = await dev_t.add_variable(0, "sensor", 1.0)
    await v_t.set_modelling_rule(True)
    p_t = await dev_t.add_property(0, "sensor_id", "0340")
    await p_t.set_modelling_rule(True)
    ctrl_t = await dev_t.add_object(0, "controller")
    await ctrl_t.set_modelling_rule(True)
    v_opt_t = await dev_t.add_variable(0, "vendor", 1.0)
    await v_opt_t.set_modelling_rule(False)
    v_none_t = await dev_t.add_variable(0, "model", 1.0)
    await v_none_t.remove_modelling_rule()
    prop_t = await ctrl_t.add_property(0, "state", "Running")
    await prop_t.set_modelling_rule(True)
    assert await prop_t.read_value() == "Running"

    # Create device sutype
    devd_t = await dev_t.add_object_type(0, "MyDeviceDerived")
    v_t = await devd_t.add_variable(0, "childparam", 1.0)
    await v_t.set_modelling_rule(True)
    p_t = await devd_t.add_property(0, "sensorx_id", "0340")
    await p_t.set_modelling_rule(True)

    # instanciate device
    nodes = await instantiate(opc.opc.nodes.objects, dev_t, bname=ua.QualifiedName("Device0001", 2))
    mydevice = nodes[0]

    assert ua.NodeClass.Object == await mydevice.read_node_class()
    assert dev_t.nodeid == await mydevice.read_type_definition()
    _ = await mydevice.get_child_from_string("0:controller")
    prop = await mydevice.get_child_from_string("0:controller/0:state")
    _ = await mydevice.get_child_from_string("0:vendor")
    with pytest.raises(ua.uaerrors.BadNoMatch):
        await mydevice.get_child_from_string("0:model")
    with pytest.raises(ua.uaerrors.BadNoMatch):
        await mydevice.get_child_from_string("0:MyDeviceDerived")

    assert ua.NodeIds.PropertyType == await prop.read_type_definition()
    assert "Running" == await prop.read_value()
    assert prop.nodeid != prop_t.nodeid

    # instanciate device subtype
    nodes = await instantiate(opc.opc.nodes.objects, devd_t, bname=ua.QualifiedName("Device0002", 2))
    mydevicederived = nodes[0]
    _ = await mydevicederived.get_child_from_string("0:sensorx_id")
    _ = await mydevicederived.get_child_from_string("0:childparam")
    _ = await mydevicederived.get_child_from_string("0:sensor")
    _ = await mydevicederived.get_child_from_string("0:sensor_id")
    await opc.opc.delete_nodes([devd_t, dev_t])


async def test_instantiate_string_nodeid(opc):
    # Create device type
    dev_t = await opc.opc.nodes.base_object_type.add_object_type(0, "MyDevice2")
    v_t = await dev_t.add_variable(0, "sensor", 1.0)
    await v_t.set_modelling_rule(True)
    p_t = await dev_t.add_property(0, "sensor_id", "0340")
    await p_t.set_modelling_rule(True)
    ctrl_t = await dev_t.add_object(0, "controller")
    await ctrl_t.set_modelling_rule(True)
    prop_t = await ctrl_t.add_property(0, "state", "Running")
    await prop_t.set_modelling_rule(True)

    # instanciate device
    nodes = await instantiate(
        opc.opc.nodes.objects,
        dev_t,
        nodeid=ua.NodeId("InstDevice", 2, ua.NodeIdType.String),
        bname=ua.QualifiedName("InstDevice", 2),
    )
    mydevice = nodes[0]

    assert ua.NodeClass.Object == await mydevice.read_node_class()
    assert dev_t.nodeid == await mydevice.read_type_definition()
    obj = await mydevice.get_child_from_string("0:controller")
    obj_nodeid_ident = obj.nodeid.Identifier
    prop = await mydevice.get_child_from_string("0:controller/0:state")
    assert "InstDevice.controller" == obj_nodeid_ident
    assert ua.NodeIds.PropertyType == await prop.read_type_definition()
    assert "Running" == await prop.read_value()
    assert prop.nodeid != prop_t.nodeid
    await opc.opc.delete_nodes([dev_t])


async def test_instantiate_abstract(opc):
    finit_statemachine_type = opc.opc.get_node_from_string("ns=0;i=2771")  # IsAbstract=True
    with pytest.raises(ua.UaError):
        _ = await instantiate(
            opc.opc.nodes.objects,
            finit_statemachine_type,
            bname=ua.QualifiedName("TestFiniteStateMachine", 2),
        )


async def test_instantiate_organizes_references_shared_nodes(opc):
    dev_t = await opc.opc.nodes.base_object_type.add_object_type(2, "GroupedDeviceType")
    func_group_t = await dev_t.add_object(2, "FuncGroup")
    await func_group_t.set_modelling_rule(True)
    param_set_t = await dev_t.add_object(2, "ParameterSet")
    await param_set_t.set_modelling_rule(True)
    manual_t = await param_set_t.add_variable(2, "DeviceManual", "manual.pdf")
    await manual_t.set_modelling_rule(True)
    method_set_t = await dev_t.add_object(2, "MethodSet")
    await method_set_t.set_modelling_rule(True)
    method_t = await method_set_t.add_method(2, "SomeMethod", None)
    await method_t.set_modelling_rule(True)
    await func_group_t.add_reference(manual_t.nodeid, ua.NodeIds.Organizes)
    await func_group_t.add_reference(method_t.nodeid, ua.NodeIds.Organizes)

    nodes = await instantiate(
        opc.opc.nodes.objects,
        dev_t,
        nodeid=ua.NodeId("GroupedDevice1", 2, ua.NodeIdType.String),
        bname=ua.QualifiedName("GroupedDevice1", 2),
        instantiate_optional=False,
    )
    device = nodes[0]
    param_manual = await device.get_child_from_string("2:ParameterSet/2:DeviceManual")
    group_manual = await device.get_child_from_string("2:FuncGroup/2:DeviceManual")
    method_node = await device.get_child_from_string("2:MethodSet/2:SomeMethod")
    group_method = await device.get_child_from_string("2:FuncGroup/2:SomeMethod")
    func_group = await device.get_child_from_string("2:FuncGroup")

    assert param_manual.nodeid == group_manual.nodeid
    assert param_manual.nodeid.Identifier == "GroupedDevice1.ParameterSet.DeviceManual"
    assert method_node.nodeid == group_method.nodeid
    assert method_node.nodeid.Identifier == "GroupedDevice1.MethodSet.SomeMethod"
    organized_ids = {ref.NodeId for ref in await func_group.get_references(refs=ua.NodeIds.Organizes)}
    assert {param_manual.nodeid, method_node.nodeid}.issubset(organized_ids)
    assert len(nodes) == len({n.nodeid for n in nodes})
    await opc.opc.delete_nodes([*nodes, dev_t])


async def test_instantiate_subtype_overridden_functional_group_and_modelling_rules(opc):
    base_t = await opc.opc.nodes.base_object_type.add_object_type(2, "TopologyBaseType")
    base_rev = await base_t.add_property(2, "DeviceRevision", "1.0")
    await base_rev.set_modelling_rule(False)
    base_hw = await base_t.add_property(2, "HardwareRevision", "A")
    await base_hw.set_modelling_rule(False)
    base_ident = await base_t.add_object(2, "Identification")
    await base_ident.set_modelling_rule(False)
    await base_ident.add_reference(base_rev.nodeid, ua.NodeIds.Organizes)
    await base_ident.add_reference(base_hw.nodeid, ua.NodeIds.Organizes)

    sub_t = await base_t.add_object_type(2, "DeviceSubType")
    sub_rev = await sub_t.add_property(2, "DeviceRevision", "2.0")
    await sub_rev.set_modelling_rule(True)
    sub_ident = await sub_t.add_object(2, "Identification")
    await sub_ident.set_modelling_rule(True)

    nodes = await instantiate(
        opc.opc.nodes.objects,
        sub_t,
        bname=ua.QualifiedName("DeviceSub1", 2),
        instantiate_optional=False,
    )
    device = nodes[0]
    rev = await device.get_child_from_string("2:DeviceRevision")
    ident_rev = await device.get_child_from_string("2:Identification/2:DeviceRevision")

    assert await rev.read_value() == "2.0"
    assert rev.nodeid == ident_rev.nodeid
    with pytest.raises(ua.uaerrors.BadNoMatch):
        await device.get_child_from_string("2:HardwareRevision")
    with pytest.raises(ua.uaerrors.BadNoMatch):
        await device.get_child_from_string("2:Identification/2:HardwareRevision")
    await opc.opc.delete_nodes([*nodes, sub_t, base_t])


async def test_instantiate_organizes_standalone_child_and_reuses_across_groups(opc):
    dev_t = await opc.opc.nodes.base_object_type.add_object_type(2, "FolderOnlyDeviceType")
    group_a_t = await dev_t.add_object(2, "GroupA")
    await group_a_t.set_modelling_rule(True)
    group_b_t = await dev_t.add_object(2, "GroupB")
    await group_b_t.set_modelling_rule(True)
    standalone_t = await group_a_t.add_folder(2, "SharedItem")
    await standalone_t.set_modelling_rule(True)
    await group_b_t.add_reference(standalone_t.nodeid, ua.NodeIds.Organizes)

    nodes = await instantiate(
        opc.opc.nodes.objects,
        dev_t,
        bname=ua.QualifiedName("FolderOnlyDevice1", 2),
        instantiate_optional=False,
    )
    device = nodes[0]
    item_a = await device.get_child_from_string("2:GroupA/2:SharedItem")
    item_b = await device.get_child_from_string("2:GroupB/2:SharedItem")
    assert item_a.nodeid == item_b.nodeid
    assert item_a.nodeid != standalone_t.nodeid
    await opc.opc.delete_nodes([*nodes, dev_t])


async def test_variable_with_datatype(opc):
    v1 = await opc.opc.nodes.objects.add_variable(
        3,
        "VariableEnumType1",
        ua.ApplicationType.ClientAndServer,
        datatype=ua.NodeIds.ApplicationType,
    )
    tp1 = await v1.read_data_type()
    assert tp1 == ua.NodeIds.ApplicationType

    v2 = await opc.opc.nodes.objects.add_variable(
        3,
        "VariableEnumType2",
        ua.ApplicationType.ClientAndServer,
        datatype=ua.NodeIds.ApplicationType,
    )
    tp2 = await v2.read_data_type()
    assert tp2 == ua.NodeIds.ApplicationType
    await opc.opc.delete_nodes([v1, v2])


async def test_enum(opc):
    # create enum type
    enums = await opc.opc.nodes.root.get_child_from_string("0:Types/0:DataTypes/0:BaseDataType/0:Enumeration")
    myenum_type = await enums.add_data_type(0, "MyEnum")
    es = await myenum_type.add_variable(
        0,
        "EnumStrings",
        [
            ua.LocalizedText("String0"),
            ua.LocalizedText("String1"),
            ua.LocalizedText("String2"),
        ],
        ua.VariantType.LocalizedText,
    )
    # es.write_value_rank(1)
    # instantiate
    o = opc.opc.nodes.objects
    myvar = await o.add_variable(2, "MyEnumVar", ua.LocalizedText("String1"), datatype=myenum_type.nodeid)
    # myvar.set_writable(True)
    # tests
    assert myenum_type.nodeid == await myvar.read_data_type()
    await myvar.write_value(ua.LocalizedText("String2"))
    await opc.opc.delete_nodes([es, myvar])
    await opc.opc.delete_nodes([myenum_type])


async def test_supertypes(opc):
    nint32 = opc.opc.get_node(ua.NodeIds.Int32)
    node = await ua_utils.get_node_supertype(nint32)
    assert opc.opc.get_node(ua.NodeIds.Integer) == node

    nodes = await ua_utils.get_node_supertypes(nint32)
    assert opc.opc.get_node(ua.NodeIds.Number) == nodes[1]
    assert opc.opc.get_node(ua.NodeIds.Integer) == nodes[0]

    # test custom
    dtype = await nint32.add_data_type(0, "MyCustomDataType")
    node = await ua_utils.get_node_supertype(dtype)
    assert nint32 == node

    dtype2 = await dtype.add_data_type(0, "MyCustomDataType2")
    node = await ua_utils.get_node_supertype(dtype2)
    assert dtype == node
    await opc.opc.delete_nodes([dtype, dtype2])


async def test_base_data_type(opc):
    nint32 = opc.opc.get_node(ua.NodeIds.Int32)
    dtype = await nint32.add_data_type(0, "MyCustomDataType")
    dtype2 = await dtype.add_data_type(0, "MyCustomDataType2")
    assert nint32 == await ua_utils.get_base_data_type(dtype)
    assert nint32 == await ua_utils.get_base_data_type(dtype2)

    ext = await opc.opc.nodes.objects.add_variable(0, "MyExtensionObject", ua.Argument())
    d = await ext.read_data_type()
    d = opc.opc.get_node(d)
    assert opc.opc.get_node(ua.NodeIds.Structure) == await ua_utils.get_base_data_type(d)
    assert ua.VariantType.ExtensionObject == await ua_utils.data_type_to_variant_type(d)
    await opc.opc.delete_nodes([ext])


async def test_data_type_to_variant_type(opc):
    test_data = {
        ua.ObjectIds.Boolean: ua.VariantType.Boolean,
        ua.ObjectIds.Byte: ua.VariantType.Byte,
        ua.ObjectIds.String: ua.VariantType.String,
        ua.ObjectIds.Int32: ua.VariantType.Int32,
        ua.ObjectIds.UInt32: ua.VariantType.UInt32,
        ua.ObjectIds.NodeId: ua.VariantType.NodeId,
        ua.ObjectIds.LocalizedText: ua.VariantType.LocalizedText,
        ua.ObjectIds.Structure: ua.VariantType.ExtensionObject,
        ua.ObjectIds.EnumValueType: ua.VariantType.ExtensionObject,
        ua.ObjectIds.Enumeration: ua.VariantType.Int32,  # enumeration
        ua.ObjectIds.AttributeWriteMask: ua.VariantType.UInt32,
        ua.ObjectIds.AxisScaleEnumeration: ua.VariantType.Int32,  # enumeration
    }
    for dt, vdt in test_data.items():
        k = await ua_utils.data_type_to_variant_type(opc.opc.get_node(ua.NodeId(dt)))
        assert vdt == k


async def test_guid_node_id():
    """
    Test that a Node can be instantiated with a GUID string and that the NodeId ca be converted to binary.
    """
    node = Node(None, ua.NodeId.from_string("ns=4;g=35d5f86f-2777-4550-9d48-b098f5ee285c"))
    binary_node_id = ua.ua_binary.nodeid_to_binary(node.nodeid)
    assert isinstance(binary_node_id, bytes)


async def test_import_xml_data_type_definition(opc):
    if hasattr(ua, "MySubstruct"):
        delattr(ua, "MySubstruct")
    if hasattr(ua, "MyStruct"):
        delattr(ua, "MyStruct")

    nodes = await opc.opc.import_xml("tests/substructs.xml")
    assert hasattr(ua, "MySubstruct")
    assert hasattr(ua, "MyStruct")

    datatype = opc.opc.get_node(ua.MySubstruct.data_type)
    sdef = await datatype.read_data_type_definition()
    assert isinstance(sdef, ua.StructureDefinition)
    s = ua.MyStruct()

    s.toto = 0.1
    ss = ua.MySubstruct()
    assert ss.titi is None
    assert ss.opt_array is None
    assert isinstance(ss.structs, list)
    ss.titi = 1.0
    ss.structs.append(s)
    ss.structs.append(s)

    var = await opc.opc.nodes.objects.add_variable(2, "MySubStructVar", ss, datatype=ua.MySubstruct.data_type)

    s2 = await var.read_value()
    assert s2.structs[1].toto == ss.structs[1].toto == 0.1
    assert s2.opt_array is None
    s2.opt_array = [1]
    await var.write_value(s2)
    s2 = await var.read_value()
    assert s2.opt_array == [1]
    await opc.opc.delete_nodes([datatype, var])
    await opc.opc.delete_nodes([opc.opc.get_node(node) for node in nodes])


async def test_import_xml_data_no_auto_load_type_definition(opc):
    # if al present in ua remove it (left overs of other tests)
    if hasattr(ua, "MySubstruct"):
        delattr(ua, "MySubstruct")
    if hasattr(ua, "MyStruct"):
        delattr(ua, "MyStruct")
    if hasattr(ua, "MyEnum"):
        delattr(ua, "MyEnum")
    await opc.opc.import_xml("tests/substructs.xml", auto_load_definitions=False)
    assert hasattr(ua, "MySubstruct") is False
    assert hasattr(ua, "MyStruct") is False
    assert hasattr(ua, "MyEnum") is False


async def test_struct_data_type(opc):
    assert isinstance(ua.AddNodesItem.data_type, ua.NodeId)
    node = opc.opc.get_node(ua.AddNodesItem.data_type)
    path = await node.get_path()
    assert opc.opc.nodes.base_structure_type in path
    await opc.opc.delete_nodes([node])


async def test_import_xml_enum_data_type_definition(opc):
    if hasattr(ua, "MyEnum"):
        delattr(ua, "MyEnum")

    nodes = await opc.opc.import_xml("tests/testenum104.xml")
    assert hasattr(ua, "MyEnum")
    e = ua.MyEnum.val2
    var = await opc.opc.nodes.objects.add_variable(2, "MyEnumVar", e, datatype=ua.enums_datatypes[ua.MyEnum])
    e2 = await var.read_value()
    assert e2 == ua.MyEnum.val2
    await opc.opc.delete_nodes([var])
    await opc.opc.delete_nodes([opc.opc.get_node(node) for node in nodes])


async def test_duplicated_browsenames_same_ns_protperties(opc):
    parentfolder = await opc.opc.nodes.objects.add_folder(2, "parent_folder")
    _ = await parentfolder.add_property(2, "Myproperty", 123)
    try:
        _ = await parentfolder.add_property(2, "Myproperty", 456)
        await opc.opc.delete_nodes([parentfolder])
        pytest.fail("childproperty2 should never be created!")
    except Exception:
        await opc.opc.delete_nodes([parentfolder])
        return


async def test_custom_enum_x(opc):
    idx = 4
    await new_enum(
        opc.opc,
        idx,
        "MyCustEnum",
        [
            "titi",
            "toto",
            "None",
        ],
    )

    await opc.opc.load_data_type_definitions()

    var = await opc.opc.nodes.objects.add_variable(idx, "my_enum", ua.MyCustEnum.toto)
    val = await var.read_value()
    assert val == 1


async def test_custom_enum_with_bad_dtd(opc, caplog):
    """Enum with invalid type definition is skipped and an error is logged"""
    caplog.set_level("ERROR")
    idx = 4
    dtype = await opc.opc.nodes.enum_data_type.add_data_type(idx, "MyEnum")
    # Set some garbage as type definition
    await dtype.write_data_type_definition(ua.StructureField())

    # If leftover from previous test, it would be skipped, clear out
    try:
        del ua.MyEnum
    except AttributeError:
        pass
    # Does not raise
    await opc.opc.load_data_type_definitions()
    # Check that error was logged
    logs = [t for t in caplog.record_tuples if t[0].endswith(".structures104")]
    assert len(logs) == 1
    message = logs[0][2]
    assert "MyEnum" in message
    assert "Failed to generate class from UA datatype" in message


async def test_custom_struct_with_null_browsename_sibling(opc, caplog):
    """A DataType node with a null/empty BrowseName (seen on some real servers, see
    https://github.com/FreeOpcUa/opcua-asyncio/issues/1990) must not abort parsing of
    the rest of the type hierarchy.
    """
    caplog.set_level("ERROR")
    idx = 4

    # A well-formed struct that should still be loaded despite its malformed sibling.
    await new_struct(
        opc.opc,
        idx,
        "MyGoodStruct",
        [new_struct_field("MyBool", ua.NodeIds.Boolean)],
    )

    # A struct DataType node with a null BrowseName.Name, as reported by some servers.
    dtype = await opc.opc.nodes.base_structure_type.add_data_type_with_id(
        ua.NodeId("MyBadStructType", idx), ua.QualifiedName(None, idx)
    )
    sdef = ua.StructureDefinition()
    sdef.StructureType = ua.StructureType.Structure
    sdef.Fields = [new_struct_field("MyInt32", ua.NodeIds.Int32)]
    await dtype.write_data_type_definition(sdef)

    for name in ("MyGoodStruct",):
        try:
            delattr(ua, name)
        except AttributeError:
            pass

    # Does not raise
    await opc.opc.load_data_type_definitions()

    assert hasattr(ua, "MyGoodStruct")


async def test_custom_option_set(opc):
    idx = 4
    await new_enum(opc.opc, idx, "MyOptionSet", ["tata", "titi", "toto", "None"], True)
    await opc.opc.load_data_type_definitions()
    assert ua.MyOptionSet.toto | ua.MyOptionSet.titi == ua.MyOptionSet((1 << 2) | (1 << 1))
    var = await opc.opc.nodes.objects.add_variable(idx, "my_option", ua.MyOptionSet.toto | ua.MyOptionSet.titi)
    val = await var.read_value()
    assert val == (1 << 2) | (1 << 1)


async def test_custom_option_set_as_structure_definition(opc):
    """Option set defined via structure definition is understood.

    This is arguably outside the standard but observed on some servers.
    """
    idx = 4
    server = opc.opc
    await new_enum(opc.opc, idx, "MyOptionSet", ["tata", "titi", "toto", "None"], True)
    sdef = ua.StructureDefinition()
    for name in ["tata", "titi", "toto", "None"]:
        field = ua.StructureField()
        field.Name = name
        sdef.Fields.append(field)
    dtype = await server.nodes.option_set_type.add_data_type(idx, name)
    await dtype.write_data_type_definition(sdef)

    await opc.opc.load_data_type_definitions()
    assert ua.MyOptionSet.toto | ua.MyOptionSet.titi == ua.MyOptionSet((1 << 2) | (1 << 1))
    var = await opc.opc.nodes.objects.add_variable(idx, "my_option", ua.MyOptionSet.toto | ua.MyOptionSet.titi)
    val = await var.read_value()
    assert val == (1 << 2) | (1 << 1)


async def test_custom_struct_(opc):
    idx = 4

    await new_struct(
        opc.opc,
        idx,
        "MyMyStruct",
        [
            new_struct_field("MyBool", ua.NodeIds.Boolean),
            new_struct_field("MyUInt32", ua.NodeIds.UInt32, array=True),
        ],
    )

    await opc.opc.load_data_type_definitions()
    mystruct = ua.MyMyStruct()
    mystruct.MyUInt32 = [78, 79]
    var = await opc.opc.nodes.objects.add_variable(idx, "my_struct", mystruct, ua.VariantType.ExtensionObject)
    val = await var.read_value()
    assert val.MyUInt32 == [78, 79]


async def test_custom_struct_with_a_field_named_encoding(opc):
    idx = 4

    await new_struct(
        opc.opc,
        idx,
        "MyEncodingFieldStruct",
        [
            new_struct_field("Encoding", ua.NodeIds.Int32),
            new_struct_field("MyString", ua.NodeIds.String),
        ],
    )

    await opc.opc.load_data_type_definitions()
    mystruct = ua.MyEncodingFieldStruct()
    mystruct.Encoding = 7
    mystruct.MyString = "seven"
    var = await opc.opc.nodes.objects.add_variable(
        idx, "my_encoding_field_struct", mystruct, ua.VariantType.ExtensionObject
    )
    val = await var.read_value()
    assert val.Encoding == 7
    assert val.MyString == "seven"


async def test_custom_struct_with_optional_fields(opc):
    idx = 4

    await new_struct(
        opc.opc,
        idx,
        "MyOptionalStruct",
        [
            new_struct_field("MyBool", ua.NodeIds.Boolean),
            new_struct_field("MyUInt32", ua.NodeIds.UInt32),
            new_struct_field("MyString", ua.NodeIds.String, optional=True),
            new_struct_field("MyInt64", ua.NodeIds.Int64, optional=True),
        ],
    )

    await opc.opc.load_data_type_definitions()

    my_struct_optional = ua.MyOptionalStruct()
    assert my_struct_optional.MyBool is not None
    assert my_struct_optional.MyUInt32 is not None
    assert my_struct_optional.MyString is None
    assert my_struct_optional.MyInt64 is None

    my_struct_optional.MyUInt32 = 45
    my_struct_optional.MyInt64 = -67
    var = await opc.opc.nodes.objects.add_variable(
        idx,
        "my_struct_optional",
        my_struct_optional,
        ua.VariantType.ExtensionObject,
    )

    val = await var.read_value()
    assert val.MyUInt32 == 45
    assert val.MyInt64 == -67
    assert val.MyString is None

    my_struct_optional = ua.MyOptionalStruct()
    my_struct_optional.MyUInt32 = 45
    my_struct_optional.MyInt64 = -67
    my_struct_optional.MyString = "abc"
    await var.write_value(my_struct_optional)
    val = await var.read_value()
    assert val.MyUInt32 == 45
    assert val.MyInt64 == -67
    assert val.MyString == "abc"


async def test_custom_struct_union(opc):
    idx = 4
    await new_struct(
        opc.opc,
        idx,
        "MyUnionStruct",
        [
            new_struct_field("MyString", ua.NodeIds.String),
            new_struct_field("MyInt64", ua.NodeIds.Int64),
        ],
        is_union=True,
    )
    await opc.opc.load_data_type_definitions()
    my_union = ua.MyUnionStruct()
    my_union.MyInt64 = 555
    var = await opc.opc.nodes.objects.add_variable(idx, "my_union_struct", my_union, ua.VariantType.ExtensionObject)
    val = await var.read_value()
    assert val.MyInt64 == 555
    assert val.MyString is None
    my_union.MyString = "1234"
    await var.write_value(my_union)
    val = await var.read_value()
    assert val.MyInt64 is None
    assert val.MyString == "1234"

    # test for union with the same type and multiple fields
    await new_struct(
        opc.opc,
        idx,
        "MyDuplicateTypeUnionStruct",
        [
            new_struct_field("MyString", ua.NodeIds.String),
            new_struct_field("MyInt64", ua.NodeIds.Int64),
            new_struct_field("MySecondString", ua.NodeIds.String),
        ],
        is_union=True,
    )
    await opc.opc.load_data_type_definitions()
    my_union = ua.MyDuplicateTypeUnionStruct()
    my_union.MyInt64 = 555
    var = await opc.opc.nodes.objects.add_variable(
        idx,
        "my_duplicate_union_struct",
        my_union,
        ua.VariantType.ExtensionObject,
    )
    val = await var.read_value()
    assert val.MyInt64 == 555
    assert val.MyString is None
    assert val.MySecondString is None
    my_union.MyString = "1234"
    await var.write_value(my_union)
    val = await var.read_value()
    assert val.MyInt64 is None
    assert val.MyString == "1234"
    assert val.MySecondString is None
    my_union.MySecondString = "ABC"
    await var.write_value(my_union)
    val = await var.read_value()
    assert val.MyInt64 is None
    assert val.MyString is None
    assert val.MySecondString == "ABC"


async def test_custom_struct_of_struct(opc):
    idx = 4

    dtype, _encs = await new_struct(
        opc.opc,
        idx,
        "MySubStruct2",
        [
            new_struct_field("MyBool", ua.NodeIds.Boolean),
            new_struct_field("MyUInt32", ua.NodeIds.UInt32),
        ],
    )

    await new_struct(
        opc.opc,
        idx,
        "MyMotherStruct2",
        [
            new_struct_field("MyBool", ua.NodeIds.Boolean),
            new_struct_field("MySubStruct", dtype.nodeid),
        ],
    )

    await opc.opc.load_data_type_definitions()

    mystruct = ua.MyMotherStruct2()
    mystruct.MySubStruct = ua.MySubStruct2()
    mystruct.MySubStruct.MyUInt32 = 78
    var = await opc.opc.nodes.objects.add_variable(idx, "my_mother_struct", mystruct)
    val = await var.read_value()
    assert val.MySubStruct.MyUInt32 == 78


async def test_custom_list_of_struct(opc):
    idx = 4

    dtype, _encs = await new_struct(
        opc.opc,
        idx,
        "MySubStruct3",
        [
            new_struct_field("MyBool", ua.NodeIds.Boolean),
            new_struct_field("MyUInt32", ua.NodeIds.UInt32),
        ],
    )

    await new_struct(
        opc.opc,
        idx,
        "MyMotherStruct3",
        [
            new_struct_field("MyBool", ua.NodeIds.Boolean),
            new_struct_field("MySubStruct", dtype.nodeid, array=True),
        ],
    )

    await opc.opc.load_data_type_definitions()

    mystruct = ua.MyMotherStruct3()
    mystruct.MySubStruct = [ua.MySubStruct3()]
    mystruct.MySubStruct[0].MyUInt32 = 78
    var = await opc.opc.nodes.objects.add_variable(idx, "my_mother_struct3", mystruct, ua.VariantType.ExtensionObject)
    val = await var.read_value()
    assert val.MySubStruct[0].MyUInt32 == 78


async def test_custom_struct_with_enum(opc):
    idx = 4

    dtype = await new_enum(
        opc.opc,
        idx,
        "MyCustEnum2",
        [
            "titi",
            "toto",
            "tutu",
        ],
    )

    await new_struct(
        opc.opc,
        idx,
        "MyStructEnum",
        [
            new_struct_field("MyBool", ua.NodeIds.Boolean),
            new_struct_field("MyEnum", dtype.nodeid),
        ],
    )

    await opc.opc.load_data_type_definitions()

    mystruct = ua.MyStructEnum()
    mystruct.MyEnum = ua.MyCustEnum2.tutu
    var = await opc.opc.nodes.objects.add_variable(idx, "my_struct2", mystruct, ua.VariantType.ExtensionObject)
    val = await var.read_value()
    assert val.MyEnum == ua.MyCustEnum2.tutu
    assert isinstance(val.MyEnum, ua.MyCustEnum2)


async def test_nested_struct_arrays(opc):
    idx = 4

    snode1, _ = await new_struct(
        opc.opc,
        idx,
        "MyStruct4",
        [
            new_struct_field("MyBool", ua.NodeIds.Boolean),
            new_struct_field("MyUInt32List", ua.NodeIds.UInt32, array=True),
        ],
    )

    _snode2, _ = await new_struct(
        opc.opc,
        idx,
        "MyNestedStruct",
        [
            new_struct_field("MyStructArray", snode1.nodeid, array=True),
        ],
    )

    await opc.opc.load_data_type_definitions()

    mystruct = ua.MyNestedStruct()
    mystruct.MyStructArray = [ua.MyStruct4(), ua.MyStruct4()]
    var = await opc.opc.nodes.objects.add_variable(idx, "nested", mystruct, ua.VariantType.ExtensionObject)
    val = await var.read_value()
    assert len(val.MyStructArray) == 2
    assert mystruct.MyStructArray == val.MyStructArray


@contextlib.contextmanager
def expect_file_creation(filename: str):
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / filename
        yield path
        assert Path.is_file(path), f"File {path} should have been created"


async def test_custom_struct_export(opc):
    idx = 1

    dtype, encs = await new_struct(
        opc.opc,
        idx,
        "MyMyStructExport",
        [
            new_struct_field("MyBool", ua.NodeIds.Boolean),
            new_struct_field("MyUInt32", ua.NodeIds.UInt32, array=True),
        ],
    )
    with expect_file_creation("custom_struct_export.xml") as path:
        await opc.opc.export_xml([dtype, *encs], path)


async def test_custom_enum_export(opc):
    idx = 1

    dtype = await new_enum(
        opc.opc,
        idx,
        "MyCustEnumExport",
        [
            "titi",
            "toto",
            "tutu",
        ],
    )
    with expect_file_creation("custom_enum_export.xml") as path:
        await opc.opc.export_xml([dtype], path)


async def test_custom_enum_import(opc):
    nodes = await opc.opc.import_xml("tests/custom_enum.xml")
    nodes = [opc.opc.get_node(node) for node in nodes]  # FIXME why does it return nodeids and not nodes?
    node = nodes[0]
    sdef = await node.read_data_type_definition()
    assert sdef.Fields[0].Name == "titi"
    assert sdef.Fields[0].Description.Text == "Description for titi."
    with expect_file_creation("custom_enum_v2.xml") as path:
        await opc.opc.export_xml(nodes, path)


async def test_custom_uinteger_option_set_import(opc):
    await opc.opc.import_xml("tests/custom_uinteger_option_set.xml")
    assert issubclass(ua.MyUInt16OptionSet, IntFlag)
    flags = ua.MyUInt16OptionSet.First | ua.MyUInt16OptionSet.Tenth
    assert flags == (1 << 0) | (1 << 9)
    assert len(to_binary(ua.MyUInt16OptionSet, flags)) == 2
    value = ua.MyOptionSetStruct(Flags=flags, Name="flags")
    decoded = struct_from_binary(ua.MyOptionSetStruct, ua.utils.Buffer(struct_to_binary(value)))
    assert decoded == value


async def test_custom_struct_import(opc):
    nodes = await opc.opc.import_xml("tests/custom_struct.xml")
    nodes = [opc.opc.get_node(node) for node in nodes]  # FIXME why does it return nodeids and not nodes?
    node = nodes[0]  # FIXME: make that more robust
    sdef = await node.read_data_type_definition()
    assert sdef.StructureType == ua.StructureType.Structure
    assert sdef.Fields[0].Name == "MyBool"
    assert sdef.Fields[0].DataType == ua.NodeIds.Boolean
    assert sdef.Fields[0].Description.Text == "Description for MyBool."
    with expect_file_creation("custom_enum_v2.xml") as path:
        await opc.opc.export_xml(nodes, path)


async def test_custom_struct_recursive(opc):
    nodes = await opc.opc.import_xml("tests/custom_struct_recursive.xml")
    await opc.opc.load_data_type_definitions()

    nodes = [opc.opc.get_node(node) for node in nodes]  # FIXME why does it return nodeids and not nodes?
    node = nodes[0]  # FIXME: make that more robust
    sdef = await node.read_data_type_definition()
    assert sdef.StructureType == ua.StructureType.Structure
    assert sdef.Fields[0].Name == "Subparameters"

    # Check encoding / decoding
    param = ua.MyParameterType(Value=2)
    param.Subparameters.append(ua.MyParameterType(Value=1))
    bin = struct_to_binary(param)
    res = struct_from_binary(ua.MyParameterType, ua.utils.Buffer(bin))
    assert param == res

    with expect_file_creation("custom_struct_recursive_export.xml") as path:
        await opc.opc.export_xml(nodes, path)


async def test_enum_string_identifier_and_spaces(opc):
    idx = 4
    nodeid = ua.NodeId("My Identifier", idx)
    qname = ua.QualifiedName("My Enum", idx)
    await new_enum_with_id(
        opc.opc,
        nodeid,
        qname,
        [
            "my name with hole",
            "toto",
            "tutu",
        ],
    )

    await opc.opc.load_data_type_definitions()

    var = await opc.opc.nodes.objects.add_variable(idx, "my enum", ua.My_Enum.my_name_with_hole)
    val = await var.read_value()
    assert val == 0


async def test_custom_struct_of_struct_with_spaces(opc):
    idx = 6

    nodeid = ua.NodeId("toto.My Identifier", idx)
    qname = ua.QualifiedName("My Sub Struct 1", idx)
    dtype, _encs = await new_struct_with_id(
        opc.opc,
        nodeid,
        qname,
        [
            new_struct_field("My Bool", ua.NodeIds.Boolean),
            new_struct_field("My UInt32", ua.NodeIds.UInt32),
        ],
    )

    await new_struct(
        opc.opc,
        idx,
        "My Mother Struct",
        [
            new_struct_field("My Bool", ua.NodeIds.Boolean),
            new_struct_field("My Sub Struct", dtype.nodeid),
        ],
    )

    await opc.opc.load_data_type_definitions()

    mystruct = ua.My_Mother_Struct()
    mystruct.My_Sub_Struct = ua.My_Sub_Struct_1()
    mystruct.My_Sub_Struct.My_UInt32 = 78
    var = await opc.opc.nodes.objects.add_variable(idx, "my mother struct", mystruct)
    val = await var.read_value()
    assert val.My_Sub_Struct.My_UInt32 == 78


async def test_custom_method_with_struct(opc):
    idx = 4

    data_type, _nodes = await new_struct(
        opc.opc,
        idx,
        "MyStructArg",
        [
            new_struct_field("MyBool", ua.NodeIds.Boolean),
            new_struct_field("MyUInt32", ua.NodeIds.UInt32, array=True),
        ],
    )

    await opc.opc.load_data_type_definitions()

    @uamethod
    def func(parent, mystruct):
        mystruct.MyUInt32.append(100)
        return mystruct

    methodid = await opc.server.nodes.objects.add_method_with_id(
        ua.NodeId("ServerMethodWithStruct", 10),
        ua.QualifiedName("ServerMethodWithStruct", 10),
        func,
        [ua.Argument.scalar(data_type.nodeid)],
        [ua.Argument.scalar(data_type.nodeid)],
    )

    mystruct = ua.MyStructArg()
    mystruct.MyUInt32 = [78, 79]

    assert data_type.nodeid == mystruct.data_type

    [result] = await opc.opc.nodes.objects.call_method(methodid.nodeid, mystruct)

    assert result.MyUInt32 == [78, 79, 100]


async def test_custom_method_with_enum(opc):
    idx = 4
    enum_node = await new_enum(
        opc.opc,
        idx,
        "MyCustEnumForMethod",
        [
            "titi",
            "toto",
        ],
    )

    await opc.opc.load_data_type_definitions()

    @uamethod
    def func(parent, myenum1, myenum2, myenum3):
        assert myenum1 == ua.MyCustEnumForMethod.titi
        return ua.MyCustEnumForMethod.toto

    methodid = await opc.server.nodes.objects.add_method_with_id(
        ua.NodeId("servermethodwithenum", 10),
        ua.QualifiedName("servermethodwithenum", 10),
        func,
        [
            ua.Argument.scalar(enum_node.nodeid),
            ua.Argument.scalar(enum_node.nodeid),
            ua.Argument.scalar(enum_node.nodeid),
        ],
        [ua.Argument.scalar(enum_node.nodeid)],
    )

    result = await opc.opc.nodes.objects.call_method(
        methodid.nodeid,
        ua.MyCustEnumForMethod.titi,
        ua.MyCustEnumForMethod.titi,
        ua.MyCustEnumForMethod.titi,
    )

    assert result == [ua.MyCustEnumForMethod.toto]


async def test_sub_class(opc):
    idx = 4
    struct_with_sub = ua.PublishedDataSetDataType(
        "Test",
        [""],
        ua.DataSetMetaDataType(),
        [],
        ua.PublishedEventsDataType(ua.NodeId(NamespaceIndex=1), [], ua.ContentFilter([])),
    )
    var = await opc.opc.nodes.objects.add_variable(
        idx, "struct with sub", struct_with_sub, datatype=struct_with_sub.data_type
    )
    await var.write_value(struct_with_sub)
    val = await var.read_value()
    assert val == struct_with_sub
    assert val.DataSetSource == struct_with_sub.DataSetSource


async def test_object_meth_args(opc):
    # Test if InputArguments and OutputArguments are create in an instantiated object
    base_otype = opc.opc.get_node(ua.NodeIds.BaseObjectType)
    custom_otype = await base_otype.add_object_type(2, "ObjectWithMethodTestArgs")

    @uamethod
    def func(_parent, value):
        return value * 2

    meth = await custom_otype.add_method_with_id(
        ua.NodeId("ObjectWithMethodTestArgsTest", 2),
        ua.QualifiedName("ObjectWithMethodTestArgsTest", 2),
        func,
        [ua.Argument.scalar(ua.NodeIds.Int64)],
        [ua.Argument.scalar(ua.NodeIds.Int64)],
    )
    await meth.set_modelling_rule(True)
    obj = await opc.opc.nodes.objects.add_object(2, "ObjectWithMethodsArgs", custom_otype.nodeid)
    await obj.get_child_from_string("2:ObjectWithMethodTestArgsTest/0:InputArguments")
    await obj.get_child_from_string("2:ObjectWithMethodTestArgsTest/0:OutputArguments")


async def test_alias(opc):
    """
    Testing renaming buildin datatypes like UInt32, str and test it in a struct
    """
    idx = 4
    parent = opc.opc.get_node(ua.NodeIds.String)
    dt_str = await parent.add_data_type_with_id(ua.NodeId(NamespaceIndex=idx), ua.QualifiedName("MyString"))

    data_type, _ = await new_struct(
        opc.opc,
        idx,
        "MyAliasStruct",
        [
            new_struct_field("MyStringType", dt_str.nodeid),
        ],
    )
    await opc.opc.load_data_type_definitions()
    assert type(ua.MyString()) is ua.String
    var = await opc.opc.nodes.objects.add_variable(idx, "AliasedString", "1234", datatype=dt_str.nodeid)
    val = await var.read_value()
    assert val == "1234"

    v = ua.MyAliasStruct()
    var = await opc.opc.nodes.objects.add_variable(idx, "AliasedStruct", v, datatype=data_type.nodeid)
    val = await var.read_value()
    assert val == v
    v.MyStringType = "1234"
    await var.write_value(v)
    val = await var.read_value()


async def test_custom_struct_with_strange_chars(opc):
    idx = 4

    await new_struct_with_id(
        opc.opc,
        ua.StringNodeId('Toto"æ', 99),
        ua.QualifiedName("Siemens", 99),
        [
            new_struct_field('My"Bool', ua.NodeIds.Boolean),
            new_struct_field("My'UInt32", ua.NodeIds.UInt32, array=True),
            new_struct_field("List", ua.NodeIds.UInt32, array=True),
        ],
    )

    await opc.opc.load_data_type_definitions()
    mystruct = ua.Siemens()
    mystruct.My_UInt32 = [78, 79]
    mystruct.My_Bool = False
    var = await opc.opc.nodes.objects.add_variable(idx, "my_siemens_struct", mystruct, ua.VariantType.ExtensionObject)
    val = await var.read_value()
    assert val.My_UInt32 == [78, 79]


async def test_sql_injection():
    table = "myTable"
    validate_table_name(table)
    table = "my table"
    with pytest.raises(SqlInjectionError) as _:
        validate_table_name(table)
    table = "user;SELECT true"
    with pytest.raises(SqlInjectionError) as _:
        validate_table_name(table)
    table = 'user"'
    with pytest.raises(SqlInjectionError) as _:
        validate_table_name(table)
    table = "user'"
    with pytest.raises(SqlInjectionError) as _:
        validate_table_name(table)


async def test_parse_nodeid_name_contains_multiple_dividers():
    raw_node_name = "ns=9;s=Line1.nsuri=MACHINE.NS;s=MACHINE.NS.State.Running"
    expected_node_id = NodeId(
        Identifier=String("Line1.nsuri=MACHINE.NS;s=MACHINE.NS.State.Running"),
        NamespaceIndex=Int16(9),
        NodeIdType=NodeIdType.String,
    )
    got_node_id = NodeId.from_string(string=raw_node_name)
    assert got_node_id == expected_node_id
