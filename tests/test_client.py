import logging

import pytest

from asyncua import Client, Node, ua

_logger = logging.getLogger(__name__)
pytestmark = pytest.mark.asyncio


async def test_service_fault(server, admin_client):
    request = ua.ReadRequest()
    request.TypeId = ua.FourByteNodeId(999)  # bad type!
    with pytest.raises(ua.UaStatusCodeError):
        await admin_client.uaclient.protocol.send_request(request)


async def test_objects_anonymous(server, client):
    objects = client.nodes.objects
    with pytest.raises(ua.UaStatusCodeError):
        await objects.write_attribute(ua.AttributeIds.WriteMask, ua.DataValue.from_python(999))
    with pytest.raises(ua.UaStatusCodeError):
        await objects.add_folder(3, "MyFolder")


async def test_folder_anonymous(server, admin_client, client):
    objects = admin_client.nodes.objects
    f = await objects.add_folder(3, "MyFolderRO")
    f_ro = client.get_node(f.nodeid)
    assert f == f_ro
    with pytest.raises(ua.UaStatusCodeError):
        await f_ro.add_folder(3, "MyFolder2")
    await server.delete_nodes([f, f_ro])


async def test_variable_anonymous(server, admin_client, client):
    objects = admin_client.nodes.objects
    v = await objects.add_variable(3, "MyROVariable", 6)
    await v.write_value(4)  # this should work
    v_ro = client.get_node(v.nodeid)
    with pytest.raises(ua.UaStatusCodeError):
        await v_ro.write_value(2)
    assert await v_ro.read_value() == 4
    await v.set_writable(True)
    await v_ro.write_value(2)  # now it should work
    assert await v_ro.read_value() == 2
    await v.set_writable(False)
    with pytest.raises(ua.UaStatusCodeError):
        await v_ro.write_value(9)
    assert await v_ro.read_value() == 2


async def test_session_id(server) -> None:
    client = Client(f"opc.tcp://127.0.0.1:{server.endpoint.port}")
    assert client.session_id is None
    async with client:
        assert isinstance(client.session_id, ua.NodeId)
        assert not client.session_id.is_null()
        assert client.session_id == client.uaclient.session.session_id
    assert client.session_id is None


async def test_context_manager(server):
    """Context manager calls connect() and disconnect()"""
    state = [0]

    async def increment_state(*args, **kwargs):
        state[0] += 1

    # create client and replace instance methods with dummy methods
    client = Client("opc.tcp://dummy_address:10000")
    client.connect = increment_state.__get__(client)
    client.disconnect = increment_state.__get__(client)

    assert state[0] == 0
    async with client:
        # test if client connected
        assert state[0] == 1
    # test if client disconnected
    assert state[0] == 2


async def test_enumstrings_getvalue(server, client):
    """
    The real exception is server side, but is detected by using a client.
    All due the server trace is also visible on the console.
    The client only 'sees' an TimeoutError
    """
    nenumstrings = client.get_node(ua.NodeIds.AxisScaleEnumeration_EnumStrings)
    await nenumstrings.read_value()


async def test_custom_enum_struct(server, client):
    await client.load_type_definitions()
    ns = await client.get_namespace_index("http://yourorganisation.org/struct_enum_example/")
    myvar = client.get_node(ua.NodeId(6009, ns))
    val = await myvar.read_value()
    assert 242 == val.IntVal1
    assert ua.ExampleEnum.EnumVal2 == val.EnumVal


async def test_read_values_gives_an_error_object_for_a_failed_read(server, client):
    folder = await server.nodes.objects.add_folder(3, "Read_values_error_test")
    value = await folder.add_variable(3, "value", 1)
    null = await folder.add_variable(3, "null", None)
    unknown = client.get_node(ua.NodeId.string("does-not-exist", 3))

    vals = await client.read_values([value, unknown, null])

    assert vals[0] == 1
    assert isinstance(vals[1], ua.uaerrors.BadNodeIdUnknown)
    assert vals[2] is None
    await server.delete_nodes([folder], recursive=True)


async def test_multiple_read_and_write_value(server, client):
    f = await server.nodes.objects.add_folder(3, "Multiple_read_write_test")
    v1 = await f.add_variable(3, "a", 1)
    await v1.set_writable()
    v2 = await f.add_variable(3, "b", 2)
    await v2.set_writable()
    v3 = await f.add_variable(3, "c", 3)
    await v3.set_writable()
    v_ro = await f.add_variable(3, "ro", 3)

    vals = await client.read_values([v1, v2, v3])
    assert vals == [1, 2, 3]
    await client.write_values([v1, v2, v3], [4, 5, 6])
    vals = await client.read_values([v1, v2, v3])
    assert vals == [4, 5, 6]
    with pytest.raises(ua.uaerrors.BadNotWritable):
        await client.write_values([v1, v2, v_ro], [4, 5, 6])
    rets = await client.try_write_values([v1, v2, v_ro], [4, 5, 6])
    assert rets == [
        ua.StatusCode(value=ua.StatusCodes.Good),
        ua.StatusCode.Good,
        ua.StatusCode.BadNotWritable,
    ]


async def test_write_data_values_keeps_the_variant_type(server, client):
    folder = await server.nodes.objects.add_folder(3, "Write_data_values_test")
    int16 = await folder.add_variable(3, "int16", 1, ua.VariantType.Int16)
    await int16.set_writable()
    with pytest.raises(ua.uaerrors.BadTypeMismatch):
        await client.write_values([int16], [4])
    await client.write_data_values([client.get_node(int16.nodeid)], [ua.DataValue(ua.Variant.int16(4))])
    assert await int16.read_value() == 4
    await server.delete_nodes([folder], recursive=True)


async def test_try_write_data_values_returns_a_status_per_item(server, client):
    folder = await server.nodes.objects.add_folder(3, "Try_write_data_values_test")
    writable = await folder.add_variable(3, "writable", 1, ua.VariantType.Int16)
    await writable.set_writable()
    read_only = await folder.add_variable(3, "read_only", 1, ua.VariantType.Int16)
    dvs = [ua.DataValue(ua.Variant.int16(7)), ua.DataValue(ua.Variant.int16(8))]

    with pytest.raises(ua.uaerrors.BadNotWritable):
        await client.write_data_values([writable, read_only], dvs)
    results = await client.try_write_data_values([writable, read_only], dvs)

    assert results == [ua.StatusCode.Good, ua.StatusCode.BadNotWritable]
    assert await writable.read_value() == 7
    await server.delete_nodes([folder], recursive=True)


async def test_read_value_respects_the_access_levels(server, client):
    f = await server.nodes.objects.add_folder(3, "read_value_respects_the_access_levels")
    write_only = await f.add_variable(3, "write_only", 1)
    await write_only.write_attribute(
        ua.AttributeIds.AccessLevel, ua.DataValue(ua.Variant(ua.AccessLevel.CurrentWrite.mask, ua.VariantType.Byte))
    )
    user_denied = await f.add_variable(3, "user_denied", 2)
    await user_denied.write_attribute(ua.AttributeIds.UserAccessLevel, ua.DataValue(ua.Variant(0, ua.VariantType.Byte)))

    with pytest.raises(ua.uaerrors.BadNotReadable):
        await client.get_node(write_only.nodeid).read_value()
    with pytest.raises(ua.uaerrors.BadUserAccessDenied):
        await client.get_node(user_denied.nodeid).read_value()
    assert await client.get_node(user_denied.nodeid).read_display_name() == ua.LocalizedText("user_denied")
    assert await user_denied.read_value() == 2
    with pytest.raises(ua.uaerrors.BadAttributeIdInvalid):
        await client.get_node(f.nodeid).read_value()


async def test_monitored_item_respects_the_access_levels(server, client):
    f = await server.nodes.objects.add_folder(3, "monitored_item_respects_the_access_levels")
    write_only = await f.add_variable(3, "write_only", 1)
    await write_only.write_attribute(
        ua.AttributeIds.AccessLevel, ua.DataValue(ua.Variant(ua.AccessLevel.CurrentWrite.mask, ua.VariantType.Byte))
    )
    user_denied = await f.add_variable(3, "user_denied", 2)
    await user_denied.write_attribute(ua.AttributeIds.UserAccessLevel, ua.DataValue(ua.Variant(0, ua.VariantType.Byte)))
    readable = await f.add_variable(3, "readable", 3)

    sub = await client.create_subscription(50, None)
    with pytest.raises(ua.uaerrors.BadNotReadable):
        await sub.subscribe_data_change(client.get_node(write_only.nodeid))
    with pytest.raises(ua.uaerrors.BadUserAccessDenied):
        await sub.subscribe_data_change(client.get_node(user_denied.nodeid))
    await sub.subscribe_data_change(client.get_node(readable.nodeid))
    await sub.delete()
    internal_sub = await server.create_subscription(50, None)
    await internal_sub.subscribe_data_change(write_only)
    await internal_sub.delete()


@pytest.mark.parametrize(
    ("datatype", "initial", "accepted", "refused"),
    [
        (
            ua.ObjectIds.BaseDataType,
            ua.Variant.int64(1),
            [ua.Variant.double(2.5), ua.Variant.string("text"), ua.Variant.boolean(True)],
            [],
        ),
        (
            ua.ObjectIds.Number,
            ua.Variant.int64(1),
            [ua.Variant.double(2.5), ua.Variant.uint16(3)],
            [ua.Variant.string("text")],
        ),
        (
            ua.ObjectIds.Integer,
            ua.Variant.int64(1),
            [ua.Variant.int16(3)],
            [ua.Variant.double(2.5), ua.Variant.uint16(3)],
        ),
        (ua.ObjectIds.UInteger, ua.Variant.uint32(1), [ua.Variant.byte(3)], [ua.Variant.int64(3)]),
    ],
)
async def test_write_value_to_abstract_data_type_variable(server, client, datatype, initial, accepted, refused):
    f = await server.nodes.objects.add_folder(3, f"write_abstract_{datatype}")
    var = await f.add_variable_with_id(
        ua.NodeId(NamespaceIndex=3), ua.QualifiedName("var", 3), initial, datatype=ua.NodeId(datatype)
    )
    await var.set_writable()
    client_var = client.get_node(var.nodeid)
    for value in accepted:
        await client_var.write_data_value(ua.DataValue(value))
    for value in refused:
        with pytest.raises(ua.uaerrors.BadTypeMismatch):
            await client_var.write_data_value(ua.DataValue(value))


SCALAR = ua.Variant("a", ua.VariantType.String)
ARRAY = ua.Variant(["a", "b"], ua.VariantType.String)
MATRIX = ua.Variant([["a", "b"], ["c", "d"]], ua.VariantType.String)


@pytest.mark.parametrize(
    "value_rank, accepted, refused",
    [
        (ua.ValueRank.Scalar, [SCALAR], [ARRAY, MATRIX]),
        (ua.ValueRank.OneDimension, [ARRAY], [SCALAR, MATRIX]),
        (ua.ValueRank.OneOrMoreDimensions, [ARRAY, MATRIX], [SCALAR]),
        (ua.ValueRank.TwoDimensions, [MATRIX], [SCALAR, ARRAY]),
        (ua.ValueRank.Any, [SCALAR, ARRAY, MATRIX], []),
        (ua.ValueRank.ScalarOrOneDimension, [SCALAR, ARRAY], [MATRIX]),
    ],
)
async def test_write_value_checks_value_rank(server, client, value_rank, accepted, refused):
    f = await server.nodes.objects.add_folder(3, f"write_value_rank_{value_rank}")
    var = await f.add_variable(3, "var", ["a", "b"])
    await var.write_value_rank(value_rank)
    await var.set_writable()
    client_var = client.get_node(var.nodeid)
    for value in accepted:
        await client_var.write_data_value(ua.DataValue(value))
    for value in refused:
        with pytest.raises(ua.uaerrors.BadTypeMismatch):
            await client_var.write_data_value(ua.DataValue(value))


async def _one_dimension_variable(server, name):
    f = await server.nodes.objects.add_folder(3, name)
    var = await f.add_variable(3, "var", ["a", "b"])
    await var.write_value_rank(ua.ValueRank.OneDimension)
    await var.set_writable()
    return var


async def test_server_node_write_value_checks_value_rank(server):
    var = await _one_dimension_variable(server, "write_value_rank_server_node")
    with pytest.raises(ua.uaerrors.BadTypeMismatch):
        await var.write_value("a")


async def test_write_attribute_value_skips_value_rank_check(server):
    var = await _one_dimension_variable(server, "write_value_rank_write_attribute_value")
    await server.write_attribute_value(var.nodeid, ua.DataValue(SCALAR))
    assert await var.read_value() == "a"


async def test_write_null_value_ignores_value_rank(server, client):
    var = await _one_dimension_variable(server, "write_value_rank_null")
    await client.get_node(var.nodeid).write_data_value(ua.DataValue(ua.Variant(None, ua.VariantType.String)))
    assert await var.read_value() is None


async def test_write_value_with_wrong_value_rank_is_accepted_when_disabled(server, client):
    var = await _one_dimension_variable(server, "write_value_rank_disabled")
    server.set_enforce_value_rank(False)
    try:
        await client.get_node(var.nodeid).write_data_value(ua.DataValue(SCALAR))
    finally:
        server.set_enforce_value_rank(True)
    assert await var.read_value() == "a"


async def test_read_and_write_status_check(server, client):
    f = await server.nodes.objects.add_folder(3, "read_and_write_status_check")
    v1 = await f.add_variable(3, "a", 1)
    await v1.set_writable()

    testValue = 1
    testStatusCode = ua.StatusCode.Bad

    # set value StatusCode to Bad
    variant = ua.Variant.int64(testValue)
    dataValue = ua.DataValue(variant, StatusCode=testStatusCode)
    await v1.write_data_value(dataValue)

    # check that reading the value generates an error
    # with raise_on_bad_status set to True as default
    with pytest.raises(ua.UaStatusCodeError):
        val = await v1.read_data_value()

    # check that reading the value does not generate an error
    # with raise_on_bad_status set to False
    val = await v1.read_data_value(False)
    assert val.Value.Value is None, "Value should be Null if StatusCode is Bad"
    assert val.StatusCode == testStatusCode, (
        "StatusCode expected " + str(val.StatusCode) + ", but instead got " + str(testStatusCode)
    )

    # check that reading the value generates an error
    # with raise_on_bad_status set to True
    with pytest.raises(ua.UaStatusCodeError):
        val = await v1.read_data_value(True)


async def test_browse_nodes(server, client):
    nodes = [
        client.get_node_from_string("ns=0;i=2267"),
        client.get_node_from_string("ns=0;i=2259"),
    ]
    results = await client.browse_nodes(nodes)
    assert len(results) == 2
    assert isinstance(results, list)
    assert results[0][0] == nodes[0]
    assert results[1][0] == nodes[1]
    assert isinstance(results[0][0], Node)
    assert isinstance(results[1][0], Node)
    assert isinstance(results[0][1], ua.BrowseResult)
    assert isinstance(results[1][1], ua.BrowseResult)


async def test_translate_browsepaths(server, client: Client):
    server_node = await client.nodes.objects.get_child_from_string("0:Server")

    relative_paths = [
        ua.RelativePath.from_string("/0:ServiceLevel"),
        ua.RelativePath.from_string("/0:ServerStatus/0:State"),
    ]
    results = await client.translate_browsepaths(server_node.nodeid, relative_paths)
    assert len(results) == 2
    assert isinstance(results, list)
    assert results[0].StatusCode.value == ua.StatusCodes.Good
    assert results[0].Targets[0].TargetId == ua.NodeId.from_string("ns=0;i=2267")
    assert results[1].StatusCode.value == ua.StatusCodes.Good
    assert results[1].Targets[0].TargetId == ua.NodeId.from_string("ns=0;i=2259")
    for result in results:
        assert isinstance(result, ua.BrowsePathResult)

    results2 = await client.translate_browsepaths(server_node.nodeid, [ua.RelativePath.from_string("/0:UnknownPath")])
    assert len(results2) == 1
    assert isinstance(results2, list)
    assert results2[0].StatusCode.value == ua.StatusCodes.BadNoMatch
    assert len(results2[0].Targets) == 0


@pytest.mark.parametrize("method", ["register_nodes", "unregister_nodes", "browse_nodes", "delete_nodes"])
async def test_node_batch_methods_reject_a_generator(server, client, method):
    with pytest.raises(TypeError, match="list or tuple"):
        await getattr(client, method)(node for node in [client.nodes.server])


async def test_translate_browsepaths_rejects_2x_arguments(server, client):
    with pytest.raises(TypeError, match="RelativePath"):
        await client.translate_browsepaths(ua.NodeIds.Server, ["/0:ServiceLevel"])
    with pytest.raises(TypeError, match="from_string"):
        await client.translate_browsepaths(client.nodes.server, [ua.RelativePath.from_string("/0:ServiceLevel")])


async def test_translate_browsepaths_empty_relative_path(server, client: Client):
    server_node = await client.nodes.objects.get_child_from_string("0:Server")
    empty = ua.RelativePath(Elements=[])
    results = await client.translate_browsepaths(
        server_node.nodeid, [empty, ua.RelativePath.from_string("/0:ServiceLevel")]
    )
    assert len(results) == 2
    assert results[0].StatusCode.value == ua.StatusCodes.BadNothingToDo
    assert results[1].StatusCode.value == ua.StatusCodes.Good


async def test_translate_browsepaths_returns_all_matches(server, client: Client):
    folder = await server.nodes.objects.add_folder(2, "MyBNameFolder")
    o = await folder.add_object(2, "MyBName")
    v = await o.add_variable(2, "MyBNameTarget", 2.0)
    o2 = await folder.add_object(2, "MyBName")
    v2 = await o2.add_variable(2, "MyBNameTarget", 2.0)
    paths = [
        ua.RelativePath.from_string("2:MyBNameFolder/2:MyBName/2:MyBNameTarget"),
        ua.RelativePath.from_string("2:MyBNameFolder/2:Unknown"),
    ]
    found, unknown = await client.translate_browsepaths(ua.NodeId(ua.ObjectIds.ObjectsFolder), paths)
    assert found.StatusCode.is_good()
    assert [target.TargetId for target in found.Targets] == [v.nodeid, v2.nodeid]
    assert unknown.StatusCode.value == ua.StatusCodes.BadNoMatch
    await server.delete_nodes([folder, o, o2, v, v2])


@pytest.mark.parametrize("missing", [None, ""])
async def test_translate_browsepaths_rejects_missing_target_names(server, client, missing):
    paths = [
        ua.RelativePath.from_browse_names([ua.QualifiedName(name) for name in names])
        for names in ([missing], ["Server", missing], [missing, "ServerStatus"])
    ]
    results = await client.translate_browsepaths(ua.NodeId(ua.ObjectIds.ObjectsFolder), paths)
    assert [result.StatusCode.value for result in results] == [ua.StatusCodes.BadBrowseNameInvalid] * 3


async def test_strip_credentials_in_url():
    """Check that the credentials are correctly stripped in the server url"""

    client = Client("opc.tcp://user:password@dummy_address:10000")
    assert client.server_url.netloc == "dummy_address:10000"

    client = Client("opc.tcp://user:password@dummy_address:10000")
    client.strip_url_credentials = False
    assert client.server_url.netloc == "user:password@dummy_address:10000"


async def test_revised_session_timeout_warning_names_the_requested_session_timeout(server, client, caplog):
    clt = Client(client.server_url.geturl())
    clt.session_timeout = 1
    caplog.set_level(logging.WARNING, logger="asyncua.client.client")

    async with clt:
        pass

    assert "Requested session timeout to be 1ms, got 5000ms instead" in caplog.text


class PagingBrowseClient:
    def __init__(self) -> None:
        self.pages = {b"1": (["b"], b"2"), b"2": (["c"], None)}

    @staticmethod
    def _result(names: list[str], continuation_point: bytes | None) -> ua.BrowseResult:
        references = [ua.ReferenceDescription(BrowseName=ua.QualifiedName(name)) for name in names]
        return ua.BrowseResult(ContinuationPoint=continuation_point, References=references)

    async def browse(self, parameters: ua.BrowseParameters) -> list[ua.BrowseResult]:
        return [self._result(["a"], b"1")]

    async def browse_next(self, parameters: ua.BrowseNextParameters) -> list[ua.BrowseResult]:
        return [self._result(*self.pages[parameters.ContinuationPoints[0]])]


async def test_browse_nodes_follows_continuation_points():
    clt = Client("opc.tcp://127.0.0.1:1")
    clt.uaclient = PagingBrowseClient()

    [(_, result)] = await clt.browse_nodes([clt.nodes.objects])

    assert [ref.BrowseName.Name for ref in result.References] == ["a", "b", "c"]
