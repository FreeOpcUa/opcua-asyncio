from datetime import UTC, datetime, timedelta

import pytest

from asyncua import ua
from asyncua.server.history import HistoryStorageInterface

pytestmark = pytest.mark.asyncio
NODE_ID = ua.NodeId(123)


async def result_count(history):
    results, _cont = await history.read_node_history(NODE_ID, None, None, None)
    return len(results)


def add_value(history, age):
    value = ua.DataValue(SourceTimestamp=datetime.now(UTC) - timedelta(hours=age))
    return history.save_node_value(NODE_ID, value)


async def test_count_limit(history):
    await history.new_historized_node(NODE_ID, period=None, count=3)
    assert 0 == await result_count(history)
    await add_value(history, 5)
    assert 1 == await result_count(history)
    await add_value(history, 4)
    assert 2 == await result_count(history)
    await add_value(history, 3)
    assert 3 == await result_count(history)
    await add_value(history, 2)
    assert 3 == await result_count(history)
    await add_value(history, 1)
    assert 3 == await result_count(history)


async def test_count_limit_with_equal_timestamps(history: HistoryStorageInterface) -> None:
    await history.new_historized_node(NODE_ID, period=None, count=3)
    timestamp = datetime(2026, 1, 1, tzinfo=UTC)
    for value in range(5):
        await history.save_node_value(
            NODE_ID, ua.DataValue(ua.Variant(value, ua.VariantType.Int64), SourceTimestamp=timestamp)
        )
    results, _cont = await history.read_node_history(NODE_ID, timestamp, timestamp, None)
    assert sorted(dv.Value.Value for dv in results) == [2, 3, 4]


async def test_period_limit(history):
    await history.new_historized_node(NODE_ID, period=timedelta(hours=3))
    assert 0 == await result_count(history)
    await add_value(history, 5)
    assert 0 == await result_count(history)
    await add_value(history, 4)
    assert 0 == await result_count(history)
    await add_value(history, 2)
    assert 1 == await result_count(history)
    await add_value(history, 1)
    assert 2 == await result_count(history)
    await add_value(history, 0)
    assert 3 == await result_count(history)


async def test_combined_limit(history):
    await history.new_historized_node(NODE_ID, period=timedelta(hours=3), count=2)
    assert 0 == await result_count(history)
    await add_value(history, 5)
    assert 0 == await result_count(history)
    await add_value(history, 4)
    assert 0 == await result_count(history)
    await add_value(history, 2)
    assert 1 == await result_count(history)
    await add_value(history, 1)
    assert 2 == await result_count(history)
    await add_value(history, 0)
    assert 2 == await result_count(history)


async def test_value_without_timestamps_is_historized(history):
    # clients such as UaExpert may write a value without SourceTimestamp
    await history.new_historized_node(NODE_ID, period=None, count=3)
    await history.save_node_value(NODE_ID, ua.DataValue(ua.Variant(1.0, ua.VariantType.Double)))
    results, _cont = await history.read_node_history(NODE_ID, None, None, None)
    assert [1.0] == [dv.Value.Value for dv in results]
    assert results[0].SourceTimestamp is not None
    start = datetime.now(UTC) - timedelta(hours=1)
    results, _cont = await history.read_node_history(NODE_ID, start, datetime.now(UTC) + timedelta(hours=1), None)
    assert 1 == len(results)


async def test_value_without_timestamps_with_period(history):
    await history.new_historized_node(NODE_ID, period=timedelta(hours=3))
    await history.save_node_value(NODE_ID, ua.DataValue(ua.Variant(1.0, ua.VariantType.Double)))
    await add_value(history, 0)
    assert 2 == await result_count(history)


async def test_value_without_source_timestamp_uses_server_timestamp(history):
    await history.new_historized_node(NODE_ID, period=None)
    server_ts = datetime.now(UTC) - timedelta(hours=2)
    await history.save_node_value(
        NODE_ID, ua.DataValue(ua.Variant(1.0, ua.VariantType.Double), ServerTimestamp=server_ts)
    )
    results, _cont = await history.read_node_history(NODE_ID, None, None, None)
    # sqlite returns naive datetimes
    assert server_ts.replace(tzinfo=None) == results[0].SourceTimestamp.replace(tzinfo=None)


async def test_value_with_whole_second_timestamp_is_read_back(history):
    await history.new_historized_node(NODE_ID, period=None)
    timestamp = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
    await history.save_node_value(
        NODE_ID,
        ua.DataValue(ua.Variant(1.0, ua.VariantType.Double), ServerTimestamp=timestamp, SourceTimestamp=timestamp),
    )
    results, _cont = await history.read_node_history(NODE_ID, timestamp, timestamp, None)
    assert [1.0] == [dv.Value.Value for dv in results]
