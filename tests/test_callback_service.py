import logging

import pytest

from asyncua import Client, Server, ua
from asyncua.common.callback import CallbackService, CallbackType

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
        var = await client.nodes.objects.get_descendant(
            ua.RelativePath.from_browse_names([ua.QualifiedName("MyObject", idx), ua.QualifiedName("MyVariable", idx)])
        )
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
