from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from asyncua import Client, Node, Server, Subscription, ua
from asyncua.common.subscription import DataChangeEvent

from .conftest import find_free_port

OWNED_VAR = ua.NodeId("OwnedVar", 2)


@pytest.fixture
async def srv() -> AsyncIterator[Server]:
    server = Server()
    await server.init()
    server.set_endpoint(f"opc.tcp://127.0.0.1:{find_free_port()}")
    variable = await server.nodes.objects.add_variable_with_id(
        OWNED_VAR, ua.QualifiedName("OwnedVar", 2), ua.Variant.int64(0)
    )
    await variable.set_writable()
    async with server:
        yield server


async def _connect(srv: Server, username: str | None = None) -> Client:
    client = Client(srv.endpoint.geturl(), timeout=2.0)
    if username is not None:
        client.set_user(username)
        client.set_password("pw")
    await client.connect()
    return client


def _owned_var(client: Client | Server) -> Node:
    return client.get_node(OWNED_VAR)


async def _subscribe(client: Client | Server) -> Subscription:
    sub = await client.create_subscription(50)
    await sub.subscribe_data_change(_owned_var(client))
    assert isinstance(await sub.next_event(timeout=3.0), DataChangeEvent)
    return sub


async def _next_value(sub: Subscription) -> object:
    event = await sub.next_event(timeout=3.0)
    assert isinstance(event, DataChangeEvent)
    return event.value


def _transfer_params(subscription_id: int) -> ua.TransferSubscriptionsParameters:
    return ua.TransferSubscriptionsParameters(SubscriptionIds=[subscription_id])


async def test_other_session_cannot_use_subscription(srv: Server) -> None:
    owner = await _connect(srv, "alice")
    other = await _connect(srv, "bob")
    try:
        sub = await _subscribe(owner)
        sub_id = sub.subscription_id
        assert sub_id is not None
        session = other.uaclient

        assert (await session.delete_subscriptions([sub_id]))[0].value == ua.StatusCodes.BadSubscriptionIdInvalid
        publishing = ua.SetPublishingModeParameters(PublishingEnabled=False, SubscriptionIds=[sub_id])
        assert (await session.set_publishing_mode(publishing))[0].value == ua.StatusCodes.BadSubscriptionIdInvalid
        with pytest.raises(ua.uaerrors.BadSubscriptionIdInvalid):
            await session.update_subscription(
                ua.ModifySubscriptionParameters(SubscriptionId=sub_id, RequestedPublishingInterval=60_000)
            )
        with pytest.raises(ua.uaerrors.BadSubscriptionIdInvalid):
            await session.create_monitored_items(ua.CreateMonitoredItemsParameters(SubscriptionId=sub_id))
        with pytest.raises(ua.uaerrors.BadSubscriptionIdInvalid):
            await session.modify_monitored_items(ua.ModifyMonitoredItemsParameters(SubscriptionId=sub_id))
        with pytest.raises(ua.uaerrors.BadSubscriptionIdInvalid):
            await session.set_monitoring_mode(
                ua.SetMonitoringModeParameters(SubscriptionId=sub_id, MonitoringMode=ua.MonitoringMode.Disabled)
            )
        with pytest.raises(ua.uaerrors.BadSubscriptionIdInvalid):
            await session.delete_monitored_items(
                ua.DeleteMonitoredItemsParameters(SubscriptionId=sub_id, MonitoredItemIds=[1])
            )
        with pytest.raises(ua.uaerrors.BadSubscriptionIdInvalid):
            await session.session.republish(sub_id, 1)
        transferred = await session.transfer_subscriptions(_transfer_params(sub_id))
        assert transferred[0].StatusCode.value == ua.StatusCodes.BadUserAccessDenied

        await _owned_var(owner).write_value(5)
        assert await _next_value(sub) == 5
        await sub.delete()
    finally:
        await other.disconnect()
        await owner.disconnect()


async def test_publish_acknowledges_only_owned_subscriptions(srv: Server) -> None:
    owner = await _connect(srv)
    try:
        sub = await _subscribe(owner)
        assert sub.subscription_id is not None
        service = srv.iserver.subscription_service
        owner_session_id = service.subscriptions[sub.subscription_id].session_id
        acks = [ua.SubscriptionAcknowledgement(SubscriptionId=sub.subscription_id, SequenceNumber=1)]
        foreign_sub = await _subscribe(srv)

        _, foreign_results = service.publish(acks, srv.iserver.isession.session_id)
        assert foreign_results[0].value == ua.StatusCodes.BadSubscriptionIdInvalid
        _, owner_results = service.publish(acks, owner_session_id)
        assert owner_results[0].is_good()
        await foreign_sub.delete()
        internal_sub = service.subscriptions[sub.subscription_id]
        baseline = internal_sub.publish_request_count

        second_ack = ua.SubscriptionAcknowledgement(SubscriptionId=sub.subscription_id, SequenceNumber=2)
        _, owner_results = service.publish([acks[0], second_ack], owner_session_id)
        assert all(result.is_good() for result in owner_results)
        assert internal_sub.publish_request_count == baseline + 1

        _, mixed_results = service.publish(
            [
                ua.SubscriptionAcknowledgement(SubscriptionId=sub.subscription_id, SequenceNumber=3),
                ua.SubscriptionAcknowledgement(SubscriptionId=999999, SequenceNumber=4),
            ],
            owner_session_id,
        )
        assert mixed_results[0].is_good()
        assert mixed_results[1].value == ua.StatusCodes.BadSubscriptionIdInvalid
        assert internal_sub.publish_request_count == baseline + 2
        await sub.delete()
    finally:
        await owner.disconnect()


async def test_client_cannot_delete_server_subscription(srv: Server) -> None:
    client = await _connect(srv)
    try:
        sub = await _subscribe(srv)
        assert sub.subscription_id is not None

        results = await client.uaclient.delete_subscriptions([sub.subscription_id])
        assert results[0].value == ua.StatusCodes.BadSubscriptionIdInvalid

        await _owned_var(srv).write_value(4)
        assert await _next_value(sub) == 4
        await sub.delete()
        assert sub.subscription_id not in srv.iserver.subscription_service.subscriptions
    finally:
        await client.disconnect()


async def test_same_user_transfers_subscription(srv: Server) -> None:
    first = await _connect(srv, "alice")
    second = await _connect(srv, "alice")
    try:
        sub = await _subscribe(first)
        sub_id = sub.subscription_id
        assert sub_id is not None

        transferred = await second.uaclient.transfer_subscriptions(_transfer_params(sub_id))
        assert transferred[0].StatusCode.is_good()
        assert (await first.uaclient.delete_subscriptions([sub_id]))[0].value == ua.StatusCodes.BadSubscriptionIdInvalid

        await _owned_var(second).write_value(9)
        response = await asyncio.wait_for(second.uaclient.publish([]), 3.0)
        assert response.Parameters.SubscriptionId == sub_id

        assert (await second.uaclient.delete_subscriptions([sub_id]))[0].is_good()
    finally:
        await second.disconnect()
        await first.disconnect()


async def test_anonymous_session_on_unsigned_channel_cannot_transfer(srv: Server) -> None:
    owner = await _connect(srv)
    other = await _connect(srv)
    try:
        sub = await _subscribe(owner)
        assert sub.subscription_id is not None

        transferred = await other.uaclient.transfer_subscriptions(_transfer_params(sub.subscription_id))
        assert transferred[0].StatusCode.value == ua.StatusCodes.BadUserAccessDenied
        own = await owner.uaclient.transfer_subscriptions(_transfer_params(sub.subscription_id))
        assert own[0].StatusCode.is_good()

        await _owned_var(owner).write_value(3)
        assert await _next_value(sub) == 3
        await sub.delete()
    finally:
        await other.disconnect()
        await owner.disconnect()
