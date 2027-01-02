import asyncio

import pytest

from asyncua import Client
from asyncua.client.ua_client import UaClientState

pytestmark = pytest.mark.asyncio


async def test_issue1863_check_connection_raises_when_marked_disconnected_while_reconnecting() -> None:
    c = Client(url="opc.tcp://127.0.0.1:4840", reconnect_request_timeout=30.0)
    c.uaclient.enter_reconnecting()

    task = asyncio.create_task(c.check_connection())
    await asyncio.sleep(0)
    c.uaclient.mark_disconnected()

    try:
        with pytest.raises(ConnectionError, match="disconnected"):
            await asyncio.wait_for(task, timeout=2.0)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_issue1863_check_connection_raises_when_disconnecting_while_reconnecting() -> None:
    c = Client(url="opc.tcp://127.0.0.1:4840", reconnect_request_timeout=30.0)
    c.uaclient.enter_reconnecting()

    task = asyncio.create_task(c.check_connection())
    await asyncio.sleep(0)
    c.uaclient._set_state(UaClientState.DISCONNECTING)

    try:
        with pytest.raises(ConnectionError, match="disconnecting"):
            await asyncio.wait_for(task, timeout=2.0)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_issue1863_check_connection_returns_once_reconnected() -> None:
    c = Client(url="opc.tcp://127.0.0.1:4840", reconnect_request_timeout=30.0)
    c.uaclient.enter_reconnecting()

    task = asyncio.create_task(c.check_connection())
    await asyncio.sleep(0)
    assert not task.done()
    c.uaclient._set_state(UaClientState.CONNECTED)

    await asyncio.wait_for(task, timeout=2.0)


async def test_issue1863_check_connection_raises_immediately_when_already_disconnected() -> None:
    c = Client(url="opc.tcp://127.0.0.1:4840", reconnect_request_timeout=30.0)
    c.uaclient.mark_disconnected()

    with pytest.raises(ConnectionError, match="disconnected"):
        await c.check_connection()
