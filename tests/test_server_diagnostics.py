"""Tests for the ServerDiagnostics counters (OPC UA Part 5, section 6.3.3 and 12.9)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest

from asyncua import Client, Server, ua
from asyncua.common.subscription import DataChangeEvent
from asyncua.server.server_diagnostics import ServerDiagnostics, SessionCloseReason

from .conftest import find_free_port

_SUMMARY_NODE = ua.NodeId(ua.ObjectIds.Server_ServerDiagnostics_ServerDiagnosticsSummary)
_ENABLED_FLAG_NODE = ua.NodeId(ua.ObjectIds.Server_ServerDiagnostics_EnabledFlag)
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


async def _start_server(port: int, enable_diagnostics: bool = False) -> Server:
    srv = Server()
    await srv.init()
    srv.set_endpoint(f"opc.tcp://127.0.0.1:{port}")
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


def _fake_session(session_id: int) -> Any:
    return SimpleNamespace(session_id=ua.NodeId(session_id))


def _fake_subscription_service() -> Any:
    return SimpleNamespace(subscriptions={})


def _fake_subscription(interval: float) -> Any:
    sub = SimpleNamespace()
    sub.data = ua.CreateSubscriptionResult()
    sub.data.RevisedPublishingInterval = interval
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
    assert len(values) == 13
    assert _SUMMARY_NODE in values
    for field in _SUMMARY_FIELDS:
        assert _child_node(field) in values, field
        assert values[_child_node(field)].VariantType == ua.VariantType.UInt32
