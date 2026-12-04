import asyncio

from asyncua import Server, ua
from asyncua.client.reverse_connect import RCClient, RCServer
from asyncua.server.reverse_connect import ReverseConnectClientEntry, ReverseConnectConfig
from tests.conftest import find_free_port


async def _server_dialing(client_port: int, **config: int) -> Server:
    server = Server()
    await server.init()
    server.set_endpoint(f"opc.tcp://127.0.0.1:{find_free_port()}")
    server.reverse_connect = ReverseConnectConfig(
        clients=[ReverseConnectClientEntry(endpoint_url=f"opc.tcp://127.0.0.1:{client_port}")], **config
    )
    return server


async def test_client_reads_from_server_over_reverse_connection() -> None:
    client_port = find_free_port()
    server = await _server_dialing(client_port)
    async with RCServer("127.0.0.1", client_port) as listener, server:
        async with RCClient(listener, rc_timeout=5) as client:
            assert await client.nodes.server_state.read_value() == ua.ServerState.Running


async def test_reverse_hello_carries_server_uri_and_endpoint() -> None:
    client_port = find_free_port()
    server = await _server_dialing(client_port)
    async with RCServer("127.0.0.1", client_port) as listener, server:
        connection = await asyncio.wait_for(listener.next_rc(), timeout=5)
        connection.close()
    assert connection.server_application_uri == "urn:freeopcua:python:server"
    assert connection.server_endpoint == server.endpoint.geturl()


async def test_server_redials_until_client_listens() -> None:
    client_port = find_free_port()
    server = await _server_dialing(client_port, connect_interval=100, reject_timeout=100)
    async with server:
        await asyncio.sleep(0.3)
        async with RCServer("127.0.0.1", client_port) as listener:
            connection = await asyncio.wait_for(listener.next_rc(), timeout=5)
            connection.close()


async def test_server_redials_after_client_disconnects() -> None:
    client_port = find_free_port()
    server = await _server_dialing(client_port, connect_interval=100)
    async with RCServer("127.0.0.1", client_port) as listener, server:
        for _ in range(2):
            connection = await asyncio.wait_for(listener.next_rc(), timeout=5)
            connection.close()


async def test_disabled_entry_is_not_dialed() -> None:
    client_port = find_free_port()
    server = await _server_dialing(client_port)
    assert server.reverse_connect is not None
    server.reverse_connect.clients[0].enabled = False
    async with RCServer("127.0.0.1", client_port) as listener, server:
        try:
            await asyncio.wait_for(listener.next_rc(), timeout=0.5)
        except TimeoutError:
            return
    raise AssertionError("disabled entry was dialed")


async def test_server_stops_while_waiting_to_redial() -> None:
    server = await _server_dialing(find_free_port(), connect_interval=60_000, reject_timeout=60_000)
    await server.start()
    await asyncio.sleep(0.2)
    await asyncio.wait_for(server.stop(), timeout=3)
