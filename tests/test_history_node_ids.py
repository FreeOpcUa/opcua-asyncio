import uuid

import pytest

from asyncua import ua

pytestmark = pytest.mark.asyncio

NODE_IDS = [
    ua.NodeId(5001, 2),
    ua.NodeId("Line1.Oven.Temperature", 2),
    ua.NodeId('Oven 1; Zone "A", Operator\'s (C)', 2),
    ua.NodeId(uuid.UUID("72962b91-fa75-4ae6-8d28-b404dc7daf63"), 2),
    ua.NodeId(b"\x01\x02", 2, ua.NodeIdType.ByteString),
]


async def read_values(history, node_id):
    results, _cont = await history.read_node_history(node_id, None, None, None)
    return [dv.Value.Value for dv in results]


@pytest.mark.parametrize("node_id", NODE_IDS, ids=[n.to_string() for n in NODE_IDS])
async def test_values_are_historized_for_every_identifier_type(history, node_id):
    await history.new_historized_node(node_id, period=None)
    for value in (1.5, 2.5):
        await history.save_node_value(node_id, ua.DataValue(ua.Variant(value, ua.VariantType.Double)))
    assert [2.5, 1.5] == await read_values(history, node_id)


@pytest.mark.parametrize(
    "first,second",
    [
        (ua.NodeId(5001, 2), ua.NodeId("5001", 2)),
        (ua.NodeId("Temperature", 2), ua.NodeId("TEMPERATURE", 2)),
        (ua.NodeId(b"A", 2, ua.NodeIdType.ByteString), ua.NodeId(b"a", 2, ua.NodeIdType.ByteString)),
    ],
    ids=["numeric-string", "string-case", "opaque-case"],
)
async def test_distinct_node_ids_keep_separate_history(history, first, second):
    await history.new_historized_node(first, period=None)
    await history.new_historized_node(second, period=None)
    await history.save_node_value(first, ua.DataValue(ua.Variant(1.0, ua.VariantType.Double)))
    await history.save_node_value(second, ua.DataValue(ua.Variant(2.0, ua.VariantType.Double)))
    assert [1.0] == await read_values(history, first)
    assert [2.0] == await read_values(history, second)
