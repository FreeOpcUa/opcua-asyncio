import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest

from asyncua import Server, ua
from asyncua.server.history_sql import HistorySQLite

from .conftest import find_free_port


@pytest.fixture
async def sqlite_server() -> AsyncIterator[Server]:
    srv = Server()
    await srv.init()
    srv.set_endpoint(f"opc.tcp://127.0.0.1:{find_free_port()}")
    history = HistorySQLite(":memory:")
    await history.init()
    srv.iserver.history_manager.set_storage(history)
    async with srv:
        yield srv


async def test_events_older_than_the_period_are_deleted(sqlite_server: Server) -> None:
    server_node = sqlite_server.get_node(ua.NodeIds.Server)
    await server_node.add_reference(ua.NodeIds.BaseEventType, ua.NodeIds.GeneratesEvent)
    await sqlite_server.historize_node_event(server_node, period=timedelta(seconds=1))
    gen = await sqlite_server.get_event_generator()

    gen.event.Severity = 1
    await gen.trigger(message="old")
    await asyncio.sleep(1.5)
    gen.event.Severity = 2
    await gen.trigger(message="new")
    await asyncio.sleep(0.5)

    end = datetime.now(UTC) + timedelta(days=1)
    events = await server_node.read_event_history(datetime.now(UTC) - timedelta(days=1), end, 0)
    assert [getattr(e, "Severity") for e in events] == [2]


async def test_event_with_whole_second_time_is_read_back(sqlite_server: Server) -> None:
    server_node = sqlite_server.get_node(ua.NodeIds.Server)
    await server_node.add_reference(ua.NodeIds.BaseEventType, ua.NodeIds.GeneratesEvent)
    await sqlite_server.historize_node_event(server_node, period=None)
    gen = await sqlite_server.get_event_generator()

    gen.event.Severity = 7
    await gen.trigger(time_attr=datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=1))
    await asyncio.sleep(0.5)

    now = datetime.now(UTC)
    events = await server_node.read_event_history(now - timedelta(days=1), now + timedelta(days=1), 0)
    assert [getattr(e, "Severity") for e in events] == [7]


async def test_node_historized_for_values_and_events_keeps_value_period() -> None:
    history = HistorySQLite(":memory:")
    await history.init()
    node_id = ua.NodeId(1, 2)
    try:
        await history.new_historized_node(node_id, period=timedelta(days=1), count=10)
        await history.new_historized_event(node_id, [], period=timedelta(days=1))
        await history.save_node_value(node_id, ua.DataValue(ua.Variant(1.0, ua.VariantType.Double)))
        results, _ = await history.read_node_history(node_id, None, None, 0)
    finally:
        await history.stop()
    assert len(results) == 1
