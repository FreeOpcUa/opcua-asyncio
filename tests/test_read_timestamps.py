from datetime import UTC, datetime, timedelta

import pytest

from asyncua import ua


@pytest.mark.parametrize(
    ("timestamps", "expected"),
    [
        (ua.TimestampsToReturn.Source, False),
        (ua.TimestampsToReturn.Neither, False),
        (ua.TimestampsToReturn.Server, True),
        (ua.TimestampsToReturn.Both, True),
    ],
)
async def test_value_stored_without_timestamp_is_read_with_server_timestamp_on_request(
    server, timestamps: ua.TimestampsToReturn, expected: bool
) -> None:
    node = await server.nodes.objects.add_variable(2, f"NoTimestamp{timestamps.name}", 1.0)
    await server.write_attribute_value(node.nodeid, ua.DataValue.from_python(2.0))
    read_value = ua.ReadValueId(NodeId=node.nodeid, AttributeId=ua.AttributeIds.Value)
    params = ua.ReadParameters(TimestampsToReturn=timestamps, NodesToRead=[read_value])
    [value] = await server.iserver.isession.read(params)
    await server.delete_nodes([node])
    assert value.Value.Value == 2.0
    assert (value.ServerTimestamp is not None) == expected
    if expected:
        assert abs(value.ServerTimestamp - datetime.now(UTC)) < timedelta(seconds=5)
