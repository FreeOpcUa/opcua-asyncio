import logging

import pytest

from asyncua import Client, Server
from asyncua.common.callback import CallbackService, CallbackType
from asyncua.server.server_diagnostics import SessionCloseReason

from .conftest import find_free_port

_logger = logging.getLogger(__name__)
pytestmark = pytest.mark.asyncio

port_num = find_free_port()


async def create_monitored_items(event, dispatcher):
    print("Monitored Item")

    for idx in range(len(event.response_params)):
        if event.response_params[idx].StatusCode.is_good():
            nodeId = event.request_params.ItemsToCreate[idx].ItemToMonitor.NodeId
            print(f"Node {nodeId} was created")


async def modify_monitored_items(event, dispatcher):
    print("modify_monitored_items")


async def delete_monitored_items(event, dispatcher):
    print("delete_monitored_items")


async def write_items(event, dispatcher):
    print("write", event.response_params)


class SubscriptionHandler:
    """
    The SubscriptionHandler is used to handle the data that is received for the subscription.
    """

    def datachange_notification(self, node, val, data):
        """
        Callback for asyncua Subscription.
        This method will be called when the Client received a data change message from the Server.
        """
        _logger.info("datachange_notification %r %s", node, val)


async def test_write_callback(mocker):
    server = Server()
    idx = 0
    # get Objects node, this is where we should put our custom stuff
    opc_url = f"opc.tcp://127.0.0.1:{port_num}/freeopcua/server/"
    server.set_endpoint(opc_url)
    await server.init()
    objects = server.nodes.objects

    # populating our address space
    myobj = await objects.add_object(idx, "MyObject")
    myvar = await myobj.add_variable(idx, "MyVariable", 6.7)
    await myvar.set_writable()  # Set MyVariable to be writable by clients

    # starting!
    await server.start()

    mocked_create_monitored_items = mocker.patch("tests.test_callback_service.create_monitored_items")
    mocked_write_items = mocker.patch("tests.test_callback_service.write_items")
    # Create Callback for item event
    server.subscribe_server_callback(CallbackType.ItemSubscriptionCreated, mocked_create_monitored_items)
    server.subscribe_server_callback(CallbackType.PostWrite, mocked_write_items)

    assert not mocked_create_monitored_items.called
    assert not mocked_write_items.called

    client = Client(opc_url)
    async with client:
        var = await client.nodes.objects.get_child_from_string(f"{idx}:MyObject/{idx}:MyVariable")
        handler = SubscriptionHandler()
        # We create a Client Subscription.
        subscription = await client.create_subscription(500, handler)
        nodes = [var]
        await subscription.subscribe_data_change_many(nodes)
        assert mocked_create_monitored_items.called
        await subscription.delete()

        await var.write_value(69.0)
        assert mocked_write_items.called
    await server.delete_nodes([myobj, myvar])
    await server.stop()


async def test_two_listeners_of_one_event_are_both_called():
    service = CallbackService()
    calls = []

    def first(event, dispatcher):
        calls.append("first")

    async def second(event, dispatcher):
        calls.append("second")

    def early(event, dispatcher):
        calls.append("early")

    service.addListener(CallbackType.PostWrite.name, first)
    service.addListener(CallbackType.PostWrite.name, second)
    service.addListener(CallbackType.PostWrite.name, early, priority=-1)
    await service.dispatch(CallbackType.PostWrite.name)
    assert calls == ["early", "first", "second"]

    calls.clear()
    service.removeListener(CallbackType.PostWrite.name, first)
    await service.dispatch(CallbackType.PostWrite.name)
    assert calls == ["early", "second"]


@pytest.fixture
async def callback_server():
    server = Server()
    await server.init()
    url = f"opc.tcp://127.0.0.1:{find_free_port()}"
    server.set_endpoint(url)
    async with server:
        yield server, url


async def _unsubscribe_and_delete_subscription(server, client, subscription, handles):
    await subscription.unsubscribe_many(handles)
    await subscription.delete()


async def _delete_subscription(server, client, subscription, handles):
    await subscription.delete()


async def _disconnect(server, client, subscription, handles):
    await client.disconnect()


async def _time_out_session(server, client, subscription, handles):
    session = next(iter(server.iserver._external_sessions.values()))
    await session.close_session(True, SessionCloseReason.TIMEOUT)


async def _expire_subscription(server, client, subscription, handles):
    internal_subscription = server.iserver.subscription_service.subscriptions[subscription.subscription_id]
    internal_subscription._publish_cycles_count = internal_subscription.data.RevisedLifetimeCount + 1
    await internal_subscription.publish_results()


@pytest.mark.parametrize(
    "end",
    [
        _unsubscribe_and_delete_subscription,
        _delete_subscription,
        _disconnect,
        _time_out_session,
        _expire_subscription,
    ],
)
async def test_deleted_callback_reports_every_created_item_once(callback_server, end):
    server, url = callback_server
    created: list[tuple[int, int]] = []
    deleted: list[tuple[int, int]] = []

    def on_created(event, dispatcher):
        created.extend((event.request_params.SubscriptionId, item.MonitoredItemId) for item in event.response_params)

    async def on_deleted(event, dispatcher):
        assert event.is_external
        assert all(status.is_good() for status in event.response_params)
        assert len(event.response_params) == len(event.request_params.MonitoredItemIds)
        deleted.extend((event.request_params.SubscriptionId, mid) for mid in event.request_params.MonitoredItemIds)

    server.subscribe_server_callback(CallbackType.ItemSubscriptionCreated, on_created)
    server.subscribe_server_callback(CallbackType.ItemSubscriptionDeleted, on_deleted)
    async with Client(url) as client:
        subscription = await client.create_subscription(10_000, SubscriptionHandler())
        await client.create_subscription(10_000, SubscriptionHandler())
        nodes = [client.nodes.server_state, client.nodes.namespace_array]
        handles = await subscription.subscribe_data_change_many(nodes)
        assert len(created) == 2
        await end(server, client, subscription, handles)
        assert deleted == created
    assert deleted == created


async def test_failing_deleted_callback_does_not_stop_disconnect(callback_server):
    server, url = callback_server
    calls = []

    def on_deleted(event, dispatcher):
        calls.append(event.request_params.SubscriptionId)
        raise RuntimeError("listener failed")

    server.subscribe_server_callback(CallbackType.ItemSubscriptionDeleted, on_deleted)
    async with Client(url) as client:
        for _ in range(2):
            subscription = await client.create_subscription(10_000, SubscriptionHandler())
            await subscription.subscribe_data_change(client.nodes.server_state)
    assert len(calls) == 2
    assert not server.iserver.subscription_service.subscriptions
    assert not server.iserver._external_sessions


async def test_deleted_callback_for_server_side_subscription(callback_server):
    server, _ = callback_server
    events = []

    def on_deleted(event, dispatcher):
        events.append((event.request_params.SubscriptionId, event.is_external))

    server.subscribe_server_callback(CallbackType.ItemSubscriptionDeleted, on_deleted)
    subscription = await server.create_subscription(10_000, SubscriptionHandler())
    await subscription.subscribe_data_change(server.nodes.server_state)
    await subscription.delete()
    assert events == [(subscription.subscription_id, False)]
