import asyncio
from asyncio import Future, TimeoutError, sleep, wait_for
from collections.abc import AsyncIterator
from copy import copy
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pytest_mock import MockerFixture

try:
    from unittest.mock import AsyncMock
except ImportError:
    from asynctest import CoroutineMock as AsyncMock  # type: ignore[no-redef]
import asyncua
from asyncua import Client, Node, Server, Subscription, ua
from asyncua.common.event_objects import AlarmCondition
from asyncua.server.event_generator import EventGenerator
from asyncua.server.monitored_item_service import MonitoredItemService
from asyncua.ua.ua_binary import nodeid_from_binary, struct_from_binary

from .conftest import Opc, find_free_port


class MySubHandler:
    """
    More advanced subscription client using Future, so we can await events in tests.
    """

    def __init__(self):
        self.future: Future[Any] = Future()

    def reset(self):
        self.future = Future()

    async def result(self):
        return await wait_for(self.future, 2)

    def datachange_notification(self, node, val, data):
        if not self.future.done():
            self.future.set_result((node, val, data))

    def event_notification(self, event):
        if not self.future.done():
            self.future.set_result(event)


class MySubHandler2:
    def __init__(self, limit=None):
        self.results = []
        self.limit = limit
        self._done = asyncio.Event()

    async def done(self):
        return await wait_for(self._done.wait(), 2)

    def check_done(self):
        if self.limit and len(self.results) == self.limit and not self._done.is_set():
            self._done.set()

    def datachange_notification(self, node, val, data):
        self.results.append((node, val))
        self.check_done()

    def event_notification(self, event):
        self.results.append(event)
        self.check_done()


class MySubHandlerCounter:
    def __init__(self):
        self.datachange_count = 0
        self.event_count = 0

    def datachange_notification(self, node, val, data):
        self.datachange_count += 1

    def event_notification(self, event):
        self.event_count += 1


class MySubHandlerCounterAsync(MySubHandlerCounter):
    async def datachange_notification(self, node, val, data):
        self.datachange_count += 1

    async def event_notification(self, event):
        self.event_count += 1


async def test_subscription_failure(opc):
    myhandler = MySubHandler()
    o = opc.opc.nodes.objects
    sub = await opc.opc.create_subscription(100, myhandler)
    with pytest.raises(ua.UaStatusCodeError):
        # we can only subscribe to variables so this should fail
        await sub.subscribe_data_change(o)
    await sub.delete()


@pytest.mark.parametrize("handler_class", [MySubHandlerCounter, MySubHandlerCounterAsync])
async def test_subscription_overload(opc, handler_class):
    nb = 10
    myhandler = handler_class()
    o = opc.opc.nodes.objects
    sub = await opc.opc.create_subscription(1, myhandler)
    variables = []
    subs = []
    for i in range(nb):
        v = await o.add_variable(3, f"SubscriptionVariableOverload{i}", 99)
        variables.append(v)
    for i in range(nb):
        await sub.subscribe_data_change_many(variables)
    for i in range(nb):
        for j in range(nb):
            await variables[i].write_value(j)
        s = await opc.opc.create_subscription(1, myhandler)
        await s.subscribe_data_change_many(variables)
        subs.append(s)
        await sub.subscribe_data_change(variables[i])
    for i in range(nb):
        for j in range(nb):
            await variables[i].write_value(j)
    # await asyncio.sleep(4)
    await sub.delete()
    for s in subs:
        await s.delete()
    # assert myhandler.datachange_count == 1000
    # assert myhandler.event_count == 0
    await opc.opc.delete_nodes(variables)


@pytest.mark.parametrize("handler_class", [MySubHandlerCounter, MySubHandlerCounterAsync])
async def test_subscription_count(opc, handler_class):
    myhandler = handler_class()
    sub = await opc.opc.create_subscription(1, myhandler)
    o = opc.opc.nodes.objects
    var = await o.add_variable(3, "SubVarCounter", 0.1)
    await sub.subscribe_data_change(var)
    nb = 100
    for i in range(nb):
        val = await var.read_value()
        await var.write_value(val + 1)
    await sleep(0.2)  # let last event arrive
    assert nb + 1 == myhandler.datachange_count
    await sub.delete()
    await opc.opc.delete_nodes([var])


@pytest.mark.parametrize("handler_class", [MySubHandlerCounter, MySubHandlerCounterAsync])
async def test_subscription_count_list(opc, handler_class):
    myhandler = handler_class()
    sub = await opc.opc.create_subscription(1, myhandler)
    o = opc.opc.nodes.objects
    var = await o.add_variable(3, "SubVarCounter1", [0.1, 0.2])
    await sub.subscribe_data_change(var)
    nb = 12
    for i in range(nb):
        val = await var.read_value()
        #  we do not want to modify object in our db, we need a copy in order to generate event
        val = copy(val)
        val.append(i)
        await var.write_value(copy(val))
    await sleep(0.2)  # let last event arrive
    assert nb + 1 == myhandler.datachange_count
    await sub.delete()
    await opc.opc.delete_nodes([var])


@pytest.mark.parametrize("handler_class", [MySubHandlerCounter, MySubHandlerCounterAsync])
async def test_subscription_count_no_change(opc, handler_class):
    myhandler = handler_class()
    sub = await opc.opc.create_subscription(1, myhandler)
    o = opc.opc.nodes.objects
    var = await o.add_variable(3, "SubVarCounter2", [0.1, 0.2])
    await sub.subscribe_data_change(var)
    nb = 12
    for i in range(nb):
        val = await var.read_value()
        await var.write_value(val)
    await sleep(0.2)  # let last event arrive
    assert 1 == myhandler.datachange_count
    await sub.delete()
    await opc.opc.delete_nodes([var])


@pytest.mark.parametrize("handler_class", [MySubHandlerCounter, MySubHandlerCounterAsync])
async def test_subscription_count_empty(opc, handler_class):
    myhandler = handler_class()
    sub = await opc.opc.create_subscription(1, myhandler)
    o = opc.opc.nodes.objects
    var = await o.add_variable(3, "SubVarCounter3", [0.1, 0.2, 0.3])
    await sub.subscribe_data_change(var)
    while True:
        val = await var.read_value()
        # we do not want to modify object in our db, we need a copy in order to generate event
        val = copy(val)
        val.pop()
        await var.write_value(val, ua.VariantType.Double)
        if not val:
            break
    await sleep(0.2)  # let last event arrive
    assert 4 == myhandler.datachange_count
    await sub.delete()
    await opc.opc.delete_nodes([var])


@pytest.mark.parametrize(
    ("call", "hint"),
    [
        (lambda sub, var: sub.subscribe_data_change([var]), "subscribe_data_change_many"),
        (lambda sub, var: sub.subscribe_data_change(var.nodeid), "subscribe_data_change_many"),
        (lambda sub, var: sub.deadband_monitor([var], 1.0), "deadband_monitor_many"),
        (lambda sub, var: sub.unsubscribe([1]), "unsubscribe_many"),
    ],
)
async def test_subscription_rejects_2x_arguments(opc, call, hint):
    sub = await opc.opc.create_subscription(100, MySubHandler())
    with pytest.raises(TypeError, match=hint):
        await call(sub, opc.opc.nodes.server_state)
    await sub.delete()


async def test_create_subscription_rejects_parameters(opc):
    params = ua.CreateSubscriptionParameters(RequestedPublishingInterval=100)
    with pytest.raises(TypeError, match="create_subscription_with_params"):
        await opc.opc.create_subscription(params, MySubHandler())


async def test_subscription_overload_simple(opc):
    nb = 10
    myhandler = MySubHandler()
    o = opc.opc.nodes.objects
    sub = await opc.opc.create_subscription(1, myhandler)
    variables = []
    for i in range(nb):
        variables.append(await o.add_variable(3, f"SubVarOverload{i}", i))
    for i in range(nb):
        await sub.subscribe_data_change_many(variables)
    await sub.delete()


async def test_subscription_data_change(opc):
    """
    test subscriptions. This is far too complicated for
    a unittest but, setting up subscriptions requires a lot
    of code, so when we first set it up, it is best
    to test as many things as possible
    """
    myhandler = MySubHandler()
    o = opc.opc.nodes.objects
    # subscribe to a variable
    startv1 = [1, 2, 3]
    v1 = await o.add_variable(3, "SubscriptionVariableV1", startv1)
    sub = await opc.opc.create_subscription(100, myhandler)
    handle1 = await sub.subscribe_data_change(v1)
    # Now check we get the start value
    node, val, _data = await myhandler.result()
    assert startv1 == val
    assert v1 == node
    myhandler.reset()  # reset future object
    # modify v1 and check we get value
    await v1.write_value([5])
    node, val, _data = await myhandler.result()
    assert v1 == node
    assert [5] == val
    with pytest.raises(ua.UaStatusCodeError):
        await sub.unsubscribe(999)  # non existing handle
    await sub.unsubscribe(handle1)
    with pytest.raises(ua.UaStatusCodeError):
        await sub.unsubscribe(handle1)  # second try should fail
    await sub.delete()
    with pytest.raises(ua.UaStatusCodeError):
        await sub.unsubscribe(handle1)  # sub does not exist anymore
    await opc.opc.delete_nodes([v1])


async def test_subscription_monitored_item(opc: Opc):
    """
    test subscriptions with a monitored item with a datachange filter.

    filter is Trigger=ua.DataChangeTrigger.StatusValueTimestamp (Part 4 7.17.2 DataChangeFilter)
    """
    myhandler = MySubHandler()
    o = opc.opc.nodes.objects
    # subscribe to a variable, adding the variable will also set a sourcetimestamp on the value
    startv1 = [1, 2, 3]
    v1 = await o.add_variable(3, "SubscriptionVariableV1", startv1)
    sub: Subscription = await opc.opc.create_subscription(100, myhandler)

    mfilter = ua.DataChangeFilter(Trigger=ua.DataChangeTrigger.StatusValueTimestamp)

    # For creating monitor items create_monitored_items is availablem, but that one is not very easy in use.
    # So use the internal function instead.
    # TODO: Should there be an easy shorthand for making monitored items with filter?
    handle = await sub._subscribe(v1, mfilter=mfilter)

    # # Now check we get the start value
    node, val, _data = await myhandler.result()
    assert startv1 == val
    assert v1 == node
    myhandler.reset()  # reset future object

    # modify v1 and check we get value
    # Instead of  v1.write_value([5]) use the datavalue to prevent setting a source stamp
    await v1.write_data_value(ua.DataValue.from_python([5]))

    # first change will trigger an event (now the new sourcetimestamp becomes not set)
    node, val, _data = await myhandler.result()
    assert v1 == node
    assert [5] == val
    myhandler.reset()  # reset future object

    # second update; again use the datavalue to prevent setting a source stamp
    await v1.write_data_value(ua.DataValue.from_python([6]))

    # seccond change will trigger based on value (no change in sourcetimestamp)
    node, val, _data = await myhandler.result()
    assert v1 == node
    assert [6] == val

    await sub.unsubscribe(handle)
    await sub.delete()
    await opc.opc.delete_nodes([v1])


@pytest.mark.parametrize("opc", ["client"], indirect=True)
async def test_create_subscription_publishing(opc):
    """
    Test the publishing argument is set during subscription creation
    """
    myhandler = MySubHandler()
    o = opc.opc.nodes.objects
    _ = await o.add_variable(3, "SubscriptionVariable", 123)
    # publishing default to True
    sub = await opc.opc.create_subscription(100, myhandler)
    assert sub.parameters.PublishingEnabled
    await sub.delete()
    sub = await opc.opc.create_subscription(100, myhandler, publishing=False)
    assert not sub.parameters.PublishingEnabled
    await sub.delete()


@pytest.mark.parametrize("opc", ["client"], indirect=True)
async def test_set_monitoring_mode(opc, mocker):
    """
    test set_monitoring_mode parameter for all MIs of a subscription
    """
    myhandler = MySubHandler()
    o = opc.opc.nodes.objects
    monitoring_mode = ua.SetMonitoringModeParameters()
    _ = mocker.patch.object(ua, "SetMonitoringModeParameters", return_value=monitoring_mode)
    _ = mocker.patch("asyncua.client.ua_session.UaSession.set_monitoring_mode", new=AsyncMock())
    _ = await o.add_variable(3, "SubscriptionVariable2", 123)
    sub = await opc.opc.create_subscription(100, myhandler)

    await sub.set_monitoring_mode(ua.MonitoringMode.Disabled)
    assert monitoring_mode.MonitoringMode == ua.MonitoringMode.Disabled

    await sub.set_monitoring_mode(ua.MonitoringMode.Reporting)
    assert monitoring_mode.MonitoringMode == ua.MonitoringMode.Reporting

    await sub.delete()


@pytest.mark.parametrize("opc", ["client"], indirect=True)
async def test_set_monitoring_mode_skips_items_still_being_created(opc):
    from asyncua.common.subscription import SubscriptionItemData

    variable = await opc.opc.nodes.objects.add_variable(3, "SubscriptionVariablePending", 123)
    sub = await opc.opc.create_subscription(100, MySubHandler())
    handle = await sub.subscribe_data_change(variable)
    sub._monitored_items[999] = SubscriptionItemData()
    results = await sub.set_monitoring_mode(ua.MonitoringMode.Disabled)
    assert [result.is_good() for result in results] == [True]
    del sub._monitored_items[999]
    await sub.unsubscribe(handle)
    await sub.delete()


async def test_monitored_item_created_disabled_does_not_report(opc):
    """
    A monitored item created with MonitoringMode.Disabled must not be reported.
    """
    myhandler = MySubHandlerCounter()
    o = opc.opc.nodes.objects
    v = await o.add_variable(3, "SubscriptionVariableDisabled", 123)
    sub = await opc.opc.create_subscription(100, myhandler)
    handle = await sub.subscribe_data_change(v, monitoring=ua.MonitoringMode.Disabled)
    await sleep(0.3)
    assert myhandler.datachange_count == 0
    await v.write_value(456)
    await sleep(0.3)
    assert myhandler.datachange_count == 0
    await sub.unsubscribe(handle)
    await sub.delete()
    await opc.opc.delete_nodes([v])


@pytest.mark.parametrize("opc", ["client"], indirect=True)
async def test_monitored_item_enabled_after_disabled_reports_initial_sample(opc):
    """
    Switching a monitored item from Disabled to Reporting must report the current value.
    """
    myhandler = MySubHandlerCounter()
    o = opc.opc.nodes.objects
    v = await o.add_variable(3, "SubscriptionVariableDisabledThenEnabled", 123)
    sub = await opc.opc.create_subscription(100, myhandler)
    handle = await sub.subscribe_data_change(v, monitoring=ua.MonitoringMode.Disabled)
    await sleep(0.3)
    assert myhandler.datachange_count == 0
    results = await sub.set_monitoring_mode(ua.MonitoringMode.Reporting)
    assert all(res.is_good() for res in results)
    await sleep(0.3)
    assert myhandler.datachange_count == 1
    await v.write_value(456)
    await sleep(0.3)
    assert myhandler.datachange_count == 2
    await sub.unsubscribe(handle)
    await sub.delete()
    await opc.opc.delete_nodes([v])


@pytest.mark.parametrize("opc", ["client"], indirect=True)
async def test_monitored_item_in_sampling_mode_does_not_report(opc):
    myhandler = MySubHandlerCounter()
    o = opc.opc.nodes.objects
    v = await o.add_variable(3, "SubscriptionVariableSampling", 123)
    sub = await opc.opc.create_subscription(100, myhandler)
    handle = await sub.subscribe_data_change(v, monitoring=ua.MonitoringMode.Sampling)
    await v.write_value(456)
    await sleep(0.3)
    assert myhandler.datachange_count == 0
    await sub.set_monitoring_mode(ua.MonitoringMode.Reporting)
    await sleep(0.3)
    assert myhandler.datachange_count == 1
    await sub.set_monitoring_mode(ua.MonitoringMode.Sampling)
    await v.write_value(789)
    await sleep(0.3)
    assert myhandler.datachange_count == 1
    await sub.unsubscribe(handle)
    await sub.delete()
    await opc.opc.delete_nodes([v])


@pytest.mark.parametrize("opc", ["client"], indirect=True)
async def test_publishing_disabled_queues_until_reenabled(opc):
    """
    With publishing disabled the server sends no notifications, but queued data
    changes are delivered once publishing is enabled again.
    """
    myhandler = MySubHandlerCounter()
    o = opc.opc.nodes.objects
    v = await o.add_variable(3, "SubscriptionVariablePublishingMode", 123)
    sub = await opc.opc.create_subscription(100, myhandler)
    handle = await sub.subscribe_data_change(v)
    await sleep(0.3)
    assert myhandler.datachange_count == 1
    results = await sub.set_publishing_mode(False)
    assert all(res.is_good() for res in results)
    await v.write_value(456)
    await sleep(0.3)
    assert myhandler.datachange_count == 1
    results = await sub.set_publishing_mode(True)
    assert all(res.is_good() for res in results)
    await sleep(0.3)
    assert myhandler.datachange_count == 2
    await sub.unsubscribe(handle)
    await sub.delete()
    await opc.opc.delete_nodes([v])


@pytest.mark.parametrize("opc", ["client"], indirect=True)
async def test_set_publishing_mode(opc, mocker):
    """
    test flipping the publishing parameter for an existing subscription
    """
    myhandler = MySubHandler()
    o = opc.opc.nodes.objects
    publishing_mode = ua.SetPublishingModeParameters()
    _ = mocker.patch.object(ua, "SetPublishingModeParameters", return_value=publishing_mode)
    _ = mocker.patch("asyncua.client.ua_session.UaSession.set_publishing_mode", new=AsyncMock())
    _ = await o.add_variable(3, "SubscriptionVariable3", 123)
    sub = await opc.opc.create_subscription(100, myhandler)

    await sub.set_publishing_mode(False)
    assert not publishing_mode.PublishingEnabled

    await sub.set_publishing_mode(True)
    assert publishing_mode.PublishingEnabled

    await sub.delete()


async def test_subscription_data_change_bool(opc):
    """
    test subscriptions. This is far too complicated for
    a unittest but, setting up subscriptions requires a lot
    of code, so when we first set it up, it is best
    to test as many things as possible
    """
    myhandler = MySubHandler()
    o = opc.opc.nodes.objects
    # subscribe to a variable
    startv1 = True
    v1 = await o.add_variable(3, "SubscriptionVariableBool", startv1)
    sub = await opc.opc.create_subscription(100, myhandler)
    _ = await sub.subscribe_data_change(v1)
    # Now check we get the start value
    node, val, _data = await myhandler.result()
    assert startv1 == val
    assert v1 == node
    myhandler.reset()  # reset future object
    # modify v1 and check we get value
    await v1.write_value(False)
    node, val, _data = await myhandler.result()
    assert v1 == node
    assert val is False
    await sub.delete()  # should delete our monitoreditem too
    await opc.opc.delete_nodes([v1])


async def test_subscription_data_change_complex(opc):
    """
    test subscriptions. This is far too complicated for
    a unittest but, setting up subscriptions requires a lot
    of code, so when we first set it up, it is best
    to test as many things as possible.
    Check if a mutable object is handeled corretly
    """
    myhandler = MySubHandler()
    o = opc.opc.nodes.objects
    # subscribe to a variable
    startv1 = ua.BuildInfo("ABC")
    v1 = await o.add_variable(3, "SubscriptionVariableLoc", startv1)
    sub = await opc.opc.create_subscription(100, myhandler)
    _ = await sub.subscribe_data_change(v1)
    # Now check we get the start value
    node, val, _data = await myhandler.result()
    assert startv1 == val
    assert v1 == node
    myhandler.reset()  # reset future object
    # modify v1 and check we get value
    startv1.ProductUri = "BB"
    await v1.write_value(startv1)
    node, val, _data = await myhandler.result()
    assert v1 == node
    assert startv1 == val
    assert val.ProductUri == "BB"
    await sub.delete()  # should delete our monitoreditem too
    await opc.opc.delete_nodes([v1])


async def test_subscription_data_change_many(opc):
    """
    test subscriptions. This is far too complicated for
    a unittest but, setting up subscriptions requires a lot
    of code, so when we first set it up, it is best
    to test as many things as possible
    """
    myhandler = MySubHandler2()
    o = opc.opc.nodes.objects
    startv1 = True
    v1 = await o.add_variable(3, "SubscriptionVariableMany1", startv1)
    startv2 = [1.22, 1.65]
    v2 = await o.add_variable(3, "SubscriptionVariableMany2", startv2)
    sub = await opc.opc.create_subscription(100, myhandler)
    _handle1, _handle2 = await sub.subscribe_data_change_many([v1, v2])
    # Now check we get the start values
    nodes = [v1, v2]
    count = 0
    while not len(myhandler.results) > 1:
        count += 1
        await sleep(0.1)
        if count > 100:
            raise RuntimeError("Did not get result from subscription")
    for node, val in myhandler.results:
        assert node in nodes
        nodes.remove(node)
        if node == v1:
            assert val == startv1
        elif node == v2:
            assert val == startv2
        else:
            raise RuntimeError(f"Error node {node} is neither {v1} nor {v2}")
    await sub.delete()
    await opc.opc.delete_nodes([v1, v2])


async def test_subscription_data_change_many_reports_failed_item(opc):
    o = opc.opc.nodes.objects
    v1 = await o.add_variable(3, "SubscriptionVariableManyFailed1", 1)
    v2 = await o.add_variable(3, "SubscriptionVariableManyFailed2", 2)
    missing = opc.opc.get_node(ua.NodeId.numeric(987654, 3))
    sub = await opc.opc.create_subscription(100, MySubHandler2())
    handle1, failed, handle2 = await sub.subscribe_data_change_many([v1, missing, v2])
    assert isinstance(handle1, int)
    assert isinstance(handle2, int)
    assert isinstance(failed, ua.UaStatusCodeError)
    assert failed.code == ua.StatusCodes.BadNodeIdUnknown
    await sub.delete()
    await opc.opc.delete_nodes([v1, v2])


async def test_subscription_data_change_unknown_node_raises(opc):
    sub = await opc.opc.create_subscription(100, MySubHandler())
    with pytest.raises(ua.uaerrors.BadNodeIdUnknown):
        await sub.subscribe_data_change(opc.opc.get_node(ua.NodeId.numeric(987654, 3)))
    await sub.delete()


async def test_deadband_monitor_many_reports_failed_item(opc):
    var = await opc.opc.nodes.objects.add_variable(3, "DeadbandVariableMany", 1.0)
    missing = opc.opc.get_node(ua.NodeId.numeric(987654, 3))
    sub = await opc.opc.create_subscription(100, MySubHandler2())
    handle, failed = await sub.deadband_monitor_many([var, missing], 10.0)
    assert isinstance(handle, int)
    assert isinstance(failed, ua.UaStatusCodeError)
    with pytest.raises(ua.uaerrors.BadNodeIdUnknown):
        await sub.deadband_monitor(missing, 10.0)
    await sub.delete()
    await opc.opc.delete_nodes([var])


async def test_unsubscribe_many_returns_statuses(opc):
    var = await opc.opc.nodes.objects.add_variable(3, "UnsubscribeManyVariable", 1)
    sub = await opc.opc.create_subscription(100, MySubHandler2())
    handle = await sub.subscribe_data_change(var)
    good, unknown = await sub.unsubscribe_many([handle, 999999])
    assert good.is_good()
    assert unknown.value == ua.StatusCodes.BadMonitoredItemIdInvalid
    with pytest.raises(ua.uaerrors.BadMonitoredItemIdInvalid):
        await sub.unsubscribe(999999)
    await sub.delete()
    await opc.opc.delete_nodes([var])


async def test_unsubscribe_many_takes_the_result_of_subscribe_data_change_many(opc):
    var = await opc.opc.nodes.objects.add_variable(3, "UnsubscribeManyResultVariable", 1)
    missing = opc.opc.get_node(ua.NodeId.string("does-not-exist", 3))
    sub = await opc.opc.create_subscription(100, MySubHandler2())
    handles = await sub.subscribe_data_change_many([missing, var])
    failed, good = await sub.unsubscribe_many(handles)
    assert failed.value == ua.StatusCodes.BadNodeIdUnknown
    assert good.is_good()
    await sub.delete()
    await opc.opc.delete_nodes([var])


def test_get_keepalive_count(mocker):
    """
    Check the subscription parameter MaxKeepAliveCount value
    with various publishInterval and session_timeout values.
    """

    c = Client("opc.tcp://fake")
    # session timeout < publish_interval
    publish_interval = 1000  # ms
    c.session_timeout = 30000  # ms
    keepalive_count = c.get_keepalive_count(publish_interval)
    assert keepalive_count == 22
    # session_timeout > publish_interval
    publish_interval = 75000
    c.session_timeout = 30000
    keepalive_count = c.get_keepalive_count(publish_interval)
    assert keepalive_count == 0
    # RequestedPublishingInterval == 0: defer to server (spec Part 4 §5.13.2)
    publish_interval = 0
    keepalive_count = c.get_keepalive_count(publish_interval)
    assert keepalive_count == 0


async def test_subscribe_server_time(opc):
    """
    Test the subscription of the `Server_ServerStatus_CurrentTime` objects `Value` attribute.
    """
    myhandler = MySubHandler()
    server_time_node = opc.opc.get_node(ua.NodeIds.Server_ServerStatus_CurrentTime)
    sub = await opc.opc.create_subscription(200, myhandler)
    handle = await sub.subscribe_data_change(server_time_node)
    assert isinstance(handle, int)
    node, val, _data = await myhandler.result()
    assert server_time_node == node
    delta = datetime.now(UTC) - val
    assert delta < timedelta(seconds=2)
    await sub.unsubscribe(handle)
    await sub.delete()


async def test_modify_monitored_item(opc):
    """
    Test that the subscription of the `Server_ServerStatus_CurrentTime` object can be modified.
    """
    myhandler = MySubHandler()
    server_time_node = opc.opc.get_node(ua.NodeIds.Server_ServerStatus_CurrentTime)
    sub = await opc.opc.create_subscription(1000, myhandler)
    handle = await sub.subscribe_data_change(server_time_node)
    await myhandler.result()
    myhandler.reset()
    result = await sub.modify_monitored_item(handle, 2000)
    assert type(result) is ua.MonitoredItemModifyResult
    assert result.RevisedSamplingInterval == 2000
    await sub.unsubscribe(handle)
    await sub.delete()


async def test_modify_monitored_item_keeps_the_requested_filter(opc):
    myhandler = MySubHandler()
    server_time_node = opc.opc.get_node(ua.NodeIds.Server_ServerStatus_CurrentTime)
    sub = await opc.opc.create_subscription(1000, myhandler)
    handle = await sub.subscribe_data_change(server_time_node)
    await sub.modify_monitored_item(handle, 2000, mod_filter_val=5)
    [item] = sub._monitored_items.values()
    assert isinstance(item.mfilter, ua.DataChangeFilter)
    assert item.mfilter.DeadbandValue == 5
    await sub.delete()


async def test_modify_monitored_item_unknown_server_id(opc: Opc) -> None:
    sub = await opc.opc.create_subscription(1000, MySubHandler())
    modify = ua.MonitoredItemModifyRequest()
    modify.MonitoredItemId = 999999
    params = ua.ModifyMonitoredItemsParameters()
    params.SubscriptionId = sub.subscription_id
    params.ItemsToModify.append(modify)
    results = await sub.server.modify_monitored_items(params)
    assert len(results) == 1
    assert results[0].StatusCode.value == ua.StatusCodes.BadMonitoredItemIdInvalid
    await sub.delete()


async def test_modify_monitored_item_unknown_handle(opc: Opc) -> None:
    sub = await opc.opc.create_subscription(1000, MySubHandler())
    with pytest.raises(ValueError):
        await sub.modify_monitored_item(999999, 2000)
    await sub.delete()


async def test_modify_monitored_item_refused_raises(opc: Opc) -> None:
    sub = await opc.opc.create_subscription(1000, MySubHandler())
    handle = await sub.subscribe_data_change(opc.opc.get_node(ua.NodeIds.Server_ServerStatus_CurrentTime))
    params = ua.DeleteMonitoredItemsParameters(SubscriptionId=sub.subscription_id, MonitoredItemIds=[handle])
    await sub.server.delete_monitored_items(params)
    with pytest.raises(ua.uaerrors.BadMonitoredItemIdInvalid):
        await sub.modify_monitored_item(handle, 2000)
    await sub.delete()


async def test_create_delete_subscription(opc):
    o = opc.opc.nodes.objects
    v = await o.add_variable(3, "SubscriptionVariable4", [1, 2, 3])
    sub = await opc.opc.create_subscription(100, MySubHandler())
    handle = await sub.subscribe_data_change(v)
    await sleep(0.1)
    await sub.unsubscribe(handle)
    await sub.delete()
    await opc.opc.delete_nodes([v])


async def test_unsubscribe_two_objects_simultaneously(opc):
    """
    Test the subscription/unsub. of the `ServerStatus_StartTime` and `ServerStatus_State` objects.
    Unsubscribe from both Nodes simultaneously.
    """
    handler = MySubHandler2(limit=1)
    nodes = [
        opc.opc.get_node(ua.NodeIds.Server_ServerStatus_StartTime),
        opc.opc.get_node(ua.NodeIds.Server_ServerStatus_State),
    ]
    sub = await opc.opc.create_subscription(100, handler)
    handles = await sub.subscribe_data_change_many(nodes, queuesize=1)
    await handler.done()
    assert handler.results[0][0] == nodes[0]
    assert handler.results[1][0] == nodes[1]
    await sub.unsubscribe_many(handles)
    await sub.delete()


async def test_unsubscribe_two_objects_consecutively(opc):
    """
    Test the subscription/unsub. of the `ServerStatus_StartTime` and `ServerStatus_State` objects.
    Unsubscribe from both Nodes consecutively.
    """
    handler = MySubHandler2(limit=1)
    nodes = [
        opc.opc.get_node(ua.NodeIds.Server_ServerStatus_StartTime),
        opc.opc.get_node(ua.NodeIds.Server_ServerStatus_State),
    ]
    sub = await opc.opc.create_subscription(100, handler)
    handles = await sub.subscribe_data_change_many(nodes, queuesize=1)
    assert isinstance(handles, list)
    await handler.done()
    for handle in handles:
        await sub.unsubscribe(handle)
    await sub.delete()


async def test_subscribe_events(opc):
    sub = await opc.opc.create_subscription(100, MySubHandler())
    handle = await sub.subscribe_events()
    await sleep(0.1)
    await sub.unsubscribe(handle)
    await sub.delete()


async def test_subscribe_events_to_wrong_node(opc):
    sub = await opc.opc.create_subscription(100, MySubHandler())
    with pytest.raises(ua.UaStatusCodeError):
        _ = await sub.subscribe_events(ua.NodeId.numeric(85))
    o = opc.opc.nodes.objects
    v = await o.add_variable(3, "VariableNoEventNofierAttribute", 4)
    with pytest.raises(ua.UaStatusCodeError):
        _ = await sub.subscribe_events(v.nodeid)
    await sub.delete()
    await opc.opc.delete_nodes([v])


async def test_get_event_attributes_from_type_node_BaseEvent(opc):
    etype = opc.opc.get_node(ua.NodeIds.BaseEventType)
    properties = await asyncua.common.events.get_event_properties_from_type_node(etype)
    assert properties is not None
    for child in await etype.get_properties():
        assert child in properties


async def test_get_event_attributes_from_type_node_AlarmConditionType(opc):
    alarmType = opc.opc.get_node(ua.NodeIds.AlarmConditionType)
    ackType = opc.opc.get_node(ua.NodeIds.AcknowledgeableConditionType)
    condType = opc.opc.get_node(ua.NodeIds.ConditionType)
    baseType = opc.opc.get_node(ua.NodeIds.BaseEventType)
    allProperties = await asyncua.common.events.get_event_properties_from_type_node(alarmType)
    assert allProperties is not None
    propertiesToCheck = await alarmType.get_properties()
    propertiesToCheck.extend(await ackType.get_properties())
    propertiesToCheck.extend(await condType.get_properties())
    propertiesToCheck.extend(await baseType.get_properties())
    for child in propertiesToCheck:
        assert child in allProperties
    allVariables = await asyncua.common.events.get_event_variables_from_type_node(alarmType)
    assert allVariables is not None
    variablesToCheck = await alarmType.get_variables()
    variablesToCheck.extend(await ackType.get_variables())
    variablesToCheck.extend(await condType.get_variables())
    variablesToCheck.extend(await baseType.get_variables())
    for child in await alarmType.get_variables():
        assert child in allVariables


async def test_get_filter(opc):
    auditType = opc.opc.get_node(ua.NodeIds.AuditEventType)
    baseType = opc.opc.get_node(ua.NodeIds.BaseEventType)
    properties = await baseType.get_properties()
    properties.extend(await auditType.get_properties())
    evfilter = await asyncua.common.events.get_filter_from_event_type([auditType])
    # Check number of elements in select clause
    assert len(evfilter.SelectClauses) == len(properties)


async def test_get_filter_from_ConditionType(opc):
    condType = opc.opc.get_node(ua.NodeIds.ConditionType)
    baseType = opc.opc.get_node(ua.NodeIds.BaseEventType)
    properties = await baseType.get_properties()
    properties.extend(await condType.get_properties())
    variables = await baseType.get_variables()
    variables.extend(await condType.get_variables())
    subproperties = []
    for var in variables:
        subproperties.extend(await var.get_properties())
    evfilter = await asyncua.common.events.get_filter_from_event_type([condType])
    # Check number of elements in select clause FIXME: broken since 1.0.5
    # assert len(evfilter.SelectClauses) == (len(properties) + len(variables) + len(subproperties) + 1)
    # Check browse path variable with property
    browsePathList = [o.BrowsePath for o in evfilter.SelectClauses if o.BrowsePath]
    browsePathEnabledState = [ua.uatypes.QualifiedName("EnabledState")]
    browsePathEnabledStateId = [ua.uatypes.QualifiedName("EnabledState"), ua.uatypes.QualifiedName("Id")]
    assert browsePathEnabledState in browsePathList
    assert browsePathEnabledStateId in browsePathList
    # Check for additional NodeId attribute, which is not directly contained in ConditionType
    assert len([o for o in evfilter.SelectClauses if o.AttributeId == ua.AttributeIds.NodeId]) == 1
    # Check some subtypes in where clause
    alarmType = opc.opc.get_node(ua.NodeIds.AlarmConditionType)
    systemType = opc.opc.get_node(ua.NodeIds.SystemOffNormalAlarmType)
    filterOperands = evfilter.WhereClause.Elements[0].FilterOperands
    operandNodeIds = [f.Value.Value for f in filterOperands if type(f) is ua.uaprotocol_auto.LiteralOperand]
    assert alarmType.nodeid in operandNodeIds
    assert systemType.nodeid in operandNodeIds
    literals = [f.Value for f in filterOperands if type(f) is ua.uaprotocol_auto.LiteralOperand]
    assert all(literal.VariantType == ua.VariantType.NodeId for literal in literals)


async def test_get_event_contains_object(opc):
    """Shelving State is a object this should be in the filter list!"""
    alarm_type = opc.opc.get_node(ua.NodeIds.AlarmConditionType)
    evfilter = await asyncua.common.events.get_filter_from_event_type([alarm_type])
    browsePathList = [o.BrowsePath for o in evfilter.SelectClauses if o.BrowsePath]
    browsePathId = [ua.QualifiedName("ShelvingState"), ua.QualifiedName("CurrentState"), ua.QualifiedName("Id")]
    assert browsePathId in browsePathList


async def test_get_filter_typedefinitionid_is_defining_type(opc):
    """Select clauses must use the EventType that introduces each field (Part 4 SimpleAttributeOperand)."""
    alarm_type = opc.opc.get_node(ua.NodeIds.AlarmConditionType)
    evfilter = await asyncua.common.events.get_filter_from_event_type([alarm_type])
    type_by_path = {
        tuple(bp.Name for bp in op.BrowsePath): op.TypeDefinitionId for op in evfilter.SelectClauses if op.BrowsePath
    }
    expected = {
        ("EventId",): ua.ObjectIds.BaseEventType,
        ("Message",): ua.ObjectIds.BaseEventType,
        ("Severity",): ua.ObjectIds.BaseEventType,
        ("ConditionName",): ua.ObjectIds.ConditionType,
        ("BranchId",): ua.ObjectIds.ConditionType,
        ("EnabledState",): ua.ObjectIds.ConditionType,
        ("EnabledState", "Id"): ua.ObjectIds.ConditionType,
        ("Quality",): ua.ObjectIds.ConditionType,
        ("Comment",): ua.ObjectIds.ConditionType,
        ("AckedState",): ua.ObjectIds.AcknowledgeableConditionType,
        ("AckedState", "Id"): ua.ObjectIds.AcknowledgeableConditionType,
        ("ConfirmedState",): ua.ObjectIds.AcknowledgeableConditionType,
        ("ActiveState",): ua.ObjectIds.AlarmConditionType,
        ("ActiveState", "Id"): ua.ObjectIds.AlarmConditionType,
        ("InputNode",): ua.ObjectIds.AlarmConditionType,
    }
    for path, type_id in expected.items():
        assert type_by_path[path] == ua.NodeId(type_id)


async def test_event_filters_from_nodeids_match_the_events_functions(opc):
    alarm_type = opc.opc.get_node(ua.NodeIds.AlarmConditionType)
    full = await opc.opc.get_event_filter([ua.NodeIds.AlarmConditionType])
    default = await opc.opc.get_default_event_filter([ua.NodeIds.AlarmConditionType], False)
    assert full == await asyncua.common.events.get_filter_from_event_type([alarm_type])
    assert default == await asyncua.common.events.get_default_filter_from_event_type([alarm_type], False)
    assert len(default.SelectClauses) < len(full.SelectClauses)


def _clause_paths(evfilter: ua.EventFilter) -> list[str]:
    return ["/".join(name.Name for name in op.BrowsePath) for op in evfilter.SelectClauses if op.BrowsePath]


async def test_default_filter_has_at_most_64_clauses_for_every_condition_type(opc):
    condition_type = opc.server.get_node(ua.NodeIds.ConditionType)
    for evtype in await asyncua.common.ua_utils.get_node_subtypes(condition_type):
        evfilter = await asyncua.common.events.get_default_filter_from_event_type([evtype], False)
        assert len(evfilter.SelectClauses) <= 64, await evtype.read_browse_name()


async def test_default_filter_selects_direct_variables_and_state_ids(opc):
    alarm_type = opc.opc.get_node(ua.NodeIds.NonExclusiveLimitAlarmType)
    paths = _clause_paths(await asyncua.common.events.get_default_filter_from_event_type([alarm_type]))
    for path in ["Severity", "LocalTime", "ConditionName", "ActiveState", "ActiveState/Id", "HighState/Id"]:
        assert path in paths
    for path in ["ActiveState/TrueState", "ShelvingState/CurrentState", "HighLimit", "MaxTimeShelved"]:
        assert path not in paths
    assert len(paths) == len(set(paths))


async def test_default_filter_selects_custom_event_fields(opc):
    etype = await opc.server.create_custom_event_type(
        2,
        "MyDefaultFilterEvent",
        ua.NodeIds.AlarmConditionType,
        [("PropertyNum", ua.VariantType.Float), ("PropertyString", ua.VariantType.String)],
    )
    paths = _clause_paths(await asyncua.common.events.get_default_filter_from_event_type([etype]))
    assert "PropertyNum" in paths
    assert "PropertyString" in paths
    assert "AckedState/Id" in paths
    await opc.server.delete_nodes([etype])


async def test_get_event_from_type_node_CustomEvent(opc):
    etype = await opc.server.create_custom_event_type(
        2,
        "MyEvent",
        ua.NodeIds.AuditEventType,
        [("PropertyNum", ua.VariantType.Float), ("PropertyString", ua.VariantType.String)],
    )
    properties = await asyncua.common.events.get_event_properties_from_type_node(etype)
    assert properties is not None
    for child in await opc.opc.get_node(ua.NodeIds.BaseEventType).get_properties():
        assert child in properties
    for child in await opc.opc.get_node(ua.NodeIds.AuditEventType).get_properties():
        assert child in properties
    for child in await opc.opc.get_node(etype.nodeid).get_properties():
        assert child in properties
    assert await etype.get_child_from_string("2:PropertyNum") in properties
    assert await etype.get_child_from_string("2:PropertyString") in properties
    await opc.opc.delete_nodes([etype])


async def test_events_default(opc):
    evgen = await opc.server.get_event_generator()
    myhandler = MySubHandler()
    sub = await opc.opc.create_subscription(100, myhandler)
    handle = await sub.subscribe_events()
    tid = datetime.now(UTC)
    msg = "this is my msg "
    await evgen.trigger(tid, msg)
    ev = await myhandler.result()
    assert ev is not None  # we did not receive event
    assert ua.NodeIds.BaseEventType == ev.EventType
    assert 1 == ev.Severity
    assert (await opc.opc.nodes.server.read_browse_name()).Name == ev.SourceName
    assert opc.opc.nodes.server.nodeid == ev.SourceNode
    assert msg == ev.Message.Text
    assert tid == ev.Time
    await sub.unsubscribe(handle)
    await sub.delete()


async def test_events_unselected_fields_are_none(opc):
    evgen = await opc.server.get_event_generator(ua.NodeIds.AlarmConditionType)
    myhandler = MySubHandler()
    sub = await opc.opc.create_subscription(100, myhandler)
    handle = await sub.subscribe_events()
    evgen.event.Severity = 300
    await evgen.trigger(message="alarm")
    ev = await myhandler.result()
    assert isinstance(ev, AlarmCondition)
    assert ev.EventType == ua.NodeIds.AlarmConditionType
    assert ev.Severity == 300
    assert ev.Message.Text == "alarm"
    assert ev.ActiveState is None
    assert getattr(ev, "AckedState/Id") is None
    await sub.unsubscribe(handle)
    await sub.delete()


async def test_events_MyObject(opc):
    objects = opc.server.nodes.objects
    o = await objects.add_object(3, "MyObject")
    evgen = await opc.server.get_event_generator(emitting_node=o.nodeid)
    myhandler = MySubHandler()
    sub = await opc.opc.create_subscription(100, myhandler)
    handle = await sub.subscribe_events(o.nodeid)
    tid = datetime.now(UTC)
    msg = "this is my msg "
    await evgen.trigger(tid, msg)
    ev = await myhandler.result()
    assert ev is not None  # we did not receive event
    assert ua.NodeIds.BaseEventType == ev.EventType
    assert 1 == ev.Severity
    assert "MyObject" == ev.SourceName
    assert o.nodeid == ev.SourceNode
    assert msg == ev.Message.Text
    assert tid == ev.Time
    await sub.unsubscribe(handle)
    await sub.delete()
    await opc.opc.delete_nodes([o])


async def test_events_wrong_source(opc):
    objects = opc.server.nodes.objects
    o = await objects.add_object(3, "MyObject")
    evgen = await opc.server.get_event_generator(emitting_node=o.nodeid)
    myhandler = MySubHandler()
    sub = await opc.opc.create_subscription(100, myhandler)
    handle = await sub.subscribe_events()
    tid = datetime.now(UTC)
    msg = "this is my msg "
    await evgen.trigger(tid, msg)
    with pytest.raises(TimeoutError):  # we should not receive event
        _ = await myhandler.result()
    await sub.unsubscribe(handle)
    await sub.delete()
    await opc.opc.delete_nodes([o])


async def test_events_of_type_filter_includes_subtypes(opc):
    base = await opc.server.get_event_generator()
    alarm = await opc.server.get_event_generator(ua.NodeIds.ExclusiveLevelAlarmType)
    efilter = await opc.opc.get_event_filter([ua.NodeIds.BaseEventType], where_clause_generation=False)
    alarm_type = ua.LiteralOperand(Value=ua.Variant(ua.NodeIds.AlarmConditionType, ua.VariantType.NodeId))
    efilter.WhereClause.Elements.append(ua.ContentFilterElement(ua.FilterOperator.OfType, [alarm_type]))
    myhandler = MySubHandler()
    sub = await opc.opc.create_subscription(100, myhandler)
    handle = await sub.subscribe_events_with_filter(ua.NodeIds.Server, efilter)
    await base.trigger(message="not an alarm")
    await alarm.trigger(message="level is too high")
    ev = await myhandler.result()
    assert ev.EventType == ua.NodeIds.ExclusiveLevelAlarmType
    assert ev.Message.Text == "level is too high"
    await sub.unsubscribe(handle)
    await sub.delete()


async def test_events_CustomEvent(opc):
    etype = await opc.server.create_custom_event_type(
        2,
        "MyEvent",
        ua.NodeIds.BaseEventType,
        [("PropertyNum", ua.VariantType.Float), ("PropertyString", ua.VariantType.String)],
    )
    evgen = await opc.server.get_event_generator(etype.nodeid)
    myhandler = MySubHandler()
    sub = await opc.opc.create_subscription(100, myhandler)
    handle = await sub.subscribe_events(evtypes=[etype.nodeid])
    propertynum = 2
    propertystring = "This is my test"
    evgen.event.PropertyNum = propertynum
    evgen.event.PropertyString = propertystring
    serverity = 500
    evgen.event.Severity = serverity
    tid = datetime.now(UTC)
    msg = "this is my msg "
    await evgen.trigger(tid, msg)
    ev = await myhandler.result()
    assert ev is not None  # we did not receive event
    assert etype.nodeid == ev.EventType
    assert serverity == ev.Severity
    assert (await opc.opc.nodes.server.read_browse_name()).Name == ev.SourceName
    assert opc.opc.nodes.server.nodeid == ev.SourceNode
    assert msg == ev.Message.Text
    assert tid == ev.Time
    assert propertynum == ev.PropertyNum
    assert propertystring == ev.PropertyString
    await sub.unsubscribe(handle)
    await sub.delete()
    await opc.opc.delete_nodes([etype])


async def test_events_CustomEvent_CustomFilter(opc):
    etype = await opc.server.create_custom_event_type(
        2,
        "MyEventCustom",
        ua.NodeIds.ProgramTransitionAuditEventType,
        [("NodeId", ua.VariantType.NodeId), ("PropertyString", ua.VariantType.String)],
    )
    # Create Custom Event filter including AttributeId.NodeId
    efilter = ua.EventFilter()
    browsePathes = [
        [ua.uatypes.QualifiedName("PropertyString", 2)],
        [ua.uatypes.QualifiedName("Transition"), ua.uatypes.QualifiedName("Id")],
        [ua.uatypes.QualifiedName("Message")],
        [ua.uatypes.QualifiedName("EventType")],
    ]
    # SelectClause
    for bp in browsePathes:
        op = ua.SimpleAttributeOperand()
        op.AttributeId = ua.AttributeIds.Value
        op.BrowsePath = bp
        efilter.SelectClauses.append(op)
    op = ua.SimpleAttributeOperand()  # For NodeId
    op.AttributeId = ua.AttributeIds.NodeId
    op.TypeDefinitionId = ua.NodeIds.BaseEventType
    efilter.SelectClauses.append(op)
    # WhereClause
    el = ua.ContentFilterElement()
    el.FilterOperator = ua.FilterOperator.OfType
    op = ua.LiteralOperand()
    op.Value = ua.Variant.from_python(etype.nodeid)  # Define type
    el.FilterOperands.append(op)
    efilter.WhereClause.Elements.append(el)
    # Create Subscription
    myhandler = MySubHandler()
    sub = await opc.opc.create_subscription(100, myhandler)
    handle = await sub.subscribe_events_with_filter(ua.NodeIds.Server, efilter)
    # Create Custom Event
    evgen = await opc.server.get_event_generator(etype.nodeid)
    propertystring = "This is my test"
    msg = "this is my msg "
    myNodeId = ua.NodeId(8)
    transId = ua.NodeId(99)
    evgen.event.PropertyString = propertystring
    evgen.event.Message = ua.LocalizedText(msg)
    evgen.event.NodeId = myNodeId
    setattr(evgen.event, "Transition/Id", transId)
    # Fire Custom Event
    await evgen.trigger()
    ev = await myhandler.result()
    # Perform tests
    assert ev is not None  # we did not receive event
    assert etype.nodeid == ev.EventType
    assert msg == ev.Message.Text
    assert propertystring == ev.PropertyString
    assert myNodeId == ev.NodeId
    assert transId == getattr(ev, "Transition/Id")
    await sub.unsubscribe(handle)
    await sub.delete()
    await opc.opc.delete_nodes([etype])


async def test_events_where_clause_on_a_nested_field(opc):
    evgen = await opc.server.get_event_generator(ua.NodeIds.ExclusiveLevelAlarmType)
    efilter = await opc.opc.get_event_filter([ua.NodeIds.ExclusiveLevelAlarmType], where_clause_generation=False)
    active_id = ua.SimpleAttributeOperand(
        TypeDefinitionId=ua.NodeIds.AlarmConditionType,
        BrowsePath=[ua.QualifiedName("ActiveState"), ua.QualifiedName("Id")],
        AttributeId=ua.AttributeIds.Value,
    )
    active = ua.LiteralOperand(Value=ua.Variant(True, ua.VariantType.Boolean))
    efilter.WhereClause.Elements.append(ua.ContentFilterElement(ua.FilterOperator.Equals, [active_id, active]))
    myhandler = MySubHandler()
    sub = await opc.opc.create_subscription(100, myhandler)
    handle = await sub.subscribe_events_with_filter(ua.NodeIds.Server, efilter)
    setattr(evgen.event, "ActiveState/Id", False)
    await evgen.trigger(message="level is back to normal")
    setattr(evgen.event, "ActiveState/Id", True)
    await evgen.trigger(message="level is too high")
    ev = await myhandler.result()
    assert ev.Message.Text == "level is too high"
    await sub.unsubscribe(handle)
    await sub.delete()


async def test_events_CustomEvent_MyObject(opc):
    objects = opc.server.nodes.objects
    o = await objects.add_object(3, "MyObject")
    etype = await opc.server.create_custom_event_type(
        2,
        "MyEvent",
        ua.NodeIds.BaseEventType,
        [("PropertyNum", ua.VariantType.Float), ("PropertyString", ua.VariantType.String)],
    )
    evgen = await opc.server.get_event_generator(etype.nodeid, emitting_node=o.nodeid)
    myhandler = MySubHandler()
    sub = await opc.opc.create_subscription(100, myhandler)
    handle = await sub.subscribe_events(o.nodeid, [etype.nodeid])
    propertynum = 2
    propertystring = "This is my test"
    evgen.event.PropertyNum = propertynum
    evgen.event.PropertyString = propertystring
    tid = datetime.now(UTC)
    msg = "this is my msg "
    await evgen.trigger(tid, msg)
    ev = await myhandler.result()
    assert ev is not None  # we did not receive event
    assert etype.nodeid == ev.EventType
    assert 1 == ev.Severity
    assert "MyObject" == ev.SourceName
    assert o.nodeid == ev.SourceNode
    assert msg == ev.Message.Text
    assert tid == ev.Time
    assert propertynum == ev.PropertyNum
    assert propertystring == ev.PropertyString
    await sub.unsubscribe(handle)
    await sub.delete()
    await opc.opc.delete_nodes([etype, o])


async def test_several_different_events(opc):
    objects = opc.server.nodes.objects
    o = await objects.add_object(3, "MyObject")
    etype1 = await opc.server.create_custom_event_type(
        2,
        "MyEvent1",
        ua.NodeIds.BaseEventType,
        [("PropertyNum", ua.VariantType.Float), ("PropertyString", ua.VariantType.String)],
    )
    evgen1 = await opc.server.get_event_generator(etype1.nodeid, o.nodeid)
    etype2 = await opc.server.create_custom_event_type(
        2,
        "MyEvent2",
        ua.NodeIds.BaseEventType,
        [("PropertyNum", ua.VariantType.Float), ("PropertyString", ua.VariantType.String)],
    )
    evgen2 = await opc.server.get_event_generator(etype2.nodeid, o.nodeid)
    myhandler = MySubHandler2()
    sub = await opc.opc.create_subscription(100, myhandler)
    handle = await sub.subscribe_events(o.nodeid, [etype1.nodeid])
    propertynum1 = 1
    propertystring1 = "This is my test 1"
    evgen1.event.PropertyNum = propertynum1
    evgen1.event.PropertyString = propertystring1
    propertynum2 = 2
    propertystring2 = "This is my test 2"
    evgen2.event.PropertyNum = propertynum2
    evgen2.event.PropertyString = propertystring2
    for i in range(3):
        await evgen1.trigger()
        await evgen2.trigger()
    await sleep(1)  # ToDo: replace
    assert 3 == len(myhandler.results)
    ev = myhandler.results[-1]
    assert etype1.nodeid == ev.EventType
    handle = await sub.subscribe_events(o.nodeid, [etype2.nodeid])
    for i in range(4):
        await evgen1.trigger()
        await evgen2.trigger()
    await sleep(1)  # ToDo: replace
    ev1s = [ev for ev in myhandler.results if ev.EventType == etype1.nodeid]
    ev2s = [ev for ev in myhandler.results if ev.EventType == etype2.nodeid]
    assert 11 == len(myhandler.results)
    assert 4 == len(ev2s)
    assert 7 == len(ev1s)
    await sub.unsubscribe(handle)
    await sub.delete()
    await opc.opc.delete_nodes([etype1, etype2])
    await opc.opc.delete_nodes([o])


async def test_several_different_events_2(opc):
    objects = opc.server.nodes.objects
    o = await objects.add_object(3, "MyObject")
    etype1 = await opc.server.create_custom_event_type(
        2,
        "MyEvent1",
        ua.NodeIds.BaseEventType,
        [("PropertyNum", ua.VariantType.Float), ("PropertyString", ua.VariantType.String)],
    )
    evgen1 = await opc.server.get_event_generator(etype1.nodeid, o.nodeid)
    etype2 = await opc.server.create_custom_event_type(
        2,
        "MyEvent2",
        ua.NodeIds.BaseEventType,
        [("PropertyNum2", ua.VariantType.Float), ("PropertyString", ua.VariantType.String)],
    )
    evgen2 = await opc.server.get_event_generator(etype2.nodeid, o.nodeid)
    etype3 = await opc.server.create_custom_event_type(
        2,
        "MyEvent3",
        ua.NodeIds.BaseEventType,
        [("PropertyNum3", ua.VariantType.Float), ("PropertyString", ua.VariantType.String)],
    )
    evgen3 = await opc.server.get_event_generator(etype3.nodeid, o.nodeid)
    myhandler = MySubHandler2()
    sub = await opc.opc.create_subscription(100, myhandler)
    handle = await sub.subscribe_events(o.nodeid, [etype1.nodeid, etype3.nodeid])
    propertynum1 = 1
    propertystring1 = "This is my test 1"
    evgen1.event.PropertyNum = propertynum1
    evgen1.event.PropertyString = propertystring1
    propertynum2 = 2
    propertystring2 = "This is my test 2"
    evgen2.event.PropertyNum2 = propertynum2
    evgen2.event.PropertyString = propertystring2
    propertynum3 = 3
    propertystring3 = "This is my test 3"
    evgen3.event.PropertyNum3 = propertynum3
    evgen3.event.PropertyString = propertystring3
    for i in range(3):
        await evgen1.trigger()
        await evgen2.trigger()
        await evgen3.trigger()
    evgen3.event.PropertyNum3 = 9999
    await evgen3.trigger()
    await sleep(1)
    ev1s = [ev for ev in myhandler.results if ev.EventType == etype1.nodeid]
    ev2s = [ev for ev in myhandler.results if ev.EventType == etype2.nodeid]
    ev3s = [ev for ev in myhandler.results if ev.EventType == etype3.nodeid]
    assert 7 == len(myhandler.results)
    assert 3 == len(ev1s)
    assert 0 == len(ev2s)
    assert 4 == len(ev3s)
    assert propertynum1 == ev1s[0].PropertyNum
    assert propertynum3 == ev3s[0].PropertyNum3
    assert 9999 == ev3s[-1].PropertyNum3
    assert ev1s[0].PropertyNum3 is None
    await sub.unsubscribe(handle)
    await sub.delete()
    await opc.opc.delete_nodes([etype1, etype2, etype3])
    await opc.opc.delete_nodes([o])


async def test_internal_server_subscription(opc):
    """
    Test that an internal server subscription is handled correctly when
    data of a node changes (by external client and internally).
    """
    sub_handler = MySubHandler2()
    uri = "http://examples.freeopcua.github.io"
    idx = await opc.server.register_namespace(uri)
    objects = opc.server.nodes.objects
    sub_obj = await objects.add_object(idx, "SubTestObject")
    sub_var = await sub_obj.add_variable(idx, "SubTestVariable", 0)
    sub = await opc.server.create_subscription(1, sub_handler)
    # Server subscribes to own variable data changes
    await sub.subscribe_data_change(sub_var)
    client_var = await opc.opc.nodes.objects.get_child_from_string(f"{idx}:SubTestObject/{idx}:SubTestVariable")
    for i in range(10):
        await client_var.write_value(i)
        await asyncio.sleep(0.01)
    assert [v for n, v in sub_handler.results] == list(range(10))
    internal_sub = opc.server.iserver.subscription_service.subscriptions[sub.subscription_id]
    # Check that the results are not left un-acknowledged on internal Server Subscriptions.
    assert len(internal_sub._not_acknowledged_results) == 0
    await opc.opc.delete_nodes([sub_obj])
    await sub.delete()


@pytest.mark.parametrize("opc", ["client"], indirect=True)
async def test_maxkeepalive_count(opc, mocker):
    sub_handler = MySubHandler()
    client, _server = opc

    period = 1
    max_keepalive_count = client.get_keepalive_count(period)
    mock_period = 500
    mock_max_keepalive_count = client.get_keepalive_count(mock_period)

    mock_response = ua.CreateSubscriptionResult(
        SubscriptionId=78,
        RevisedPublishingInterval=mock_period,
        RevisedLifetimeCount=10000,
        RevisedMaxKeepAliveCount=2700,
    )
    mock_create_subscription = mocker.patch.object(
        client.uaclient.session, "create_subscription", new=AsyncMock(return_value=mock_response)
    )
    mock_update_subscription = mocker.patch.object(client.uaclient.session, "update_subscription", new=AsyncMock())

    sub = await client.create_subscription(period, sub_handler)
    assert sub.parameters.RequestedMaxKeepAliveCount == mock_max_keepalive_count
    assert mock_max_keepalive_count != max_keepalive_count
    # mock point to the object at its finale state,
    # here the subscription params have already been updated
    mock_create_subscription.assert_awaited_with(
        ua.CreateSubscriptionParameters(
            RequestedPublishingInterval=mock_period,
            RequestedLifetimeCount=10000,
            RequestedMaxKeepAliveCount=mock_max_keepalive_count,
            MaxNotificationsPerPublish=10000,
            PublishingEnabled=True,
            Priority=0,
        ),
        callback=mocker.ANY,
    )
    mock_update_subscription.assert_awaited_with(
        ua.ModifySubscriptionParameters(
            SubscriptionId=78,
            RequestedPublishingInterval=mock_period,
            RequestedLifetimeCount=10000,
            RequestedMaxKeepAliveCount=mock_max_keepalive_count,
            MaxNotificationsPerPublish=10000,
        )
    )

    # we don't update when sub params == revised params
    mock_update_subscription.reset_mock()
    mock_create_subscription.reset_mock()
    sub = await client.create_subscription(mock_period, sub_handler)
    mock_update_subscription.assert_not_called()


@pytest.mark.parametrize("opc", ["client"], indirect=True)
async def test_publish_without_subscription(opc):
    assert opc.server.iserver.subscription_service.subscriptions == {}, (
        "Some prior test has left subscriptions on the server"
    )
    with pytest.raises(ua.UaStatusCodeError) as excinfo:
        _ = await opc.opc.uaclient.session.publish([])
    assert excinfo.value.code == ua.StatusCodes.BadNoSubscription


@pytest.mark.parametrize("opc", ["client"], indirect=True)
async def test_too_many_publish(opc: Opc, mocker: MockerFixture) -> None:
    assert opc.server.iserver.subscription_service.subscriptions == {}, (
        "Some prior test has left subscriptions on the server"
    )
    mocker.patch.object(opc.opc.uaclient.session, "ensure_publish_loop", lambda: None)
    sub_handler = MySubHandler()
    sub = await opc.opc.create_subscription(500, sub_handler)
    try:
        requests = [asyncio.create_task(opc.opc.uaclient.session.publish([])) for _ in range(12)]
        while True:
            done, _ = await asyncio.wait(requests, timeout=5, return_when=asyncio.FIRST_COMPLETED)
            for task in sorted(done, key=requests.index):
                exception = task.exception()
                if exception is None:
                    requests.remove(task)
                    requests.append(asyncio.create_task(opc.opc.uaclient.session.publish([])))
                else:
                    assert isinstance(exception, ua.UaStatusCodeError)
                    assert exception.code == ua.StatusCodes.BadTooManyPublishRequests
                    assert task is requests[0]
                    break
            else:
                continue
            break
    finally:
        for task in requests:
            task.cancel()
        await asyncio.gather(*requests, return_exceptions=True)
        await sub.delete()


@pytest.mark.parametrize("opc", ["client"], indirect=True, scope="function")
async def test_timeout_publish(opc, mocker):
    mocker.patch.object(opc.opc.uaclient.session, "ensure_publish_loop", lambda: None)

    sub_handler = MySubHandler()
    sub = await opc.opc.create_subscription(1000, sub_handler)

    o = opc.opc.nodes.objects
    var = await o.add_variable(3, "SubVarPublishTimeout", -1)
    try:
        await sub.subscribe_data_change(var)

        protocol = opc.opc.uaclient.protocol
        assert protocol is not None

        for value in range(2):
            request = ua.PublishRequest()
            fut = protocol._send_request(request, 0.001, ua.MessageType.SecureMessage)

            done, _ = await asyncio.wait([fut], return_when=asyncio.FIRST_COMPLETED, timeout=1)
            if done:
                data = fut.result()
            else:
                await var.write_value(value)
                data = await asyncio.wait_for(fut, timeout=5)
            typeid = nodeid_from_binary(data)
            if typeid.Identifier != ua.ObjectIds.PublishResponse_Encoding_DefaultBinary:
                break
        header = struct_from_binary(ua.ResponseHeader, data)
        assert header.ServiceResult.value == ua.StatusCodes.BadTimeout
    finally:
        await sub.delete()
        await opc.opc.delete_nodes([var])


@pytest.mark.parametrize("delete_subscriptions", [True, False])
@pytest.mark.parametrize("opc", ["client"], indirect=True)
async def test_close_session_answers_pending_publish(opc, mocker, delete_subscriptions):
    client = Client(opc.opc.server_url.geturl())
    await client.connect()
    try:
        mocker.patch.object(client.uaclient.session, "ensure_publish_loop", lambda: None)
        await client.create_subscription(10000, MySubHandler())
        protocol = client.uaclient.protocol
        assert protocol is not None
        await wait_for(protocol._send_request(ua.PublishRequest(), 0), 5)
        pending = protocol._send_request(ua.PublishRequest(), 0)

        await client.uaclient.session.close_session(delete_subscriptions)

        assert pending.done()
        data = pending.result()
        assert nodeid_from_binary(data).Identifier == ua.ObjectIds.ServiceFault_Encoding_DefaultBinary
        header = struct_from_binary(ua.ResponseHeader, data)
        assert header.ServiceResult.value == ua.StatusCodes.BadSessionClosed
    finally:
        await client.disconnect()
        service = opc.server.iserver.subscription_service
        for sub in list(service.subscriptions.values()):
            await service.delete_subscriptions([sub.data.SubscriptionId], sub.session_id)


@pytest.mark.parametrize("opc", ["client"], indirect=True)
async def test_subscription_lifetime_count_is_clamped(opc):
    """Server must cap RequestedLifetimeCount so an orphaned subscription cannot live forever."""
    cap = opc.server.iserver.max_lifetime_count
    sub = await opc.opc.create_subscription_with_params(
        ua.CreateSubscriptionParameters(
            RequestedPublishingInterval=100,
            RequestedLifetimeCount=cap * 100,
            RequestedMaxKeepAliveCount=10,
            MaxNotificationsPerPublish=10,
            PublishingEnabled=True,
            Priority=0,
        )
    )
    try:
        internal = opc.server.iserver.subscription_service.subscriptions[sub.subscription_id]
        assert internal.data.RevisedLifetimeCount == cap
    finally:
        await sub.delete()


@pytest.mark.parametrize("opc", ["client"], indirect=True)
async def test_create_subscription_rejected_past_cap(opc):
    """CreateSubscription must return BadTooManySubscriptions past iserver.max_subscriptions."""
    iserver = opc.server.iserver
    original_cap = iserver.max_subscriptions
    iserver.max_subscriptions = 1
    sub = await opc.opc.create_subscription(50)
    try:
        with pytest.raises(ua.UaStatusCodeError) as exc:
            await opc.opc.create_subscription(50)
        assert exc.value.code == ua.StatusCodes.BadTooManySubscriptions
    finally:
        iserver.max_subscriptions = original_cap
        await sub.delete()


class _FakeSession:
    def __init__(self, create_items):
        self._create_items = create_items
        self.recreated_with = []

    async def create_subscription(self, parameters, callback):
        result = ua.CreateSubscriptionResult()
        result.SubscriptionId = 7
        result.RevisedPublishingInterval = parameters.RequestedPublishingInterval
        result.RevisedLifetimeCount = parameters.RequestedLifetimeCount
        result.RevisedMaxKeepAliveCount = parameters.RequestedMaxKeepAliveCount
        return result

    async def create_monitored_items(self, parameters):
        return await self._create_items(parameters)


def _make_subscription(session) -> Subscription:
    params = ua.CreateSubscriptionParameters()
    params.RequestedPublishingInterval = 100
    params.RequestedLifetimeCount = 3000
    params.RequestedMaxKeepAliveCount = 1000
    return Subscription(session, params, MySubHandler())


def _item_request(client_handle: int) -> ua.MonitoredItemCreateRequest:
    mir = ua.MonitoredItemCreateRequest()
    mir.ItemToMonitor = ua.ReadValueId()
    mir.ItemToMonitor.NodeId = ua.NodeId(85, 0)
    mir.ItemToMonitor.AttributeId = ua.AttributeIds.Value
    mir.MonitoringMode = ua.MonitoringMode.Reporting
    mir.RequestedParameters = ua.MonitoringParameters()
    mir.RequestedParameters.ClientHandle = client_handle
    return mir


async def test_failed_create_monitored_items_leaves_no_items():
    async def failing(params):
        raise ua.UaStatusCodeError(ua.StatusCodes.BadSubscriptionIdInvalid)

    session = _FakeSession(failing)
    sub = _make_subscription(session)
    await sub.init()

    with pytest.raises(ua.UaStatusCodeError):
        await sub.create_monitored_items([_item_request(201)])

    assert sub._monitored_items == {}


async def test_recreate_completes_while_a_create_call_is_stuck():
    release = asyncio.Event()
    calls = []

    async def first_call_hangs(params):
        calls.append(params)
        if len(calls) == 1:
            await release.wait()
        return [ua.MonitoredItemCreateResult() for _ in params.ItemsToCreate]

    session = _FakeSession(first_call_hangs)
    sub = _make_subscription(session)
    await sub.init()

    stuck = asyncio.create_task(sub.create_monitored_items([_item_request(201)]))
    await asyncio.sleep(0)

    await asyncio.wait_for(sub.recreate(), timeout=3)

    release.set()
    with pytest.raises(ua.UaStatusCodeError):
        await stuck
    assert sub._monitored_items == {}, "the stale call leaves nothing behind"


async def test_recreate_does_not_adopt_items_of_a_failing_call():
    release = asyncio.Event()

    async def scripted(params):
        if not release.is_set():
            await release.wait()
            raise ua.UaStatusCodeError(ua.StatusCodes.BadSubscriptionIdInvalid)
        session.recreated_with.append([mi.RequestedParameters.ClientHandle for mi in params.ItemsToCreate])
        return [ua.MonitoredItemCreateResult() for _ in params.ItemsToCreate]

    session = _FakeSession(scripted)
    sub = _make_subscription(session)
    await sub.init()

    doomed = asyncio.create_task(sub.create_monitored_items([_item_request(201)]))
    await asyncio.sleep(0)
    recreate = asyncio.create_task(sub.recreate())
    await asyncio.sleep(0)
    release.set()

    with pytest.raises(ua.UaStatusCodeError):
        await doomed
    await recreate

    assert sub._monitored_items == {}
    assert session.recreated_with in ([], [[]])


async def test_create_subscription_with_params(opc):
    params = ua.CreateSubscriptionParameters(
        RequestedPublishingInterval=100,
        RequestedLifetimeCount=3000,
        RequestedMaxKeepAliveCount=10,
        MaxNotificationsPerPublish=0,
        PublishingEnabled=True,
        Priority=0,
    )
    sub = await opc.opc.create_subscription_with_params(params)
    try:
        assert sub.subscription_id is not None
        assert sub.parameters is params
    finally:
        await sub.delete()


@pytest.mark.parametrize("opc", ["client"], indirect=True)
async def test_recreate_restores_the_current_monitored_item_settings(opc: Opc, mocker: MockerFixture) -> None:
    var = await opc.opc.nodes.objects.add_variable(3, "RecreatedItem", [1.0, 2.0, 3.0])
    request = ua.MonitoredItemCreateRequest(
        ItemToMonitor=ua.ReadValueId(var.nodeid, ua.AttributeIds.Value, "0:1"),
        MonitoringMode=ua.MonitoringMode.Reporting,
        RequestedParameters=ua.MonitoringParameters(ClientHandle=1, QueueSize=5, DiscardOldest=False),
    )
    async with await opc.opc.create_subscription(100) as sub:
        [handle] = await sub.create_monitored_items([request])
        assert isinstance(handle, int)
        await sub.modify_monitored_item(handle, 500, new_queuesize=7, mod_filter_val=20)
        await sub.set_monitoring_mode(ua.MonitoringMode.Sampling)
        create = mocker.spy(sub.server, "create_monitored_items")
        await sub.recreate()
        [recreated] = create.call_args.args[0].ItemsToCreate
    assert recreated.ItemToMonitor.IndexRange == "0:1"
    assert recreated.MonitoringMode == ua.MonitoringMode.Sampling
    parameters = recreated.RequestedParameters
    assert (parameters.SamplingInterval, parameters.QueueSize, parameters.DiscardOldest) == (500, 7, False)
    assert parameters.Filter.DeadbandValue == 20
    await opc.opc.delete_nodes([var])


@pytest.mark.parametrize("deadbandtype", [ua.DeadbandType.Absolute, ua.DeadbandType.Percent])
async def test_modify_monitored_item_keeps_the_deadband_type(opc: Opc, deadbandtype: ua.DeadbandType) -> None:
    var = await opc.opc.nodes.objects.add_variable(3, "ModifiedDeadbandType", 1.0)
    await var.add_property(0, "EURange", ua.Range(0.0, 100.0))
    async with await opc.opc.create_subscription(100, MySubHandler()) as sub:
        handle = await sub.deadband_monitor(var, 10.0, deadbandtype=deadbandtype)
        await sub.modify_monitored_item(handle, 100, mod_filter_val=20)
        [item] = sub._monitored_items.values()
        assert isinstance(item.mfilter, ua.DataChangeFilter)
        assert (item.mfilter.DeadbandType, item.mfilter.DeadbandValue) == (deadbandtype, 20)
    await opc.opc.delete_nodes([var], recursive=True)


_FilterNotification = ua.MonitoredItemNotification | ua.EventFieldList


class _FilterSuitabilityHandler:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[_FilterNotification] = asyncio.Queue()
        self.handles: list[int] = []

    async def __call__(self, result: ua.PublishResult) -> None:
        for data in result.NotificationMessage.NotificationData or []:
            if isinstance(data, ua.DataChangeNotification):
                for item in data.MonitoredItems:
                    self.handles.append(item.ClientHandle)
                    await self.queue.put(item)
            elif isinstance(data, ua.EventNotificationList):
                for item in data.Events:
                    self.handles.append(item.ClientHandle)
                    await self.queue.put(item)


class _FilterSuitabilitySubscription:
    def __init__(self, sub_id: int, handler: _FilterSuitabilityHandler, server: Server, client: Client) -> None:
        self.sub_id = sub_id
        self.handler = handler
        self.server = server
        self.client = client

    @property
    def service(self) -> MonitoredItemService:
        return self.server.iserver.subscription_service.subscriptions[self.sub_id].monitored_item_srv

    async def create(self, items: list[ua.MonitoredItemCreateRequest]) -> list[ua.MonitoredItemCreateResult]:
        params = ua.CreateMonitoredItemsParameters(
            SubscriptionId=self.sub_id,
            TimestampsToReturn=ua.TimestampsToReturn.Both,
            ItemsToCreate=items,
        )
        try:
            return await self.client.uaclient.create_monitored_items(params)
        except ua.UaStatusCodeError as exc:
            status = ua.StatusCode(exc.code).name if isinstance(exc.code, int) else str(exc)
            committed = [m.client_handle for m in self.service._monitored_items.values()]
            pytest.fail(
                f"CreateMonitoredItems raised ServiceFault {status} instead of per-item statuses; "
                f"committed client handles on server: {committed}"
            )

    async def next_notification(self, handle: int, timeout: float = 5.0) -> _FilterNotification:
        async with asyncio.timeout(timeout):
            while True:
                notif = await self.handler.queue.get()
                if notif.ClientHandle == handle:
                    return notif


class _FilterSuitabilityEnv:
    def __init__(
        self,
        server: Server,
        client: Client,
        var: Node,
        event_node: Node,
        evgen: EventGenerator,
        sub: _FilterSuitabilitySubscription,
    ) -> None:
        self.server = server
        self.client = client
        self.var = var
        self.event_node = event_node
        self.evgen = evgen
        self.sub = sub


@pytest.fixture(scope="module")
async def filter_suitability_server() -> AsyncIterator[Server]:
    srv = Server()
    await srv.init()
    srv.set_endpoint(f"opc.tcp://127.0.0.1:{find_free_port()}/")
    await srv.start()
    try:
        yield srv
    finally:
        await srv.stop()


@pytest.fixture(scope="module")
async def filter_suitability_client(filter_suitability_server: Server) -> AsyncIterator[Client]:
    clt = Client(f"opc.tcp://127.0.0.1:{filter_suitability_server.endpoint.port}/", timeout=10)
    await clt.connect()
    try:
        yield clt
    finally:
        await clt.disconnect()


@pytest.fixture
async def filter_suitability_env(
    filter_suitability_server: Server, filter_suitability_client: Client
) -> AsyncIterator[_FilterSuitabilityEnv]:
    var = await filter_suitability_server.nodes.objects.add_variable(3, "FilterSuitabilityVar", 1.0)
    await var.set_writable()
    event_node = await filter_suitability_server.nodes.objects.add_object(3, "FilterSuitabilityEventSource")
    await event_node.set_event_notifier([ua.EventNotifier.SubscribeToEvents])
    evgen = await filter_suitability_server.get_event_generator(emitting_node=event_node.nodeid)
    handler = _FilterSuitabilityHandler()
    sub_params = ua.CreateSubscriptionParameters(
        RequestedPublishingInterval=50.0,
        RequestedLifetimeCount=1000,
        RequestedMaxKeepAliveCount=10,
        MaxNotificationsPerPublish=0,
        PublishingEnabled=True,
    )
    created = await filter_suitability_client.uaclient.create_subscription(sub_params, handler)
    sub = _FilterSuitabilitySubscription(
        created.SubscriptionId, handler, filter_suitability_server, filter_suitability_client
    )
    env = _FilterSuitabilityEnv(filter_suitability_server, filter_suitability_client, var, event_node, evgen, sub)
    try:
        yield env
    finally:
        await filter_suitability_client.uaclient.delete_subscriptions([created.SubscriptionId])
        await filter_suitability_server.delete_nodes([var, event_node], recursive=True)


def _filter_suitability_item(
    nodeid: ua.NodeId, attr: int, handle: int, flt: Any = None
) -> ua.MonitoredItemCreateRequest:
    return ua.MonitoredItemCreateRequest(
        ItemToMonitor=ua.ReadValueId(NodeId=nodeid, AttributeId=attr),
        MonitoringMode=ua.MonitoringMode.Reporting,
        RequestedParameters=ua.MonitoringParameters(
            ClientHandle=handle, SamplingInterval=50.0, QueueSize=10, DiscardOldest=True, Filter=flt
        ),
    )


def _filter_suitability_message_and_severity_filter(min_severity: int | None = None) -> ua.EventFilter:
    msg_op = ua.SimpleAttributeOperand(
        TypeDefinitionId=ua.NodeIds.BaseEventType,
        BrowsePath=[ua.QualifiedName("Message")],
        AttributeId=ua.AttributeIds.Value,
    )
    sev_op = ua.SimpleAttributeOperand(
        TypeDefinitionId=ua.NodeIds.BaseEventType,
        BrowsePath=[ua.QualifiedName("Severity")],
        AttributeId=ua.AttributeIds.Value,
    )
    efilter = ua.EventFilter(SelectClauses=[msg_op, sev_op])
    if min_severity is not None:
        literal = ua.LiteralOperand(Value=ua.Variant(min_severity, ua.VariantType.UInt16))
        efilter.WhereClause.Elements.append(
            ua.ContentFilterElement(ua.FilterOperator.GreaterThanOrEqual, [sev_op, literal])
        )
    return efilter


async def test_filter_suitability_event_filter_on_value_item(filter_suitability_env: _FilterSuitabilityEnv) -> None:
    env = filter_suitability_env
    aspace = env.server.iserver.aspace
    callbacks_before = set(aspace._handle_to_attribute_map)
    bad = _filter_suitability_item(env.var.nodeid, ua.AttributeIds.Value, 101, ua.EventFilter())
    good = _filter_suitability_item(
        env.var.nodeid, ua.AttributeIds.Value, 102, ua.DataChangeFilter(Trigger=ua.DataChangeTrigger.StatusValue)
    )

    results = await env.sub.create([bad, good])

    assert len(results) == 2
    assert results[0].StatusCode == ua.StatusCode(ua.StatusCodes.BadFilterNotAllowed)
    assert not results[0].StatusCode.is_good()
    assert results[1].StatusCode.is_good()

    mis = env.sub.service
    assert mis.monitored_item_ids() == [results[1].MonitoredItemId]
    assert results[0].MonitoredItemId not in mis._monitored_items
    assert [m.client_handle for m in mis._monitored_items.values()] == [102]
    assert len(mis._monitored_datachange) == 1
    assert set(aspace._handle_to_attribute_map) - callbacks_before == set(mis._monitored_datachange)

    initial = await env.sub.next_notification(102)
    assert isinstance(initial, ua.MonitoredItemNotification)
    assert initial.Value.Value.Value == 1.0

    await env.client.get_node(env.var.nodeid).write_value(2.5)
    updated = await env.sub.next_notification(102)
    assert isinstance(updated, ua.MonitoredItemNotification)
    assert updated.Value.Value.Value == 2.5
    assert 101 not in env.sub.handler.handles


async def test_filter_suitability_data_change_filter_on_event_notifier_item(
    filter_suitability_env: _FilterSuitabilityEnv,
) -> None:
    env = filter_suitability_env
    bad = _filter_suitability_item(env.event_node.nodeid, ua.AttributeIds.EventNotifier, 201, ua.DataChangeFilter())
    good_event = _filter_suitability_item(
        env.event_node.nodeid,
        ua.AttributeIds.EventNotifier,
        202,
        _filter_suitability_message_and_severity_filter(),
    )
    good_value = _filter_suitability_item(env.var.nodeid, ua.AttributeIds.Value, 203, None)

    results = await env.sub.create([bad, good_event, good_value])

    assert len(results) == 3
    assert results[0].StatusCode == ua.StatusCode(ua.StatusCodes.BadFilterNotAllowed)
    assert not results[0].StatusCode.is_good()
    assert results[1].StatusCode.is_good()
    assert results[2].StatusCode.is_good()

    mis = env.sub.service
    assert set(mis.monitored_item_ids()) == {results[1].MonitoredItemId, results[2].MonitoredItemId}
    assert results[0].MonitoredItemId not in mis._monitored_items
    assert mis._monitored_events.get(env.event_node.nodeid) == [results[1].MonitoredItemId]
    assert len(mis._monitored_datachange) == 1

    await env.evgen.trigger(message="event-after-bad-filter")
    ev_notif = await env.sub.next_notification(202)
    assert isinstance(ev_notif, ua.EventFieldList)
    assert ev_notif.EventFields[0].Value.Text == "event-after-bad-filter"

    await env.client.get_node(env.var.nodeid).write_value(7.5)
    dc_notif = await env.sub.next_notification(203)
    assert isinstance(dc_notif, ua.MonitoredItemNotification)
    assert dc_notif.Value.Value.Value == 7.5

    await env.evgen.trigger(message="event-after-datachange")
    ev_notif2 = await env.sub.next_notification(202)
    assert isinstance(ev_notif2, ua.EventFieldList)
    assert ev_notif2.EventFields[0].Value.Text == "event-after-datachange"
    assert 201 not in env.sub.handler.handles


@pytest.mark.parametrize(
    "bad_filter", [ua.AggregateFilter(), ua.MonitoringFilter()], ids=["AggregateFilter", "MonitoringFilter"]
)
async def test_filter_suitability_unsupported_data_change_filters_are_refused(
    filter_suitability_env: _FilterSuitabilityEnv, bad_filter: Any
) -> None:
    env = filter_suitability_env
    bad = _filter_suitability_item(env.var.nodeid, ua.AttributeIds.Value, 301, bad_filter)
    good = _filter_suitability_item(env.var.nodeid, ua.AttributeIds.Value, 302, None)

    results = await env.sub.create([bad, good])

    assert results[0].StatusCode == ua.StatusCode(ua.StatusCodes.BadFilterNotAllowed)
    assert results[1].StatusCode.is_good()

    mis = env.sub.service
    assert mis.monitored_item_ids() == [results[1].MonitoredItemId]
    assert results[0].MonitoredItemId not in mis._monitored_items
    assert len(mis._monitored_datachange) == 1

    initial = await env.sub.next_notification(302)
    assert isinstance(initial, ua.MonitoredItemNotification)
    await env.client.get_node(env.var.nodeid).write_value(5.0)
    updated = await env.sub.next_notification(302)
    assert isinstance(updated, ua.MonitoredItemNotification)
    assert updated.Value.Value.Value == 5.0
    assert 301 not in env.sub.handler.handles


async def test_filter_suitability_valid_data_change_filters_still_work(
    filter_suitability_env: _FilterSuitabilityEnv,
) -> None:
    env = filter_suitability_env
    none_filter = _filter_suitability_item(env.var.nodeid, ua.AttributeIds.Value, 401, None)
    deadband_filter = _filter_suitability_item(
        env.var.nodeid,
        ua.AttributeIds.Value,
        402,
        ua.DataChangeFilter(
            Trigger=ua.DataChangeTrigger.StatusValue, DeadbandType=ua.DeadbandType.Absolute, DeadbandValue=0.5
        ),
    )
    default_filter = _filter_suitability_item(
        env.var.nodeid, ua.AttributeIds.Value, 403, ua.MonitoringParameters().Filter
    )

    results = await env.sub.create([none_filter, deadband_filter, default_filter])

    assert all(r.StatusCode.is_good() for r in results)
    assert len(env.sub.service.monitored_item_ids()) == 3
    for handle in (401, 402, 403):
        notif = await env.sub.next_notification(handle)
        assert isinstance(notif, ua.MonitoredItemNotification)
        assert notif.Value.Value.Value == 1.0

    var_client = env.client.get_node(env.var.nodeid)
    await var_client.write_value(2.0)
    for handle in (401, 402, 403):
        notif = await env.sub.next_notification(handle)
        assert isinstance(notif, ua.MonitoredItemNotification)
        assert notif.Value.Value.Value == 2.0

    await var_client.write_value(2.2)
    await var_client.write_value(3.0)
    for handle in (401, 403):
        notif = await env.sub.next_notification(handle)
        assert isinstance(notif, ua.MonitoredItemNotification)
        assert notif.Value.Value.Value == 2.2
    deadband_notif = await env.sub.next_notification(402)
    assert isinstance(deadband_notif, ua.MonitoredItemNotification)
    assert deadband_notif.Value.Value.Value == 3.0


async def test_filter_suitability_valid_event_filter_where_clause_still_works(
    filter_suitability_env: _FilterSuitabilityEnv,
) -> None:
    env = filter_suitability_env
    efilter = _filter_suitability_message_and_severity_filter(min_severity=100)
    req = _filter_suitability_item(env.event_node.nodeid, ua.AttributeIds.EventNotifier, 501, efilter)

    results = await env.sub.create([req])

    assert len(results) == 1
    assert results[0].StatusCode.is_good()
    mis = env.sub.service
    assert mis.monitored_item_ids() == [results[0].MonitoredItemId]
    assert mis._monitored_events[env.event_node.nodeid] == [results[0].MonitoredItemId]
    assert mis._monitored_datachange == {}

    env.evgen.event.Severity = 10
    await env.evgen.trigger(message="filtered-out")
    env.evgen.event.Severity = 200
    await env.evgen.trigger(message="delivered-event")

    ev_notif = await env.sub.next_notification(501)
    assert isinstance(ev_notif, ua.EventFieldList)
    assert ev_notif.EventFields[0].Value.Text == "delivered-event"
    assert ev_notif.EventFields[1].Value == 200
