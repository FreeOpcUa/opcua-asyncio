import asyncio
import struct
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from asyncua import Client, Server, ua
from asyncua.client.ua_client import UaClientState, UASocketProtocol
from asyncua.common.connection import TransportLimits
from asyncua.common.methods import uamethod
from asyncua.server.binary_server_asyncio import OPCUAProtocol
from asyncua.ua.uaerrors import BadMaxConnectionsReached, BadSessionNotActivated

from .conftest import find_free_port, port_num

pytestmark = pytest.mark.asyncio


async def test_max_connections_1(opc):
    opc.server.iserver.isession.__class__.max_connections = 1
    port = opc.server.endpoint.port
    if port == port_num:
        # if client we already have one connection
        with pytest.raises(BadMaxConnectionsReached):
            async with Client(f"opc.tcp://127.0.0.1:{port}"):
                pass
    else:
        async with Client(f"opc.tcp://127.0.0.1:{port}"):
            with pytest.raises(BadMaxConnectionsReached):
                async with Client(f"opc.tcp://127.0.0.1:{port}"):
                    pass
    opc.server.iserver.isession.__class__.max_connections = 1000


async def test_dos_server(opc):
    # See issue 1013 a crafted packet triggered dos
    port = opc.server.endpoint.port
    async with Client(f"opc.tcp://127.0.0.1:{port}") as c:
        # craft invalid packet that trigger dos
        message_type, chunk_type, packet_size = [ua.MessageType.SecureOpen, b"E", 0]
        c.uaclient.protocol.transport.write(struct.pack("<3scI", message_type, chunk_type, packet_size))
        # sleep to give the server time to handle the message because we bypass the asyncio
        await asyncio.sleep(1.0)
        with pytest.raises(ConnectionError):
            # now try to read a value to see if server is still alive
            server_time_node = c.get_node(ua.NodeIds.Server_ServerStatus_CurrentTime)
            await server_time_node.read_value()


async def test_safe_disconnect():
    c = Client(url="opc.tcp://example:4840")
    await c.disconnect()
    # second disconnect should be noop
    await c.disconnect()


async def test_client_connection_lost():
    class LostSubHandler:
        def __init__(self) -> None:
            self.status = ua.StatusCodes.Good

        def status_change_notification(self, status: ua.StatusChangeNotification):
            self.status = status.Status

    # Test the disconnect behavoir
    port = find_free_port()
    srv = Server()
    await srv.init()
    srv.set_endpoint(f"opc.tcp://127.0.0.1:{port}")
    await srv.start()
    async with Client(f"opc.tcp://127.0.0.1:{port}", timeout=0.5, watchdog_intervall=1) as cl:
        myhandler = LostSubHandler()
        _ = await cl.create_subscription(1, myhandler)
        await srv.stop()
        await asyncio.sleep(2)
        with pytest.raises(ConnectionError):
            # check if connection is alive
            await cl.check_connection()
        # check if the status_change_notification was triggered
        assert myhandler.status.value == ua.StatusCodes.BadShutdown
        # check if exception is correct rethrown on second call
        with pytest.raises(ConnectionError):
            await cl.check_connection()
        # check if a exception is thrown when a normal function is called
        with pytest.raises(ConnectionError):
            await cl.get_namespace_array()


async def test_client_connection_lost_callback():
    port = find_free_port()
    srv = Server()
    await srv.init()
    srv.set_endpoint(f"opc.tcp://127.0.0.1:{port}")
    await srv.start()

    class Clb:
        def __init__(self):
            self.called = False
            self.ex = None

        async def clb(self, ex):
            self.called = True
            self.ex = ex

    clb = Clb()

    async with Client(f"opc.tcp://127.0.0.1:{port}", timeout=0.5, watchdog_intervall=1) as cl:
        cl.connection_lost_callback = clb.clb
        await srv.stop()
        await asyncio.sleep(2)
        assert clb.called
        assert isinstance(clb.ex, Exception)


async def test_session_watchdog():
    port = find_free_port()
    srv = Server()
    await srv.init()
    srv.iserver.min_session_timeout_ms = 100
    srv.set_endpoint(f"opc.tcp://127.0.0.1:{port}")
    await srv.start()
    client = Client(f"opc.tcp://127.0.0.1:{port}", timeout=0.5, watchdog_intervall=1)
    client.session_timeout = 1000  # 1 second
    await client.connect()
    # Kill the keepalive tasks so the server-side session times out from inactivity.
    if client._renew_channel_task is not None:
        client._renew_channel_task.cancel()
    if client._supervisor_task is not None:
        client._supervisor_task.cancel()
    await asyncio.sleep(3)  # Wait for the watchdog to terminate the session due to inactivity
    with pytest.raises(BadSessionNotActivated):
        server_time_node = client.get_node(ua.NodeIds.Server_ServerStatus_CurrentTime)
        await server_time_node.read_value()
    await client.disconnect()


async def test_method_call_longer_than_watchdog_interval_keeps_the_connection():
    @uamethod
    async def slow(parent: ua.NodeId) -> None:
        await asyncio.sleep(1.5)

    port = find_free_port()
    srv = Server()
    await srv.init()
    srv.set_endpoint(f"opc.tcp://127.0.0.1:{port}")
    method = await srv.nodes.objects.add_method(2, "slow", slow)
    async with srv:
        async with Client(f"opc.tcp://127.0.0.1:{port}", timeout=3, watchdog_intervall=0.3) as client:
            await client.nodes.objects.call_method(method.nodeid)
            await asyncio.sleep(0.5)
            assert client.uaclient.state is UaClientState.CONNECTED
            assert await client.nodes.server_state.read_value() == ua.ServerState.Running


async def test_create_session_server_certificate_is_none_without_cert():
    port = find_free_port()
    srv = Server()
    await srv.init()
    srv.set_endpoint(f"opc.tcp://127.0.0.1:{port}")
    async with srv:
        client = Client(f"opc.tcp://127.0.0.1:{port}")
        await client.connect_socket()
        try:
            await client.send_hello()
            await client.open_secure_channel()
            endpoints = await client.get_endpoints()
            assert endpoints
            assert all(ep.ServerCertificate is None for ep in endpoints)
            result = await client.create_session()
            assert result.ServerCertificate is None
            assert client.security_policy.host_certificate is None
            assert client.security_policy.peer_certificate is None
            await client.activate_session()
            assert await client.nodes.server_state.read_value() == ua.ServerState.Running
        finally:
            await client.disconnect()


async def test_client_closes_connection_on_chunk_larger_than_receive_buffer():
    protocol = UASocketProtocol()
    transport = Mock()
    protocol.connection_made(transport)
    header = struct.pack("<3scII", b"MSG", b"F", 10 * 1024 * 1024, 0)
    protocol.data_received(header + b"\x00" * 16)
    transport.close.assert_called_once()
    assert protocol.receive_buffer is None


class _FakeTransport:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


async def test_server_closes_connection_on_oversized_chunk_header() -> None:
    iserver = SimpleNamespace(max_pending_messages_per_connection=10)
    limits = TransportLimits()
    protocol = OPCUAProtocol(iserver, [], [], [], limits)
    transport = _FakeTransport()
    protocol.transport = transport
    header = struct.pack("<3scII", ua.MessageType.SecureMessage, b"F", limits.max_recv_buffer + 1, 1)
    protocol.data_received(header + b"x" * 100)
    assert transport.closed
    assert protocol.messages.empty()


async def test_server_stops_processing_requests_while_writing_is_paused() -> None:
    protocol = OPCUAProtocol(SimpleNamespace(max_pending_messages_per_connection=10), [], [], [], TransportLimits())
    processed = asyncio.Event()

    async def process_one_msg(header: object, buf: object) -> bool:
        processed.set()
        return False

    protocol._process_one_msg = process_one_msg
    protocol.transport = Mock()
    protocol.pause_writing()
    protocol.transport.pause_reading.assert_called_once()
    protocol.messages.put_nowait(("header", "body"))
    task = asyncio.create_task(protocol._process_received_message_loop())
    for _ in range(10):
        await asyncio.sleep(0)
    assert not processed.is_set()
    protocol.resume_writing()
    protocol.transport.resume_reading.assert_called_once()
    await asyncio.wait_for(task, 5)
    assert processed.is_set()
