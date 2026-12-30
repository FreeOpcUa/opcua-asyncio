from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from asyncua import ua
from asyncua.common.node import Node

pytestmark = pytest.mark.asyncio


async def test_history_var_read_one(history_server):
    """
    no start and no end is not defined by spec, return reverse order
    Spec says that at least two parameters should be provided, so this one is out of spec
    """
    res = await history_server.var.read_raw_history(None, None, 1)
    assert 1 == len(res)
    assert res[0].Value.Value == history_server.values[-1]


async def test_history_var_read_none(history_server):
    """no start and no end is not defined by spec, return reverse order"""
    res = await history_server.var.read_raw_history(None, None, 0)
    assert 20 == len(res)
    assert res[0].Value.Value == history_server.values[-1]
    assert res[-1].Value.Value == history_server.values[0]


async def test_history_var_read_last_3(history_server):
    """no start and no end is not defined by spec, return reverse order"""
    res = await history_server.var.read_raw_history(None, None, 3)
    assert 3 == len(res)
    assert res[-1].Value.Value == history_server.values[-3]
    assert res[0].Value.Value == history_server.values[-1]


async def test_history_var_read_all2(history_server):
    """no start and no end is not defined by spec, return reverse order"""
    res = await history_server.var.read_raw_history(None, None, 9999)
    assert 20 == len(res)
    assert res[-1].Value.Value == history_server.values[0]
    assert res[0].Value.Value == history_server.values[-1]


async def test_history_var_read_2_with_end(history_server):
    """only has end time, should return reverse order"""
    now = datetime.now(UTC)
    res = await history_server.var.read_raw_history(None, now, 2)
    assert 2 == len(res)
    assert res[-1].Value.Value == history_server.values[-2]


async def test_history_var_read_all(history_server):
    """both start and endtime, return from start to end"""
    now = datetime.now(UTC)
    old = now - timedelta(days=6)

    res = await history_server.var.read_raw_history(old, now, 0)
    assert 20 == len(res)
    assert res[-1].Value.Value == history_server.values[-1]
    assert res[0].Value.Value == history_server.values[0]


async def test_history_var_read_5_in_timeframe(history_server):
    now = datetime.now(UTC)
    old = now - timedelta(days=6)

    res = await history_server.var.read_raw_history(old, now, 5)
    assert 5 == len(res)
    assert res[-1].Value.Value == history_server.values[4]
    assert res[0].Value.Value == history_server.values[0]


async def test_history_var_read_5_in_timeframe_start_greater_than_end(history_server):
    """start time greater than end time, should return reverse order"""
    now = datetime.now(UTC)
    old = now - timedelta(days=6)

    res = await history_server.var.read_raw_history(now, old, 5)
    assert 5 == len(res)
    assert res[-1].Value.Value == history_server.values[-5]
    assert res[0].Value.Value == history_server.values[-1]


async def test_history_var_read_6_with_start(history_server):
    """only start return original order"""
    now = datetime.now(UTC)
    old = now - timedelta(days=6)
    res = await history_server.var.read_raw_history(old, None, 6)
    assert 6 == len(res)
    assert res[-1].Value.Value == history_server.values[5]
    assert res[0].Value.Value == history_server.values[0]


async def test_history_var_read_all_with_start(history_server):
    """only start return original order"""
    now = datetime.now(UTC)
    old = now - timedelta(days=6)
    res = await history_server.var.read_raw_history(old, None, 0)
    assert 20 == len(res)
    assert res[-1].Value.Value == history_server.values[-1]
    assert res[0].Value.Value == history_server.values[0]


async def test_history_var_read_all_with_end(history_server):
    """only end return reversed order"""
    end = datetime.now(UTC) + timedelta(days=6)
    res = await history_server.var.read_raw_history(None, end, 0)
    assert 20 == len(res)
    assert res[-1].Value.Value == history_server.values[0]
    assert res[0].Value.Value == history_server.values[-1]


async def test_history_var_read_3_with_end(history_server):
    """only end return reversed order"""
    end = datetime.now(UTC) + timedelta(days=6)
    res = await history_server.var.read_raw_history(None, end, 3)
    assert 3 == len(res)
    assert res[2].Value.Value == history_server.values[-3]
    assert res[0].Value.Value == history_server.values[-1]


async def test_history_var_read_with_end_inside_history(history_server):
    """only end inside the stored range: nothing newer than end, reverse order"""
    everything = await history_server.var.read_raw_history(None, None, 0)

    def utc(ts: datetime) -> datetime:
        return ts if ts.tzinfo else ts.replace(tzinfo=UTC)

    end = utc(everything[10].SourceTimestamp)
    res = await history_server.var.read_raw_history(None, end, 0)
    assert 0 < len(res) < len(everything)
    assert all(utc(dv.SourceTimestamp) <= end for dv in res)
    expected = [dv for dv in everything if utc(dv.SourceTimestamp) <= end]
    assert [dv.Value.Value for dv in res] == [dv.Value.Value for dv in expected]
    assert res[0].Value.Value == everything[10].Value.Value
    assert res[-1].Value.Value == history_server.values[0]


async def test_history_var_read_without_start_follows_continuation_points(history_server: Any) -> None:
    storage = history_server.srv.iserver.history_manager.storage
    saved_size = storage.max_history_data_response_size
    storage.max_history_data_response_size = 6
    try:
        res = await history_server.var.read_raw_history(None, datetime.now(UTC) + timedelta(days=1), 0)
    finally:
        storage.max_history_data_response_size = saved_size
    assert [dv.Value.Value for dv in res] == history_server.values[::-1]


async def test_history_read_of_variable_that_is_not_historized(history_server):
    var = await history_server.srv.nodes.objects.add_variable(2, "NotHistorized", 1.0)
    with pytest.raises(ua.uaerrors.BadHistoryOperationUnsupported):
        await var.read_raw_history(None, None, 10)


async def test_history_read_of_variable_marked_historizing_but_not_registered(history_server):
    var = await history_server.srv.nodes.objects.add_variable(2, "MarkedHistorizing", 1.0)
    await var.write_attribute(ua.AttributeIds.Historizing, ua.DataValue(ua.Variant(True, ua.VariantType.Boolean)))
    assert await var.read_raw_history(None, None, 10) == []

    with_access_bit = await history_server.srv.nodes.objects.add_variable(2, "MarkedHistoryRead", 1.0)
    access_level = ua.AccessLevel.CurrentRead.mask | ua.AccessLevel.HistoryRead.mask
    await with_access_bit.write_attribute(
        ua.AttributeIds.AccessLevel, ua.DataValue(ua.Variant(access_level, ua.VariantType.Byte))
    )
    assert await with_access_bit.read_raw_history(None, None, 10) == []


async def test_history_var_read_repeated_continuation_point():
    """
    Some servers do not treat numvalues=0 as "as many as you can" and answer
    with no data plus the same continuation point over and over. read_raw_history
    must not loop forever on such a server.
    """

    class _StuckServerNode(Node):
        def __init__(self):
            self.calls = 0

        async def history_read(self, details, continuation_point=None):
            self.calls += 1
            if self.calls > 10:
                raise AssertionError("read_raw_history did not stop on a repeated continuation point")
            result = ua.HistoryReadResult()
            result.StatusCode = ua.StatusCode.Good
            result.ContinuationPoint = b"\x00\x00\x01\x9d"
            result.HistoryData = ua.HistoryData()
            result.HistoryData.DataValues = []
            return result

    node = _StuckServerNode()
    res = await node.read_raw_history(numvalues=0)
    assert [] == res
    assert 2 == node.calls
