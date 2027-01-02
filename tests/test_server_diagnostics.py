"""Tests for the ServerDiagnostics counters (OPC UA Part 5, sections 6.3.3, 6.3.4, 12.9, 12.11, 12.12 and 12.15)."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import fields
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from asyncua import Client, Server, ua
from asyncua.common.subscription import DataChangeEvent
from asyncua.common.utils import Buffer
from asyncua.crypto.permission_rules import PermissionRuleset, User
from asyncua.server.internal_session import ChannelSecurity
from asyncua.server.server_diagnostics import _SERVICE_FIELD_BY_TYPEID, ServerDiagnostics, SessionCloseReason
from asyncua.ua.ua_binary import variant_from_binary, variant_to_binary

from .conftest import find_free_port

_SUMMARY_NODE = ua.NodeId(ua.ObjectIds.Server_ServerDiagnostics_ServerDiagnosticsSummary)
_ENABLED_FLAG_NODE = ua.NodeId(ua.ObjectIds.Server_ServerDiagnostics_EnabledFlag)
_SESSION_ARRAY_NODE = ua.NodeId(
    ua.ObjectIds.Server_ServerDiagnostics_SessionsDiagnosticsSummary_SessionDiagnosticsArray
)
_SECURITY_ARRAY_NODE = ua.NodeId(
    ua.ObjectIds.Server_ServerDiagnostics_SessionsDiagnosticsSummary_SessionSecurityDiagnosticsArray
)
_SUBSCRIPTION_ARRAY_NODE = ua.NodeId(ua.ObjectIds.Server_ServerDiagnostics_SubscriptionDiagnosticsArray)
_SUMMARY_FIELDS = (
    "ServerViewCount",
    "CurrentSessionCount",
    "CumulatedSessionCount",
    "SecurityRejectedSessionCount",
    "RejectedSessionCount",
    "SessionTimeoutCount",
    "SessionAbortCount",
    "CurrentSubscriptionCount",
    "CumulatedSubscriptionCount",
    "PublishingIntervalCount",
    "SecurityRejectedRequestsCount",
    "RejectedRequestsCount",
)


def _child_node(field: str) -> ua.NodeId:
    return ua.NodeId(getattr(ua.ObjectIds, f"Server_ServerDiagnostics_ServerDiagnosticsSummary_{field}"))


async def _start_server(
    port: int,
    enable_diagnostics: bool = False,
    permission_ruleset: PermissionRuleset | None = None,
) -> Server:
    srv = Server()
    await srv.init()
    srv.set_endpoint(f"opc.tcp://127.0.0.1:{port}")
    if permission_ruleset is not None:
        srv._permission_ruleset = permission_ruleset
    if enable_diagnostics:
        await srv.enable_diagnostics()
    await srv.start()
    return srv


async def _read_summary(srv: Server) -> ua.ServerDiagnosticsSummaryDataType:
    value = await srv.get_node(_SUMMARY_NODE).read_value()
    assert isinstance(value, ua.ServerDiagnosticsSummaryDataType)
    return value


async def _wait_until(predicate: Callable[[], Awaitable[bool]], timeout: float = 10.0) -> None:
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while not await predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not met within timeout")
        await asyncio.sleep(0.05)


async def _wait_for_field(srv: Server, field: str, expected: Any, timeout: float = 10.0) -> None:
    async def predicate() -> bool:
        return getattr(await _read_summary(srv), field) == expected

    await _wait_until(predicate, timeout)


async def test_initial_state_is_zeroed_and_disabled() -> None:
    srv = await _start_server(find_free_port())
    try:
        summary = await _read_summary(srv)
        for field in _SUMMARY_FIELDS:
            assert getattr(summary, field) == 0, field
            assert await srv.get_node(_child_node(field)).read_value() == 0, field
        enabled = await srv.get_node(_ENABLED_FLAG_NODE).read_value()
        assert enabled is False
        assert srv.iserver.diagnostics.enabled is False
    finally:
        await srv.stop()


async def test_local_enable_disable_api() -> None:
    port = find_free_port()
    srv = await _start_server(port, enable_diagnostics=True)
    client = Client(f"opc.tcp://127.0.0.1:{port}", timeout=5)
    try:
        assert await srv.get_node(_ENABLED_FLAG_NODE).read_value() is True
        await client.connect()
        await _wait_for_field(srv, "CumulatedSessionCount", 1)
        await srv.disable_diagnostics()
        assert await srv.get_node(_ENABLED_FLAG_NODE).read_value() is False
        assert srv.iserver.diagnostics.enabled is False
        client2 = Client(f"opc.tcp://127.0.0.1:{port}", timeout=5)
        await client2.connect()
        await asyncio.sleep(1.5)
        assert srv.iserver.diagnostics._cumulated_session_count == 1
        await srv.enable_diagnostics()
        await _wait_for_field(srv, "CurrentSessionCount", 2)
        summary = await _read_summary(srv)
        assert summary.CumulatedSessionCount == 2
        await client2.disconnect()
        await _wait_for_field(srv, "CurrentSessionCount", 1)
    finally:
        await client.disconnect()
        await srv.stop()


async def test_stop_does_not_wait_for_the_diagnostics_loop() -> None:
    srv = Server()
    await srv.init()
    srv.iserver.disabled_clock = True
    await srv.iserver.start()
    await asyncio.sleep(0.1)
    loop = asyncio.get_running_loop()
    started = loop.time()
    await srv.iserver.stop()
    assert loop.time() - started < 0.5
    assert srv.iserver.diagnostics_task is not None
    assert srv.iserver.diagnostics_task.done()


async def test_session_lifecycle_counters() -> None:
    port = find_free_port()
    srv = await _start_server(port, enable_diagnostics=True)
    client = Client(f"opc.tcp://127.0.0.1:{port}", timeout=5)
    try:
        await client.connect()
        await _wait_for_field(srv, "CurrentSessionCount", 1)
        await _wait_for_field(srv, "CumulatedSessionCount", 1)
        await client.disconnect()
        await _wait_for_field(srv, "CurrentSessionCount", 0)
        summary = await _read_summary(srv)
        assert summary.CumulatedSessionCount == 1
        assert summary.SessionTimeoutCount == 0
        assert summary.SessionAbortCount == 0
    finally:
        await srv.stop()


async def test_transport_loss_without_close_counts_as_abort() -> None:
    port = find_free_port()
    srv = await _start_server(port, enable_diagnostics=True)
    client = Client(f"opc.tcp://127.0.0.1:{port}", timeout=5)
    await client.connect()
    try:
        proto = client.uaclient.protocol
        assert proto is not None
        assert proto.transport is not None
        proto.transport.close()
        await _wait_for_field(srv, "SessionAbortCount", 1)
        summary = await _read_summary(srv)
        assert summary.CurrentSessionCount == 0
        assert summary.SessionTimeoutCount == 0
        assert summary.CumulatedSessionCount == 1
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
        await srv.stop()


async def test_idle_session_counts_as_timeout() -> None:
    port = find_free_port()
    srv = await _start_server(port, enable_diagnostics=True)
    srv.iserver.min_session_timeout_ms = 100
    client = Client(f"opc.tcp://127.0.0.1:{port}", timeout=5, watchdog_intervall=0.3)
    client.session_timeout = 500
    await client.connect(auto_reconnect=False)
    try:
        await client.create_subscription(200)
        proto = client.uaclient.protocol
        assert proto is not None
        assert proto.transport is not None
        proto.transport.close()
        await _wait_for_field(srv, "SessionTimeoutCount", 1)
        summary = await _read_summary(srv)
        assert summary.SessionAbortCount == 0
        assert summary.CurrentSessionCount == 0
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
        await srv.stop()


class _DenyAllUserManager:
    def get_user(
        self,
        iserver: Any,
        username: str | None = None,
        password: str | None = None,
        certificate: bytes | None = None,
    ) -> None:
        return None


async def test_rejected_activation_counts_as_security_rejection() -> None:
    port = find_free_port()
    srv = await _start_server(port, enable_diagnostics=True)
    srv.iserver.set_user_manager(_DenyAllUserManager())
    client = Client(f"opc.tcp://127.0.0.1:{port}", timeout=5)
    try:
        try:
            await client.connect()
        except Exception:
            pass

        async def has_rejections() -> bool:
            return (await _read_summary(srv)).RejectedRequestsCount >= 1

        await _wait_until(has_rejections)
        summary = await _read_summary(srv)
        assert summary.RejectedSessionCount >= 1
        assert summary.SecurityRejectedSessionCount >= 1
        assert summary.SecurityRejectedRequestsCount >= 1
        assert summary.RejectedRequestsCount >= summary.SecurityRejectedRequestsCount
        assert summary.RejectedSessionCount >= summary.SecurityRejectedSessionCount
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
        await srv.stop()


async def test_rejected_activation_is_not_counted_as_abort() -> None:
    port = find_free_port()
    srv = await _start_server(port, enable_diagnostics=True)
    srv.iserver.set_user_manager(_DenyAllUserManager())
    client = Client(f"opc.tcp://127.0.0.1:{port}", timeout=5)
    try:
        await client.connect_socket()
        await client.send_hello()
        await client.open_secure_channel()
        await client.create_session()
        with pytest.raises(ua.uaerrors.BadUserAccessDenied):
            await client.activate_session()
        client.disconnect_socket()

        async def session_gone() -> bool:
            summary = await _read_summary(srv)
            return summary.RejectedSessionCount >= 1 and not srv.iserver.diagnostics._sessions

        await _wait_until(session_gone)
        assert srv.iserver.diagnostics.snapshot().SessionAbortCount == 0
    finally:
        await srv.stop()


async def test_subscription_counters() -> None:
    port = find_free_port()
    srv = await _start_server(port, enable_diagnostics=True)
    client = Client(f"opc.tcp://127.0.0.1:{port}", timeout=5)
    try:
        await client.connect()
        sub1 = await client.create_subscription(1000)
        sub2 = await client.create_subscription(2000)
        await _wait_for_field(srv, "CurrentSubscriptionCount", 2)
        summary = await _read_summary(srv)
        assert summary.CumulatedSubscriptionCount == 2
        assert summary.PublishingIntervalCount == 2
        await sub1.delete()
        await sub2.delete()
        await _wait_for_field(srv, "CurrentSubscriptionCount", 0)
        summary = await _read_summary(srv)
        assert summary.CumulatedSubscriptionCount == 2
        assert summary.PublishingIntervalCount == 0
    finally:
        await client.disconnect()
        await srv.stop()


async def test_late_and_republish_counter_semantics() -> None:
    """Part 5 12.15 / Part 4 5.14.1.2: LatePublishRequestCount counts entries
    into the LATE State (publishing timer expires with unsent notifications and
    no Publish request queued), not every cycle spent in LATE;
    RepublishMessageRequestCount counts requested messages and
    RepublishMessageCount the successfully republished ones."""
    from asyncua.server.address_space import AddressSpace
    from asyncua.server.internal_subscription import InternalSubscription
    from asyncua.server.uaprocessor import PublishRequestData
    from asyncua.ua.uaerrors import UaStatusCodeError

    published: list[ua.PublishResult] = []

    async def _callback(result: ua.PublishResult, requestdata: Any = None) -> None:
        published.append(result)

    data = ua.CreateSubscriptionResult()
    data.SubscriptionId = 42
    data.RevisedPublishingInterval = 500.0
    data.RevisedMaxKeepAliveCount = 20
    data.RevisedLifetimeCount = 100
    requestdata = PublishRequestData(ua.RequestHeader(), ua.SequenceHeader(), [])
    queued: list[PublishRequestData] = []
    sub = InternalSubscription(
        data, AddressSpace(), _callback, ua.NodeId(7), request_callback=lambda sid: queued.pop(0) if queued else None
    )
    sub._startup = False
    sub._triggered_datachanges[1] = deque([ua.MonitoredItemNotification()])
    # timer expires, notifications unsent, no Publish request queued: enter LATE
    assert not await sub.publish_results()
    assert sub.late_publish_request_count == 1
    # timer expires again while still in LATE: no new entry (Part 4 Table 79 row 12)
    assert not await sub.publish_results()
    assert sub.late_publish_request_count == 1
    # a Publish request arrives and is served: leave LATE
    queued.append(requestdata)
    assert await sub.publish_results()
    assert sub.late_publish_request_count == 1
    assert len(sub._not_acknowledged_results) == 1
    seq = next(iter(sub._not_acknowledged_results))
    result = sub.republish(seq)
    assert isinstance(result, ua.NotificationMessage)
    assert sub.republish_request_count == 1
    assert sub.republish_message_count == 1
    assert sub.republished_message_count == 1
    # a republish request for an unknown ack is processed but nothing is
    # republished: the request counters count it, RepublishMessageCount does not
    with pytest.raises(UaStatusCodeError) as exc_info:
        sub.republish(seq + 1000)
    assert exc_info.value.code == ua.StatusCodes.BadMessageNotAvailable
    assert sub.republish_request_count == 2
    assert sub.republish_message_count == 2
    assert sub.republished_message_count == 1
    # new notifications starve again: a new LATE entry
    sub._triggered_datachanges[1] = deque([ua.MonitoredItemNotification()])
    assert not await sub.publish_results()
    assert sub.late_publish_request_count == 2


async def test_enabled_flag_reset_and_disable_via_wire() -> None:
    port = find_free_port()
    srv = await _start_server(port)
    client = Client(f"opc.tcp://127.0.0.1:{port}", timeout=5)
    client2: Client | None = None
    client3: Client | None = None
    flag_node = srv.get_node(_ENABLED_FLAG_NODE)
    try:
        await client.connect()
        assert srv.iserver.diagnostics._cumulated_session_count == 0
        await flag_node.write_value(True)
        await _wait_for_field(srv, "CurrentSessionCount", 1)
        summary = await _read_summary(srv)
        assert summary.CumulatedSessionCount == 1
        client2 = Client(f"opc.tcp://127.0.0.1:{port}", timeout=5)
        await client2.connect()
        await _wait_for_field(srv, "CumulatedSessionCount", 2)
        await _wait_for_field(srv, "CurrentSessionCount", 2)
        await client2.disconnect()
        await _wait_for_field(srv, "CurrentSessionCount", 1)
        await flag_node.write_value(True)
        await _wait_for_field(srv, "CumulatedSessionCount", 1)
        await flag_node.write_value(False)
        assert srv.iserver.diagnostics.enabled is False
        client3 = Client(f"opc.tcp://127.0.0.1:{port}", timeout=5)
        await client3.connect()
        await asyncio.sleep(1.5)
        assert srv.iserver.diagnostics._cumulated_session_count == 1
        await flag_node.write_value(True)
        await _wait_for_field(srv, "CurrentSessionCount", 2)
        summary = await _read_summary(srv)
        assert summary.CumulatedSessionCount == 2
        await client3.disconnect()
        await _wait_for_field(srv, "CurrentSessionCount", 1)
    finally:
        await client.disconnect()
        for extra in (client2, client3):
            if extra is not None:
                try:
                    await extra.disconnect()
                except Exception:
                    pass
        await srv.stop()


async def test_datachange_notification_on_summary_child() -> None:
    port = find_free_port()
    srv = await _start_server(port, enable_diagnostics=True)
    client = Client(f"opc.tcp://127.0.0.1:{port}", timeout=5)
    client2: Client | None = None
    try:
        await client.connect()
        node = client.get_node(_child_node("CurrentSessionCount"))
        sub = await client.create_subscription(200)
        await sub.subscribe_data_change(node)
        client2 = Client(f"opc.tcp://127.0.0.1:{port}", timeout=5)
        await client2.connect()
        deadline = asyncio.get_event_loop().time() + 15.0
        while True:
            event = await sub.next_event(timeout=5.0)
            assert isinstance(event, DataChangeEvent)
            if event.value == 2:
                break
            if asyncio.get_event_loop().time() > deadline:
                raise AssertionError("no datachange for CurrentSessionCount=2")
    finally:
        await client.disconnect()
        if client2 is not None:
            try:
                await client2.disconnect()
            except Exception:
                pass
        await srv.stop()


async def test_session_diagnostics_array_counters() -> None:
    port = find_free_port()
    srv = await _start_server(port, enable_diagnostics=True)
    ns = await srv.register_namespace("http://example.org/diagnostics-test/")
    server_var = await srv.get_node(ua.NodeId(ua.ObjectIds.ObjectsFolder)).add_variable(
        ns, "DiagTestVar", 0, ua.VariantType.Int32
    )
    await server_var.set_writable(True)
    client = Client(f"opc.tcp://127.0.0.1:{port}", timeout=5)
    client.server_uri = f"opc.tcp://127.0.0.1:{port}"
    client.set_locale(["en-US"])
    requested_timeout = client.session_timeout
    started = datetime.now(UTC)
    try:
        await client.connect()
        client_var = client.get_node(server_var.nodeid)
        await client_var.read_value()
        await client_var.write_value(42, ua.VariantType.Int32)
        sub = await client.create_subscription(1000)
        await sub.subscribe_data_change(client_var)

        async def counters_updated() -> bool:
            value = await srv.get_node(_SESSION_ARRAY_NODE).read_value()
            if not isinstance(value, list) or len(value) != 1:
                return False
            entry = value[0]
            return (
                entry.ReadCount.TotalCount >= 1
                and entry.WriteCount.TotalCount >= 1
                and entry.CreateMonitoredItemsCount.TotalCount >= 1
            )

        await _wait_until(counters_updated)
        value = await srv.get_node(_SESSION_ARRAY_NODE).read_value()
        assert isinstance(value, list) and len(value) == 1
        entry = value[0]
        assert isinstance(entry, ua.SessionDiagnosticsDataType)
        assert entry.SessionName == f"{client.description} Session1"
        assert entry.ClientDescription.ApplicationUri == client.application_uri
        assert entry.ServerUri == client.server_uri
        assert entry.EndpointUrl is not None
        assert entry.LocaleIds == ["en-US"]
        assert entry.ActualSessionTimeout == requested_timeout
        assert entry.MaxResponseMessageSize == 0
        assert entry.ClientConnectionTime >= started
        assert entry.ClientLastContactTime >= started
        assert entry.CurrentSubscriptionsCount == 1
        assert entry.CurrentMonitoredItemsCount == 1
        assert entry.ReadCount.TotalCount >= 1
        assert entry.WriteCount.TotalCount == 1
        assert entry.CreateSubscriptionCount.TotalCount == 1
        assert entry.CreateMonitoredItemsCount.TotalCount == 1
        assert entry.TotalRequestCount.TotalCount >= 4
        assert entry.TotalRequestCount.ErrorCount == 0
        assert entry.UnauthorizedRequestCount == 0
        sessions = srv.iserver.diagnostics._sessions
        assert len(sessions) == 1
        assert entry.SessionId == next(iter(sessions))

        wire_value = await client.get_node(_SESSION_ARRAY_NODE).read_value()
        assert isinstance(wire_value, list) and len(wire_value) == 1
        wire_entry = wire_value[0]
        assert isinstance(wire_entry, ua.SessionDiagnosticsDataType)
        assert wire_entry.SessionId == entry.SessionId
        assert wire_entry.SessionName == entry.SessionName
    finally:
        await client.disconnect()
        await srv.stop()


async def test_session_diagnostics_array_entry_lifecycle() -> None:
    port = find_free_port()
    srv = await _start_server(port, enable_diagnostics=True)
    client = Client(f"opc.tcp://127.0.0.1:{port}", timeout=5)
    try:
        await client.connect()

        async def one_entry() -> bool:
            value = await srv.get_node(_SESSION_ARRAY_NODE).read_value()
            return isinstance(value, list) and len(value) == 1

        await _wait_until(one_entry)
        value = await srv.get_node(_SESSION_ARRAY_NODE).read_value()
        assert isinstance(value, list) and len(value) == 1
        sessions = srv.iserver.diagnostics._sessions
        assert len(sessions) == 1
        assert value[0].SessionId == next(iter(sessions))
        await client.disconnect()

        async def no_entries() -> bool:
            value = await srv.get_node(_SESSION_ARRAY_NODE).read_value()
            return isinstance(value, list) and len(value) == 0

        await _wait_until(no_entries)
    finally:
        await srv.stop()


async def test_unauthorized_request_count_on_rejected_activation() -> None:
    port = find_free_port()
    srv = await _start_server(port, enable_diagnostics=True)
    srv.iserver.set_user_manager(_DenyAllUserManager())
    client = Client(f"opc.tcp://127.0.0.1:{port}", timeout=5)
    try:
        await client.connect_socket()
        await client.send_hello()
        await client.open_secure_channel()
        await client.create_session()
        with pytest.raises(ua.uaerrors.BadUserAccessDenied):
            await client.activate_session()
        sessions = srv.iserver.diagnostics._sessions
        assert len(sessions) == 1
        session = next(iter(sessions.values()))
        assert session.unauthorized_request_count == 1
        assert session.service_counters["TotalRequestCount"].ErrorCount == 1
        assert session.service_counters["TotalRequestCount"].TotalCount >= 1
        assert "ActivateSessionCount" not in session.service_counters
        client.disconnect_socket()
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
        await srv.stop()


async def test_session_security_diagnostics_array() -> None:
    port = find_free_port()
    srv = await _start_server(port, enable_diagnostics=True)
    client = Client(f"opc.tcp://127.0.0.1:{port}", timeout=5)
    client.server_uri = f"opc.tcp://127.0.0.1:{port}"
    client.set_user("alice")
    try:
        await client.connect()

        async def entry_available() -> bool:
            value = await srv.get_node(_SECURITY_ARRAY_NODE).read_value()
            return isinstance(value, list) and len(value) == 1

        await _wait_until(entry_available)
        value = await srv.get_node(_SECURITY_ARRAY_NODE).read_value()
        assert isinstance(value, list) and len(value) == 1
        entry = value[0]
        assert isinstance(entry, ua.SessionSecurityDiagnosticsDataType)
        assert entry.ClientUserIdOfSession == "alice"
        assert entry.ClientUserIdHistory == ["alice"]
        assert entry.AuthenticationMechanism == "UserName"
        assert entry.Encoding == "UA Binary"
        assert entry.TransportProtocol == "opc.tcp"
        assert entry.SecurityMode == ua.MessageSecurityMode.None_
        assert entry.SecurityPolicyUri == "http://opcfoundation.org/UA/SecurityPolicy#None"
        assert entry.ClientCertificate is None
    finally:
        await client.disconnect()
        await srv.stop()


async def test_security_diagnostics_array_requires_admin_role() -> None:
    """Part 5 12.12: SessionSecurityDiagnosticsArray is security-related and
    shall only be accessible by authorised users; sessions whose user manager
    grants the User role (the default, e.g. anonymous clients with the default
    permissive manager) must be denied."""
    port = find_free_port()
    srv = await _start_server(port, enable_diagnostics=True)
    client = Client(f"opc.tcp://127.0.0.1:{port}", timeout=5)
    try:
        await client.connect()
        with pytest.raises(ua.uaerrors.BadUserAccessDenied):
            await client.get_node(_SECURITY_ARRAY_NODE).read_value()
        value = await client.get_node(_SESSION_ARRAY_NODE).read_value()
        assert isinstance(value, list)
    finally:
        await client.disconnect()
        await srv.stop()


async def test_security_diagnostics_array_readable_by_admin_client() -> None:
    port = find_free_port()
    srv = await _start_server(port, enable_diagnostics=True)
    client = Client(f"opc.tcp://127.0.0.1:{port}", timeout=5)
    client.server_uri = f"opc.tcp://127.0.0.1:{port}"
    client.set_user("admin")
    try:
        await client.connect()

        async def entry_available() -> bool:
            value = await client.get_node(_SECURITY_ARRAY_NODE).read_value()
            return isinstance(value, list) and len(value) >= 1

        await _wait_until(entry_available)
        value = await client.get_node(_SECURITY_ARRAY_NODE).read_value()
        assert isinstance(value, list) and len(value) >= 1
        assert isinstance(value[0], ua.SessionSecurityDiagnosticsDataType)
    finally:
        await client.disconnect()
        await srv.stop()


async def test_transfer_counters_distinguish_client_change() -> None:
    """Part 5 Table 252: TransferredToSameClientCount counts transfers to a new
    session of the same client, TransferredToAltClientCount transfers to a
    session of a different client (compared by the client ApplicationUri)."""
    from asyncua.server.address_space import AddressSpace
    from asyncua.server.internal_subscription import InternalSubscription
    from asyncua.server.subscription_service import SubscriptionService

    async def _callback(*args: Any, **kwargs: Any) -> None:
        pass

    data = ua.CreateSubscriptionResult()
    data.SubscriptionId = 42
    data.RevisedPublishingInterval = 500.0
    data.RevisedMaxKeepAliveCount = 20
    data.RevisedLifetimeCount = 100
    sub = InternalSubscription(data, AddressSpace(), _callback, ua.NodeId(1), user_identity=("Anonymous", ""))
    service: Any = SubscriptionService(AddressSpace())
    service.iserver = SimpleNamespace(diagnostics=ServerDiagnostics(service))
    service.subscriptions[42] = sub
    sessions = service.iserver.diagnostics._sessions
    sessions[ua.NodeId(1)] = SimpleNamespace(client_application_uri="urn:app:one")
    sessions[ua.NodeId(2)] = SimpleNamespace(client_application_uri="urn:app:one")
    sessions[ua.NodeId(3)] = SimpleNamespace(client_application_uri="urn:app:two")

    params = ua.TransferSubscriptionsParameters()
    params.SubscriptionIds = [42]

    results = await service.transfer_subscriptions(params, ua.NodeId(2), _callback, user_identity=("Anonymous", ""))
    assert results[0].StatusCode.is_good()
    assert sub.transfer_request_count == 1
    assert sub.transferred_to_same_client_count == 1
    assert sub.transferred_to_alt_client_count == 0

    results = await service.transfer_subscriptions(params, ua.NodeId(3), _callback, user_identity=("Anonymous", ""))
    assert results[0].StatusCode.is_good()
    assert sub.transfer_request_count == 2
    assert sub.transferred_to_same_client_count == 1
    assert sub.transferred_to_alt_client_count == 1

    results = await service.transfer_subscriptions(params, ua.NodeId(4), _callback, user_identity=("Anonymous", ""))
    assert results[0].StatusCode.is_good()
    assert sub.transfer_request_count == 3
    assert sub.transferred_to_same_client_count == 1
    assert sub.transferred_to_alt_client_count == 2


async def test_subscription_diagnostics_array() -> None:
    port = find_free_port()
    srv = await _start_server(port, enable_diagnostics=True)
    ns = await srv.register_namespace("http://example.org/diagnostics-test/")
    server_var = await srv.get_node(ua.NodeId(ua.ObjectIds.ObjectsFolder)).add_variable(
        ns, "DiagSubVar", 0, ua.VariantType.Int32
    )
    await server_var.set_writable(True)
    client = Client(f"opc.tcp://127.0.0.1:{port}", timeout=5)
    client.server_uri = f"opc.tcp://127.0.0.1:{port}"
    client.set_locale(["en-US"])
    try:
        await client.connect()
        client_var = client.get_node(server_var.nodeid)
        sub = await client.create_subscription(1000)
        await sub.subscribe_data_change(client_var)

        async def notifications_published() -> bool:
            value = await srv.get_node(_SUBSCRIPTION_ARRAY_NODE).read_value()
            if not isinstance(value, list) or len(value) != 1:
                return False
            entry = value[0]
            return entry.DataChangeNotificationsCount >= 1 and entry.PublishRequestCount >= 1

        await client_var.write_value(42, ua.VariantType.Int32)
        await _wait_until(notifications_published)
        value = await srv.get_node(_SUBSCRIPTION_ARRAY_NODE).read_value()
        assert isinstance(value, list) and len(value) == 1
        entry = value[0]
        assert isinstance(entry, ua.SubscriptionDiagnosticsDataType)
        assert entry.PublishingInterval == 1000
        assert entry.PublishingEnabled is True
        assert entry.Priority == 0
        assert entry.MaxKeepAliveCount > 0
        assert entry.MaxLifetimeCount > 0
        assert entry.MaxNotificationsPerPublish == 10000
        assert entry.MonitoredItemCount == 1
        assert entry.DisabledMonitoredItemCount == 0
        assert entry.DataChangeNotificationsCount >= 1
        assert entry.NotificationsCount >= 1
        assert entry.PublishRequestCount >= 1
        assert entry.NextSequenceNumber >= 2
    finally:
        await client.disconnect()
        await srv.stop()


def _fake_session(session_id: int) -> Any:
    session = SimpleNamespace(session_id=ua.NodeId(session_id))
    session.session_name = f"session-{session_id}"
    session.client_description = ua.ApplicationDescription()
    session.server_uri = "opc.tcp://server"
    session.endpoint_url = "opc.tcp://server"
    session.locale_ids = []
    session.requested_session_timeout = 60000.0
    session.max_response_message_size = 1234
    session.connection_time = datetime.now(UTC)
    session.last_contact = session.connection_time
    session.service_counters = {}
    session.unauthorized_request_count = 0
    session.channel_owner = None
    session.user = User()
    session.user_identity = None
    session.client_user_id_of_session = None
    session.client_user_id_history = []
    session.channel_security = None
    return session


def _noop() -> None:
    pass


def _fake_subscription_service() -> Any:
    return SimpleNamespace(subscriptions={})


def _fake_subscription(interval: float) -> Any:
    sub = SimpleNamespace()
    sub.data = ua.CreateSubscriptionResult()
    sub.data.RevisedPublishingInterval = interval
    sub.reset_diagnostics_counters = _noop
    return sub


def test_diagnostics_disabled_by_default() -> None:
    diag = ServerDiagnostics(_fake_subscription_service())
    assert diag.enabled is False
    diag.on_session_created(_fake_session(1))
    diag.on_request_rejected(ua.StatusCode(ua.StatusCodes.BadInternalError), ua.NodeId(1))
    summary = diag.snapshot()
    assert summary.CumulatedSessionCount == 0
    assert summary.RejectedRequestsCount == 0
    assert summary.CurrentSessionCount == 1


def test_snapshot_counts_and_inclusion_rules() -> None:
    service = _fake_subscription_service()
    diag = ServerDiagnostics(service)
    diag.on_enabled_flag_written(True)
    session = _fake_session(1)
    diag.on_session_created(session)
    diag.on_session_created(_fake_session(2))
    diag.on_session_created(_fake_session(3))
    diag.on_session_closed(session, SessionCloseReason.NORMAL, True)
    diag.on_session_closed(_fake_session(2), SessionCloseReason.TIMEOUT, True)
    diag.on_session_closed(_fake_session(3), SessionCloseReason.ABORT, True)
    activate_typeid = ua.NodeId(ua.ObjectIds.ActivateSessionRequest_Encoding_DefaultBinary)
    read_typeid = ua.NodeId(ua.ObjectIds.ReadRequest_Encoding_DefaultBinary)
    diag.on_request_rejected(ua.StatusCode(ua.StatusCodes.BadUserAccessDenied), activate_typeid)
    diag.on_request_rejected(ua.StatusCode(ua.StatusCodes.BadInternalError), read_typeid)
    summary = diag.snapshot()
    assert summary.CurrentSessionCount == 0
    assert summary.CumulatedSessionCount == 3
    assert summary.SessionTimeoutCount == 1
    assert summary.SessionAbortCount == 1
    assert summary.RejectedSessionCount == 1
    assert summary.SecurityRejectedSessionCount == 1
    assert summary.RejectedRequestsCount == 2
    assert summary.SecurityRejectedRequestsCount == 1

    service.subscriptions[10] = _fake_subscription(1000)
    service.subscriptions[11] = _fake_subscription(1000)
    service.subscriptions[12] = _fake_subscription(2000)
    diag.on_subscription_created()
    diag.on_subscription_created()
    summary = diag.snapshot()
    assert summary.CurrentSubscriptionCount == 3
    assert summary.CumulatedSubscriptionCount == 2
    assert summary.PublishingIntervalCount == 2

    diag.reset()
    summary = diag.snapshot()
    assert summary.CumulatedSessionCount == 0
    assert summary.RejectedRequestsCount == 0
    assert summary.CurrentSubscriptionCount == 3
    assert summary.CumulatedSubscriptionCount == 3
    assert summary.PublishingIntervalCount == 2


@pytest.mark.parametrize(
    "code",
    [
        ua.StatusCodes.BadSecurityChecksFailed,
        ua.StatusCodes.BadCertificateTimeInvalid,
        ua.StatusCodes.BadCertificateUriInvalid,
        ua.StatusCodes.BadCertificateUseNotAllowed,
        ua.StatusCodes.BadCertificateRevoked,
    ],
)
def test_certificate_and_security_check_rejections_count_as_security_rejections(code: int) -> None:
    diag = ServerDiagnostics(_fake_subscription_service())
    diag.on_enabled_flag_written(True)
    create_typeid = ua.NodeId(ua.ObjectIds.CreateSessionRequest_Encoding_DefaultBinary)
    diag.on_request_rejected(ua.StatusCode(code), create_typeid)
    summary = diag.snapshot()
    assert summary.SecurityRejectedSessionCount == 1
    assert summary.SecurityRejectedRequestsCount == 1


def test_unactivated_session_abort_is_not_counted() -> None:
    diag = ServerDiagnostics(_fake_subscription_service())
    diag.on_enabled_flag_written(True)
    session = _fake_session(1)
    diag.on_session_created(session)
    diag.on_session_closed(session, SessionCloseReason.ABORT, False)
    assert diag.snapshot().SessionAbortCount == 0


def test_disabled_freezes_counters_but_keeps_registry() -> None:
    service = _fake_subscription_service()
    diag = ServerDiagnostics(service)
    session = _fake_session(1)
    diag.on_session_created(session)
    diag.on_request_rejected(ua.StatusCode(ua.StatusCodes.BadUserAccessDenied), ua.NodeId(1))
    summary = diag.snapshot()
    assert summary.CumulatedSessionCount == 0
    assert summary.RejectedRequestsCount == 0
    assert summary.CurrentSessionCount == 1
    diag.on_session_closed(session, SessionCloseReason.NORMAL, True)
    assert diag.snapshot().CurrentSessionCount == 0
    diag.on_enabled_flag_written(True)
    assert diag.enabled is True
    diag.on_subscription_created()
    assert diag.snapshot().CumulatedSubscriptionCount == 1


def test_reset_on_enabled_flag_write() -> None:
    service = _fake_subscription_service()
    diag = ServerDiagnostics(service)
    diag.on_enabled_flag_written(True)
    diag.on_session_created(_fake_session(1))
    diag.on_request_rejected(ua.StatusCode(ua.StatusCodes.BadInternalError), ua.NodeId(1))
    diag.on_enabled_flag_written(True)
    assert diag.enabled is True
    summary = diag.snapshot()
    assert summary.CumulatedSessionCount == 1
    assert summary.RejectedRequestsCount == 0
    assert summary.CurrentSessionCount == 1


def test_node_values_cover_summary_and_children() -> None:
    service = _fake_subscription_service()
    diag = ServerDiagnostics(service)
    summary = diag.snapshot()
    values = diag.node_values(summary)
    assert len(values) == 16
    assert _SUMMARY_NODE in values
    for field in _SUMMARY_FIELDS:
        assert _child_node(field) in values, field
        assert values[_child_node(field)].VariantType == ua.VariantType.UInt32
    for array_node in (_SESSION_ARRAY_NODE, _SECURITY_ARRAY_NODE, _SUBSCRIPTION_ARRAY_NODE):
        array_variant = values[array_node]
        assert array_variant.VariantType == ua.VariantType.ExtensionObject
        assert array_variant.is_array
        assert array_variant.Value == []


def test_service_field_map_covers_all_service_counters() -> None:
    defaults = ua.SessionDiagnosticsDataType()
    expected = {
        field.name
        for field in fields(defaults)
        if field.name.endswith("Count") and isinstance(getattr(defaults, field.name), ua.ServiceCounterDataType)
    } - {"TotalRequestCount"}
    assert len(expected) == 28
    assert set(_SERVICE_FIELD_BY_TYPEID.values()) == expected


def test_request_counters() -> None:
    diag = ServerDiagnostics(_fake_subscription_service())
    diag.on_enabled_flag_written(True)
    session = _fake_session(1)
    diag.on_session_created(session)
    read_typeid = ua.NodeId(ua.ObjectIds.ReadRequest_Encoding_DefaultBinary)
    write_typeid = ua.NodeId(ua.ObjectIds.WriteRequest_Encoding_DefaultBinary)
    create_typeid = ua.NodeId(ua.ObjectIds.CreateSessionRequest_Encoding_DefaultBinary)
    publish_typeid = ua.NodeId(ua.ObjectIds.PublishRequest_Encoding_DefaultBinary)
    diag.on_request_processed(session, read_typeid, None)
    diag.on_request_processed(session, read_typeid, None)
    diag.on_request_processed(session, write_typeid, ua.StatusCode(ua.StatusCodes.BadInternalError))
    diag.on_request_processed(session, create_typeid, None)
    counters = session.service_counters
    assert counters["TotalRequestCount"].TotalCount == 4
    assert counters["TotalRequestCount"].ErrorCount == 1
    assert counters["ReadCount"].TotalCount == 2
    assert counters["ReadCount"].ErrorCount == 0
    assert counters["WriteCount"].TotalCount == 1
    assert counters["WriteCount"].ErrorCount == 1
    assert "CreateSessionCount" not in counters
    assert session.unauthorized_request_count == 0
    diag.on_request_processed(session, publish_typeid, ua.StatusCode(ua.StatusCodes.BadUserAccessDenied))
    assert session.unauthorized_request_count == 1
    assert counters["PublishCount"].TotalCount == 1
    assert counters["PublishCount"].ErrorCount == 1
    assert counters["TotalRequestCount"].TotalCount == 5
    foreign_typeid = ua.NodeId(ua.ObjectIds.ReadRequest_Encoding_DefaultBinary, 1)
    diag.on_request_processed(session, foreign_typeid, None)
    assert counters["TotalRequestCount"].TotalCount == 6
    assert counters["ReadCount"].TotalCount == 2
    entry = diag.session_snapshot(session)
    assert entry.TotalRequestCount.TotalCount == 6
    assert entry.TotalRequestCount.ErrorCount == 2
    assert entry.ReadCount.TotalCount == 2
    assert entry.WriteCount.ErrorCount == 1
    assert entry.UnauthorizedRequestCount == 1


def test_request_counters_not_collected_when_disabled() -> None:
    diag = ServerDiagnostics(_fake_subscription_service())
    session = _fake_session(1)
    diag.on_session_created(session)
    read_typeid = ua.NodeId(ua.ObjectIds.ReadRequest_Encoding_DefaultBinary)
    diag.on_request_processed(session, read_typeid, None)
    diag.on_request_processed(session, read_typeid, ua.StatusCode(ua.StatusCodes.BadUserAccessDenied))
    assert session.service_counters == {}
    assert session.unauthorized_request_count == 0


def test_reset_clears_session_counters() -> None:
    diag = ServerDiagnostics(_fake_subscription_service())
    session = _fake_session(1)
    diag.on_session_created(session)
    diag.on_enabled_flag_written(True)
    read_typeid = ua.NodeId(ua.ObjectIds.ReadRequest_Encoding_DefaultBinary)
    diag.on_request_processed(session, read_typeid, None)
    diag.on_request_processed(session, read_typeid, ua.StatusCode(ua.StatusCodes.BadUserAccessDenied))
    assert session.service_counters["ReadCount"].TotalCount == 2
    assert session.unauthorized_request_count == 1
    diag.on_enabled_flag_written(True)
    assert session.service_counters == {}
    assert session.unauthorized_request_count == 0
    diag.on_request_processed(session, read_typeid, None)
    assert session.service_counters["ReadCount"].TotalCount == 1


def test_session_snapshot_fields() -> None:
    service = _fake_subscription_service()
    diag = ServerDiagnostics(service)
    diag.on_enabled_flag_written(True)
    session = _fake_session(1)
    diag.on_session_created(session)
    sub = _fake_subscription(1000)
    sub.session_id = session.session_id
    sub.monitored_item_srv = SimpleNamespace(monitored_items_count=2)
    service.subscriptions[10] = sub
    foreign = _fake_subscription(2000)
    foreign.session_id = ua.NodeId(99)
    foreign.monitored_item_srv = SimpleNamespace(monitored_items_count=7)
    service.subscriptions[11] = foreign
    session.channel_owner = SimpleNamespace(_publish_requests=[object(), object()])
    read_typeid = ua.NodeId(ua.ObjectIds.ReadRequest_Encoding_DefaultBinary)
    diag.on_request_processed(session, read_typeid, None)
    entry = diag.session_snapshot(session)
    assert entry.SessionId == session.session_id
    assert entry.SessionName == "session-1"
    assert entry.ServerUri == "opc.tcp://server"
    assert entry.EndpointUrl == "opc.tcp://server"
    assert entry.ActualSessionTimeout == 60000.0
    assert entry.MaxResponseMessageSize == 1234
    assert entry.ClientConnectionTime == session.connection_time
    assert entry.ClientLastContactTime == session.last_contact
    assert entry.CurrentSubscriptionsCount == 1
    assert entry.CurrentMonitoredItemsCount == 2
    assert entry.CurrentPublishRequestsInQueue == 2
    assert entry.ReadCount.TotalCount == 1
    assert entry.UnauthorizedRequestCount == 0
    entry.ReadCount.TotalCount = 99
    assert session.service_counters["ReadCount"].TotalCount == 1


def test_session_security_snapshot_fields() -> None:
    diag = ServerDiagnostics(_fake_subscription_service())
    session = _fake_session(1)
    session.user = User(name="alice")
    session.user_identity = ("UserName", "alice")
    session.client_user_id_of_session = "alice"
    session.client_user_id_history = ["alice"]
    session.endpoint_url = "opc.tcp://server:4840/ua"
    session.channel_security = ChannelSecurity(
        b"cert-der",
        "http://opcfoundation.org/UA/SecurityPolicy#Basic256Sha256",
        ua.MessageSecurityMode.SignAndEncrypt,
    )
    entry = diag.session_security_snapshot(session)
    assert entry.SessionId == session.session_id
    assert entry.ClientUserIdOfSession == "alice"
    assert entry.ClientUserIdHistory == ["alice"]
    entry.ClientUserIdHistory.append("bob")
    assert session.client_user_id_history == ["alice"]
    assert entry.AuthenticationMechanism == "UserName"
    assert entry.Encoding == "UA Binary"
    assert entry.TransportProtocol == "opc.tcp"
    assert entry.SecurityMode == ua.MessageSecurityMode.SignAndEncrypt
    assert entry.SecurityPolicyUri == "http://opcfoundation.org/UA/SecurityPolicy#Basic256Sha256"
    assert entry.ClientCertificate == b"cert-der"

    anonymous = _fake_session(2)
    entry = diag.session_security_snapshot(anonymous)
    assert entry.ClientUserIdOfSession is None
    assert entry.ClientUserIdHistory == []
    assert entry.AuthenticationMechanism is None
    assert entry.Encoding == "UA Binary"
    assert entry.TransportProtocol == "opc.tcp"
    assert entry.SecurityMode == ua.MessageSecurityMode.Invalid
    assert entry.SecurityPolicyUri is None
    assert entry.ClientCertificate is None


def test_session_diagnostics_array_encoding_roundtrip() -> None:
    diag = ServerDiagnostics(_fake_subscription_service())
    diag.on_enabled_flag_written(True)
    session = _fake_session(1)
    diag.on_session_created(session)
    session.service_counters["ReadCount"] = ua.ServiceCounterDataType(3, 1)
    values = diag.node_values(diag.snapshot())
    variant = values[_SESSION_ARRAY_NODE]
    assert variant.VariantType == ua.VariantType.ExtensionObject
    assert variant.is_array
    decoded = variant_from_binary(Buffer(variant_to_binary(variant)))
    assert decoded.is_array
    assert len(decoded.Value) == 1
    assert decoded.Value[0] == diag.session_snapshot(session)

    empty_diag = ServerDiagnostics(_fake_subscription_service())
    empty_variant = empty_diag.node_values(empty_diag.snapshot())[_SESSION_ARRAY_NODE]
    assert empty_variant.Value == []
    decoded_empty = variant_from_binary(Buffer(variant_to_binary(empty_variant)))
    assert decoded_empty.is_array
    assert decoded_empty.Value == []


def test_session_security_diagnostics_array_encoding_roundtrip() -> None:
    diag = ServerDiagnostics(_fake_subscription_service())
    session = _fake_session(1)
    diag.on_session_created(session)
    session.user_identity = ("X509", b"cert")
    session.client_user_id_of_session = "alice"
    session.client_user_id_history = ["alice", "bob"]
    session.channel_security = ChannelSecurity(
        b"cert-der",
        "http://opcfoundation.org/UA/SecurityPolicy#Basic256Sha256",
        ua.MessageSecurityMode.Sign,
    )
    values = diag.node_values(diag.snapshot())
    variant = values[_SECURITY_ARRAY_NODE]
    assert variant.VariantType == ua.VariantType.ExtensionObject
    assert variant.is_array
    decoded = variant_from_binary(Buffer(variant_to_binary(variant)))
    assert decoded.is_array
    assert len(decoded.Value) == 1
    assert decoded.Value[0] == diag.session_security_snapshot(session)
    assert decoded.Value[0].ClientCertificate == b"cert-der"


async def test_create_session_tracks_negotiated_max_response_message_size(mocker: Any) -> None:
    from asyncua.server.address_space import AddressSpace
    from asyncua.server.internal_server import InternalServer
    from asyncua.server.internal_session import InternalSession
    from asyncua.server.subscription_service import SubscriptionService

    iserver = mocker.MagicMock(spec=InternalServer)
    iserver.min_session_timeout_ms = 100
    iserver.max_session_timeout_ms = 3600000
    iserver.certificate_validator = None

    aspace = AddressSpace()
    submgr = SubscriptionService(aspace, iserver)
    session = InternalSession(iserver, aspace, submgr, "test-session", external=False)
    params = ua.CreateSessionParameters(
        RequestedSessionTimeout=60000,
        MaxResponseMessageSize=65535,
    )
    await session.create_session(params)
    assert session.max_response_message_size == 65535


def test_subscription_diagnostics_snapshot_mapping() -> None:
    from asyncua.server.address_space import AddressSpace
    from asyncua.server.internal_subscription import InternalSubscription

    async def _callback(*args: Any, **kwargs: Any) -> None:
        pass

    data = ua.CreateSubscriptionResult()
    data.SubscriptionId = 42
    data.RevisedPublishingInterval = 500.0
    data.RevisedMaxKeepAliveCount = 20
    data.RevisedLifetimeCount = 100
    sub = InternalSubscription(data, AddressSpace(), _callback, ua.NodeId(7), priority=3)
    sub.modify_count = 1
    sub.enable_count = 2
    sub.disable_count = 1
    sub.republish_request_count = 4
    sub.republish_message_count = 6
    sub.republished_message_count = 5
    sub.transfer_request_count = 5
    sub.transferred_to_same_client_count = 5
    sub.publish_request_count = 6
    sub.datachange_notifications_count = 7
    sub.event_notifications_count = 8
    sub.late_publish_request_count = 9
    sub.discarded_message_count = 10
    sub.monitoring_queue_overflow_count = 11
    sub._keep_alive_count = 12
    sub._publish_cycles_count = 13

    service = _fake_subscription_service()
    service.subscriptions[42] = sub
    diag = ServerDiagnostics(service)
    variant = diag.node_values(diag.snapshot())[_SUBSCRIPTION_ARRAY_NODE]
    decoded = variant_from_binary(Buffer(variant_to_binary(variant)))
    assert decoded.is_array
    assert len(decoded.Value) == 1
    entry = decoded.Value[0]
    assert isinstance(entry, ua.SubscriptionDiagnosticsDataType)
    assert entry.SessionId == ua.NodeId(7)
    assert entry.SubscriptionId == 42
    assert entry.Priority == 3
    assert entry.PublishingInterval == 500.0
    assert entry.MaxKeepAliveCount == 20
    assert entry.MaxLifetimeCount == 100
    assert entry.MaxNotificationsPerPublish == 0
    assert entry.PublishingEnabled is True
    assert entry.ModifyCount == 1
    assert entry.EnableCount == 2
    assert entry.DisableCount == 1
    assert entry.RepublishRequestCount == 4
    assert entry.RepublishMessageRequestCount == 6
    assert entry.RepublishMessageCount == 5
    assert entry.TransferRequestCount == 5
    assert entry.TransferredToAltClientCount == 0
    assert entry.TransferredToSameClientCount == 5
    assert entry.PublishRequestCount == 6
    assert entry.DataChangeNotificationsCount == 7
    assert entry.EventNotificationsCount == 8
    assert entry.NotificationsCount == 15
    assert entry.LatePublishRequestCount == 9
    assert entry.CurrentKeepAliveCount == 12
    assert entry.CurrentLifetimeCount == 13
    assert entry.UnacknowledgedMessageCount == 0
    assert entry.DiscardedMessageCount == 10
    assert entry.MonitoredItemCount == 0
    assert entry.DisabledMonitoredItemCount == 0
    assert entry.MonitoringQueueOverflowCount == 11
    assert entry.NextSequenceNumber == 1
    assert entry.EventQueueOverflowCount == 0
