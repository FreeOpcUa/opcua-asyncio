from typing import Any

import pytest

from asyncua import ua

from .conftest import Opc


@pytest.mark.parametrize(
    ("variant_type", "values", "expected"),
    [
        (ua.VariantType.Double, [0.0, 20.0, 21.0, 40.0, 0.0], [0.0, 21.0, 0.0]),
        (ua.VariantType.Double, [[0.0, 0.0], [20.0, 20.0], [0.0, 21.0]], [[0.0, 0.0], [0.0, 21.0]]),
        (ua.VariantType.String, ["a", "b"], ["a", "b"]),
    ],
)
async def test_percent_deadband_is_relative_to_the_eu_range(
    opc: Opc, variant_type: ua.VariantType, values: list[Any], expected: list[Any]
) -> None:
    var = await opc.opc.nodes.objects.add_variable(3, "PercentDeadband", values[0], variant_type)
    await var.add_property(0, "EURange", ua.Range(-50.0, 150.0))
    async with await opc.opc.create_subscription(10) as sub:
        await sub.deadband_monitor(var, 10.0, deadbandtype=ua.DeadbandType.Percent)
        for value in values[1:]:
            await var.write_value(value, variant_type)
        reported = [(await sub.next_event(timeout=5)).value for _ in expected]
        assert reported == expected
        assert await sub.next_event(timeout=0.1) is None
    await opc.opc.delete_nodes([var], recursive=True)


async def test_percent_deadband_follows_changes_of_the_eu_range(opc: Opc) -> None:
    var = await opc.opc.nodes.objects.add_variable(3, "PercentDeadbandNewRange", 0.0)
    eu_range = await var.add_property(0, "EURange", ua.Range(0.0, 100.0))
    async with await opc.opc.create_subscription(10) as sub:
        await sub.deadband_monitor(var, 10.0, deadbandtype=ua.DeadbandType.Percent)
        await eu_range.write_value(ua.Range(0.0, 10.0))
        await var.write_value(2.0)
        assert [(await sub.next_event(timeout=5)).value for _ in range(2)] == [0.0, 2.0]
    await opc.opc.delete_nodes([var], recursive=True)


async def test_percent_deadband_without_eu_range_is_refused(opc: Opc) -> None:
    var = await opc.opc.nodes.objects.add_variable(3, "PercentDeadbandNoRange", 0.0)
    async with await opc.opc.create_subscription(10) as sub:
        with pytest.raises(ua.uaerrors.BadMonitoredItemFilterUnsupported):
            await sub.deadband_monitor(var, 10.0, deadbandtype=ua.DeadbandType.Percent)
        handle = await sub.deadband_monitor(var, 10.0)
        [item] = sub._monitored_items.values()
        assert isinstance(item.mfilter, ua.DataChangeFilter)
        item.mfilter.DeadbandType = ua.DeadbandType.Percent
        with pytest.raises(ua.uaerrors.BadMonitoredItemFilterUnsupported):
            await sub.modify_monitored_item(handle, 100)
    await opc.opc.delete_nodes([var])


@pytest.mark.parametrize("deadband", [-1.0, 100.5, float("nan")])
async def test_percent_deadband_out_of_range_is_refused(opc: Opc, deadband: float) -> None:
    var = await opc.opc.nodes.objects.add_variable(3, "PercentDeadbandInvalid", 0.0)
    await var.add_property(0, "EURange", ua.Range(0.0, 100.0))
    async with await opc.opc.create_subscription(10) as sub:
        with pytest.raises(ua.uaerrors.BadDeadbandFilterInvalid):
            await sub.deadband_monitor(var, deadband, deadbandtype=ua.DeadbandType.Percent)
        handle = await sub.deadband_monitor(var, 10.0, deadbandtype=ua.DeadbandType.Percent)
        [item] = sub._monitored_items.values()
        assert isinstance(item.mfilter, ua.DataChangeFilter)
        item.mfilter.DeadbandValue = deadband
        with pytest.raises(ua.uaerrors.BadDeadbandFilterInvalid):
            await sub.modify_monitored_item(handle, 100)
    await opc.opc.delete_nodes([var], recursive=True)
