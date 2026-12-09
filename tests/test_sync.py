import socket
import tempfile
import threading
from concurrent.futures import Future
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from asyncua import ua, uamethod
from asyncua.client import Client as AsyncClient
from asyncua.client.ua_client import UaClient
from asyncua.server import Server as AsyncServer
from asyncua.sync import (
    Client,
    Server,
    SyncNode,
    SyncRCServer,
    ThreadLoop,
    XmlExporter,
    _to_async,
    _to_sync,
    call_method_full,
    new_enum,
    new_struct,
    new_struct_field,
    sync_async_client_method,
    sync_uaclient_method,
)
from asyncua.ua import ua_binary

from .conftest import find_free_port

port_num = find_free_port()


@uamethod
def divide(parent, x, y):
    return x / y


@pytest.fixture
def tloop():
    with ThreadLoop() as tl:
        tl.loop.set_debug(True)
        yield tl


@pytest.fixture
def server(tloop):
    s = Server(tloop=tloop)
    s.disable_clock(True)
    s.set_endpoint(f"opc.tcp://0.0.0.0:{port_num}/freeopcua/server/")
    uri = "http://examples.freeopcua.github.io"
    ns_idx = s.register_namespace(uri)
    myobj = s.nodes.objects.add_object(ns_idx, "MyObject")
    myobj.add_variable(ns_idx, "MyVariable", 6.7)
    myobj.add_variable(ns_idx, "MySin", 0, ua.VariantType.Float)
    s.nodes.objects.add_method(
        ns_idx,
        "Divide",
        divide,
        [ua.Argument.scalar(ua.NodeIds.Float), ua.Argument.scalar(ua.NodeIds.Float)],
        [ua.Argument.scalar(ua.NodeIds.Float)],
    )
    with s:
        yield s


@pytest.fixture
def client(tloop, server):
    c = Client(f"opc.tcp://admin@localhost:{port_num}/freeopcua/server", tloop=tloop)
    with c:
        yield c


@pytest.fixture
def client_no_tloop(server):
    with Client(f"opc.tcp://admin@localhost:{port_num}/freeopcua/server") as c:
        yield c


@pytest.fixture
def idx(client):
    uri = "http://examples.freeopcua.github.io"
    i = client.get_namespace_index(uri)
    return i


def test_sync_client(client, idx):
    client.load_type_definitions()
    myvar = client.nodes.root.get_descendant(
        ua.RelativePath.from_browse_names(
            [ua.QualifiedName("Objects", 0), ua.QualifiedName("MyObject", idx), ua.QualifiedName("MyVariable", idx)]
        )
    )
    assert myvar.read_value() == 6.7


def test_sync_client_session_id(client: Client) -> None:
    assert client.session_id is not None
    assert client.session_id == client.aio_obj.session_id


def test_sync_client_set_max_concurrent_requests(client):
    client.set_max_concurrent_requests(3)
    assert client.aio_obj.uaclient._max_concurrent_requests == 3


def test_sync_server_set_application_uri(tloop):
    """Sync Server must expose set_application_uri / get_application_uri (GH-1967)."""
    s = Server(tloop=tloop)
    s.disable_clock(True)
    new_uri = "urn:freeopcua:python:server:sync_test_app_uri"
    s.set_application_uri(new_uri)
    assert s.get_application_uri() == new_uri
    # Namespace index 1 holds the application URI.
    namespaces = s.get_namespace_array()
    assert namespaces[1] == new_uri
    s.stop()


def test_sync_uaclient_method(client, idx):
    client.load_type_definitions()
    myvar = client.nodes.root.get_descendant(
        ua.RelativePath.from_browse_names(
            [ua.QualifiedName("Objects", 0), ua.QualifiedName("MyObject", idx), ua.QualifiedName("MyVariable", idx)]
        )
    )
    read_attributes = sync_uaclient_method(UaClient.read_attributes)(client)
    results = read_attributes([myvar.nodeid], attr=ua.AttributeIds.Value)
    assert len(results) == 1
    assert results[0].Value.Value == 6.7


def test_sync_async_client_method(client, idx):
    client.load_type_definitions()
    myvar = client.nodes.root.get_descendant(
        ua.RelativePath.from_browse_names(
            [ua.QualifiedName("Objects", 0), ua.QualifiedName("MyObject", idx), ua.QualifiedName("MyVariable", idx)]
        )
    )
    read_attributes = sync_async_client_method(AsyncClient.read_attributes)(client)
    results = read_attributes([myvar], attr=ua.AttributeIds.Value)
    assert len(results) == 1
    assert results[0].Value.Value == 6.7


def test_sync_client_get_node(client, idx):
    node = client.get_node(ua.NodeIds.ObjectsFolder)
    assert node == client.nodes.objects
    nodes = node.get_children()
    assert len(nodes) > 2
    assert client.nodes.server in nodes
    assert isinstance(nodes[0], SyncNode)

    results = node.get_children_by_path(
        [ua.RelativePath.from_browse_names([ua.QualifiedName("MyObject", idx), ua.QualifiedName("MyVariable", idx)])]
    )
    assert len(results) == 1
    vars = results[0]
    assert len(vars) == 1
    assert vars[0].read_value() == 6.7


def test_sync_delete_nodes(client):
    obj = client.nodes.objects
    var = obj.add_variable(2, "VarToDelete", 9.1)
    childs = obj.get_children()
    assert var in childs
    result = client.delete_nodes([var])
    assert isinstance(result, tuple)
    nodes, statuses = result
    assert len(nodes) == len(statuses) == 1
    assert isinstance(nodes[0], SyncNode)
    assert nodes[0] == var
    assert statuses[0].is_good()


async def test_sync_import_xml(client):
    nodes = client.import_xml("tests/custom_struct.xml")
    assert all([isinstance(node, ua.NodeId) for node in nodes])


def test_sync_read_attributes(client: Client, idx):
    client.load_type_definitions()
    myvar = client.nodes.root.get_descendant(
        ua.RelativePath.from_browse_names(
            [ua.QualifiedName("Objects", 0), ua.QualifiedName("MyObject", idx), ua.QualifiedName("MyVariable", idx)]
        )
    )
    assert isinstance(myvar, SyncNode)
    results = client.read_attributes([myvar], attr=ua.AttributeIds.Value)
    assert len(results) == 1
    assert results[0].Value.Value == 6.7


def test_sync_read_values(client: Client, idx):
    client.load_type_definitions()
    myvar = client.nodes.root.get_descendant(
        ua.RelativePath.from_browse_names(
            [ua.QualifiedName("Objects", 0), ua.QualifiedName("MyObject", idx), ua.QualifiedName("MyVariable", idx)]
        )
    )
    assert isinstance(myvar, SyncNode)
    results = client.read_values([myvar])
    assert len(results) == 1
    assert results[0] == 6.7


def test_sync_write_values(client: Client):
    myvar = client.nodes.objects.add_variable(3, "a", 1)
    myvar.set_writable()
    assert isinstance(myvar, SyncNode)
    client.write_values([myvar], [4])
    assert myvar.read_value() == 4
    rets = client.try_write_values([myvar], [5])
    assert rets == [ua.StatusCode(value=ua.StatusCodes.Good)]
    assert myvar.read_value() == 5
    client.write_data_values([myvar], [ua.DataValue(ua.Variant.int64(6))])
    assert myvar.read_value() == 6
    assert client.try_write_data_values([myvar], [ua.DataValue(ua.Variant.int64(7))]) == [ua.StatusCode.Good]


def test_sync_client_browse_nodes(client: Client, idx):
    nodes = [
        client.get_node_from_string("ns=0;i=2267"),
        client.get_node_from_string("ns=0;i=2259"),
    ]
    results = client.browse_nodes(nodes)
    assert len(results) == 2
    assert isinstance(results, list)
    assert isinstance(results[0], tuple)
    assert results[0][0] == nodes[0]
    assert results[1][0] == nodes[1]
    assert isinstance(results[0][0], SyncNode)
    assert isinstance(results[1][0], SyncNode)
    assert isinstance(results[0][1], ua.BrowseResult)
    assert isinstance(results[1][1], ua.BrowseResult)


def test_sync_server_get_node(server, idx):
    node = server.get_node(ua.NodeIds.ObjectsFolder)
    assert node == server.nodes.objects
    nodes = node.get_children()
    assert len(nodes) > 2
    assert server.nodes.server in nodes
    assert isinstance(nodes[0], SyncNode)

    results = node.get_children_by_path(
        [ua.RelativePath.from_browse_names([ua.QualifiedName("MyObject", idx), ua.QualifiedName("MyVariable", idx)])]
    )
    assert len(results) == 1
    vars = results[0]
    assert len(vars) == 1
    assert vars[0].read_value() == 6.7


def test_sync_server_get_node_from_string(server):
    assert server.get_node_from_string("i=85") == server.nodes.objects


async def test_sync_server_creating_shelf_files_works(tloop: ThreadLoop, tmp_path: Path) -> None:
    shelf_file_path: Path = tmp_path / "shelf_file"

    Server(tloop=tloop, shelf_file=shelf_file_path)


class MySubHandler:
    def __init__(self):
        self.future: Future[Any] = Future()

    def reset(self):
        self.future = Future()

    def datachange_notification(self, node, val, data):
        self.future.set_result((node, val))

    def event_notification(self, event):
        self.future.set_result(event)


def test_sync_tloop_sub(client_no_tloop):
    test_sync_sub(client_no_tloop)


def test_sync_sub(client):
    myhandler = MySubHandler()
    sub = client.create_subscription(1, myhandler)
    var = client.nodes.objects.add_variable(3, "SubVar", 0.1)
    sub.subscribe_data_change(var)
    n, v = myhandler.future.result()
    assert v == 0.1
    assert n == var
    myhandler.reset()
    var.write_value(0.123)
    n, v = myhandler.future.result()
    assert v == 0.123
    sub.delete()


def test_sync_sub_modify_monitored_item(client: Client) -> None:
    myhandler = MySubHandler()
    sub = client.create_subscription(1, myhandler)
    var = client.nodes.objects.add_variable(3, "SubVarModify", 0.1)
    handle = sub.subscribe_data_change(var, queuesize=1)
    myhandler.future.result()
    result = sub.modify_monitored_item(handle, 100, new_queuesize=5)
    assert result.StatusCode.is_good()
    assert result.RevisedSamplingInterval == 100
    assert result.RevisedQueueSize == 5
    sub.delete()


def test_sync_sub_deadband_and_modes(client: Client) -> None:
    myhandler = MySubHandler()
    sub = client.create_subscription(1, myhandler)
    var = client.nodes.objects.add_variable(3, "SubVarDeadband", 1.0)
    handle = sub.deadband_monitor(var, 10.0)
    assert isinstance(handle, int)
    myhandler.future.result()
    assert all(status.is_good() for status in sub.set_monitoring_mode(ua.MonitoringMode.Disabled))
    assert all(status.is_good() for status in sub.set_monitoring_mode(ua.MonitoringMode.Reporting))
    assert all(status.is_good() for status in sub.set_publishing_mode(False))
    assert all(status.is_good() for status in sub.set_publishing_mode(True))
    sub.delete()


def test_sync_sub_alarms_and_conditions(client: Client) -> None:
    myhandler = MySubHandler()
    sub = client.create_subscription(1, myhandler)
    handle = sub.subscribe_alarms_and_conditions(client.nodes.server.nodeid)
    assert isinstance(handle, int)
    sub.delete()


def test_sync_meth(client, idx):
    divide = client.nodes.objects.get_child(ua.QualifiedName("Divide", idx))
    res = client.nodes.objects.call_method(divide.nodeid, 4, 2)
    assert res == [2]
    with pytest.raises(ua.UaError):
        client.nodes.objects.call_method(divide.nodeid, 4, 0)


def test_sync_client_no_tl(client_no_tloop, idx):
    test_sync_meth(client_no_tloop, idx)


def test_sync_call_meth(client, idx):
    method = client.nodes.objects.get_child(ua.QualifiedName("Divide", idx))
    res = call_method_full(client.tloop, client.nodes.objects, method.nodeid, 4, 2)
    assert res.OutputArguments[0] == 2


def test_sync_xml_export(server):
    exp = XmlExporter(server)
    exp.build_etree([server.nodes.objects])
    with tempfile.TemporaryDirectory() as tmpdir:
        exp.write_xml(Path(tmpdir) / "toto_test_export.xml")


def test_create_enum_sync(server):
    idx = 4
    new_enum(
        server,
        idx,
        "MyCustEnum",
        [
            "titi",
            "toto",
            "tutu",
        ],
    )

    server.load_data_type_definitions()

    var = server.nodes.objects.add_variable(idx, "my_enum", ua.MyCustEnum.toto)
    val = var.read_value()
    assert val == 1


def test_create_enum_sync_client(client):
    idx = 4
    new_enum(
        client,
        idx,
        "MyCustEnum2",
        [
            "titi",
            "toto",
            "tutu",
        ],
    )

    client.load_data_type_definitions()

    var = client.nodes.objects.add_variable(idx, "my_enum", ua.MyCustEnum2.toto)
    val = var.read_value()
    assert val == 1


def test_create_struct_sync(server):
    idx = 4

    new_struct(
        server,
        idx,
        "MyMyStruct",
        [
            new_struct_field("MyBool", ua.NodeIds.Boolean),
            new_struct_field("MyUInt32", ua.NodeIds.UInt32, array=True),
        ],
    )

    server.load_data_type_definitions()
    mystruct = ua.MyMyStruct()
    mystruct.MyUInt32 = [78, 79]
    var = server.nodes.objects.add_variable(idx, "my_struct", mystruct)
    val = var.read_value()
    assert val.MyUInt32 == [78, 79]


def test_create_struct_sync_client(client):
    idx = 4

    new_struct(
        client,
        idx,
        "MyMyStruct",
        [
            new_struct_field("MyBool", ua.NodeIds.Boolean),
            new_struct_field("MyUInt32", ua.NodeIds.UInt32, array=True),
        ],
    )

    client.load_data_type_definitions()
    mystruct = ua.MyMyStruct()
    mystruct.MyUInt32 = [78, 79]
    var = client.nodes.objects.add_variable(idx, "my_struct", mystruct)
    val = var.read_value()
    assert val.MyUInt32 == [78, 79]


def alive_thread_loops():
    return {t for t in threading.enumerate() if isinstance(t, ThreadLoop) and t.is_alive()}


def test_sync_server_init_failure_stops_own_tloop(monkeypatch):
    async def failing_init(self, shelf_file=None):
        raise RuntimeError("init failed")

    monkeypatch.setattr(AsyncServer, "init", failing_init)
    before = alive_thread_loops()
    with pytest.raises(RuntimeError, match="init failed"):
        Server()
    assert alive_thread_loops() == before


def test_sync_server_stop_failure_stops_own_tloop(monkeypatch):
    s = Server()

    async def failing_stop():
        raise RuntimeError("stop failed")

    monkeypatch.setattr(s.aio_obj, "stop", failing_stop)
    with pytest.raises(RuntimeError, match="stop failed"):
        s.stop()
    assert not s.tloop.is_alive()


def test_sync_client_init_failure_stops_own_tloop(monkeypatch):
    def failing_init(self, *args, **kwargs):
        raise ValueError("bad url")

    monkeypatch.setattr(AsyncClient, "__init__", failing_init)
    before = alive_thread_loops()
    with pytest.raises(ValueError, match="bad url"):
        Client("opc.tcp://localhost:4840")
    assert alive_thread_loops() == before


def test_sync_rc_server_create_client_same_tloop():
    with SyncRCServer("127.0.0.1", find_free_port()) as srv:
        rc_client = srv.create_client(rc_timeout=5.0)
        assert rc_client.tloop is srv.tloop


def test_sync_rc_server_create_client_delivers_connection():
    port = find_free_port()
    with SyncRCServer("127.0.0.1", port) as srv:
        srv.create_client(rc_timeout=5.0)

        def fake_reverse_client():
            with closing(socket.create_connection(("127.0.0.1", port), timeout=5)) as s:
                rh = ua.ReverseHello(ServerUri="urn:test:server", EndpointUrl="opc.tcp://127.0.0.1:4840")
                s.sendall(ua_binary.uatcp_to_binary(ua.MessageType.ReverseHello, rh))

        t = threading.Thread(target=fake_reverse_client)
        t.start()
        try:
            rc = srv.next_rc()
            assert rc.server_application_uri == "urn:test:server"
            assert rc.server_endpoint == "opc.tcp://127.0.0.1:4840"
        finally:
            t.join()


def test_sync_argument_and_result_conversion(server):
    node = server.nodes.objects
    primitives = [1, 2.5, "a", None, True, b"x"]

    args, kwargs = _to_async((primitives, (1, 2), [node, 3], [[node], (4,)], (node,)), {"nodes": [node], "n": node})
    assert args == [primitives, (1, 2), [node.aio_obj, 3], [[node.aio_obj], (4,)], (node.aio_obj,)]
    assert args[0] is not primitives
    assert kwargs == {"nodes": [node.aio_obj], "n": node.aio_obj}

    assert _to_sync(server.tloop, (1, 2)) == (1, 2)
    assert _to_sync(server.tloop, primitives) is not primitives
    mixed = _to_sync(server.tloop, [node.aio_obj, 5, [node.aio_obj]])
    assert mixed == [node, 5, [node]]
    assert isinstance(mixed[0], SyncNode) and isinstance(mixed[2][0], SyncNode)
    pair = _to_sync(server.tloop, ([node.aio_obj], [ua.StatusCode()]))
    assert isinstance(pair, tuple)
    assert pair[0] == [node]
