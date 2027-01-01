from typing import Any

import pytest

from asyncua import Client, ua

from .conftest import Opc


def _mi_create_req(nodeid: ua.NodeId, attr: int, handle: int, flt: Any = None) -> ua.MonitoredItemCreateRequest:
    return ua.MonitoredItemCreateRequest(
        ItemToMonitor=ua.ReadValueId(NodeId=nodeid, AttributeId=attr),
        MonitoringMode=ua.MonitoringMode.Reporting,
        RequestedParameters=ua.MonitoringParameters(ClientHandle=handle, Filter=flt),
    )


@pytest.mark.parametrize("opc", ["client"], indirect=True)
async def test_create_data_item_rejects_unsuitable_filters(opc: Opc) -> None:
    assert isinstance(opc.opc, Client)
    clt, srv = opc.opc, opc.server
    var = await srv.nodes.objects.add_variable(3, "FilterSuitVar", 1.0)
    sub = await clt.create_subscription_with_params(ua.CreateSubscriptionParameters(PublishingEnabled=False))
    try:
        items = [
            _mi_create_req(var.nodeid, ua.AttributeIds.Value, 1, ua.EventFilter()),
            _mi_create_req(var.nodeid, ua.AttributeIds.Value, 2, ua.AggregateFilter()),
            _mi_create_req(var.nodeid, ua.AttributeIds.Value, 3, ua.MonitoringFilter()),
            _mi_create_req(
                var.nodeid,
                ua.AttributeIds.Value,
                4,
                ua.DataChangeFilter(
                    Trigger=ua.DataChangeTrigger.StatusValue, DeadbandType=ua.DeadbandType.Absolute, DeadbandValue=0.5
                ),
            ),
            _mi_create_req(var.nodeid, ua.AttributeIds.Value, 5),
        ]
        r = await clt.uaclient.create_monitored_items(
            ua.CreateMonitoredItemsParameters(SubscriptionId=sub.subscription_id, ItemsToCreate=items)
        )
        assert [x.StatusCode for x in r[:3]] == [ua.StatusCode(ua.StatusCodes.BadFilterNotAllowed)] * 3
        assert r[3].StatusCode.is_good() and r[4].StatusCode.is_good()
    finally:
        await sub.delete()
        await clt.delete_nodes([var], recursive=True)


@pytest.mark.parametrize("opc", ["client"], indirect=True)
async def test_create_event_item_rejects_unsuitable_filters(opc: Opc) -> None:
    assert isinstance(opc.opc, Client)
    clt, srv = opc.opc, opc.server
    ev = await srv.nodes.objects.add_object(3, "FilterSuitEv")
    await ev.set_event_notifier([ua.EventNotifier.SubscribeToEvents])
    sub = await clt.create_subscription_with_params(ua.CreateSubscriptionParameters(PublishingEnabled=False))
    try:
        items = [
            _mi_create_req(ev.nodeid, ua.AttributeIds.EventNotifier, 6, ua.DataChangeFilter()),
            _mi_create_req(ev.nodeid, ua.AttributeIds.EventNotifier, 7, ua.AggregateFilter()),
            _mi_create_req(ev.nodeid, ua.AttributeIds.EventNotifier, 8, ua.EventFilter()),
        ]
        r = await clt.uaclient.create_monitored_items(
            ua.CreateMonitoredItemsParameters(SubscriptionId=sub.subscription_id, ItemsToCreate=items)
        )
        assert [x.StatusCode for x in r[:2]] == [ua.StatusCode(ua.StatusCodes.BadFilterNotAllowed)] * 2
        assert r[2].StatusCode.is_good()
    finally:
        await sub.delete()
        await clt.delete_nodes([ev], recursive=True)
