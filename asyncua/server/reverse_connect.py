"""
Server side of OPC UA Reverse Connect (Part 6, 7.1.3).

The server dials a TCP connection to a listening client and sends a ReverseHello.
The client then drives the usual handshake over that connection.

    server = Server()
    await server.init()
    server.reverse_connect = ReverseConnectConfig(
        clients=[ReverseConnectClientEntry(endpoint_url="opc.tcp://192.168.1.10:4840")],
    )
    async with server:
        ...
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from asyncua import ua

from ..common.connection import TransportLimits
from ..ua.ua_binary import uatcp_to_binary
from .binary_server_asyncio import OPCUAProtocol
from .internal_server import InternalServer

_logger = logging.getLogger(__name__)

DEFAULT_PORT = 4840


@dataclass
class ReverseConnectClientEntry:
    endpoint_url: str
    enabled: bool = True


@dataclass
class ReverseConnectConfig:
    """All durations are in milliseconds."""

    clients: list[ReverseConnectClientEntry] = field(default_factory=list)
    connect_interval: int = 15_000
    connect_timeout: int = 30_000
    reject_timeout: int = 60_000


class OPCUAReverseProtocol(OPCUAProtocol):
    def __init__(
        self,
        iserver: InternalServer,
        policies: list[Any],
        clients: list[OPCUAProtocol],
        closing_tasks: list[asyncio.Task[Any]],
        limits: TransportLimits,
        server_uri: str,
        server_endpoint_url: str,
    ) -> None:
        super().__init__(iserver, policies, clients, closing_tasks, limits)
        self.server_uri = server_uri
        self.server_endpoint_url = server_endpoint_url
        self.closed_event = asyncio.Event()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        super().connection_made(transport)
        if self.transport is None:
            return
        hello = ua.ReverseHello(ServerUri=self.server_uri, EndpointUrl=self.server_endpoint_url)
        self.transport.write(uatcp_to_binary(ua.MessageType.ReverseHello, hello))

    def connection_lost(self, exc: BaseException | None) -> None:
        super().connection_lost(exc)
        self.closed_event.set()


class ReverseConnectManager:
    """
    Keeps one reverse connection open to each enabled client entry, redialing when it closes.
    """

    def __init__(
        self,
        iserver: InternalServer,
        policies: list[Any],
        closing_tasks: list[asyncio.Task[Any]],
        limits: TransportLimits,
        server_uri: str,
        server_endpoint_url: str,
        config: ReverseConnectConfig,
    ) -> None:
        self.iserver = iserver
        self.policies = policies
        self.closing_tasks = closing_tasks
        self.limits = limits
        self.server_uri = server_uri
        self.server_endpoint_url = server_endpoint_url
        self.config = config
        self._clients: list[OPCUAProtocol] = []
        self._tasks: list[asyncio.Task[None]] = []

    async def start(self) -> None:
        for entry in self.config.clients:
            if entry.enabled:
                self._tasks.append(asyncio.create_task(self._connect_loop(entry)))

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    def _new_protocol(self) -> OPCUAReverseProtocol:
        return OPCUAReverseProtocol(
            self.iserver,
            self.policies,
            self._clients,
            self.closing_tasks,
            self.limits,
            self.server_uri,
            self.server_endpoint_url,
        )

    async def _connect_and_wait_until_closed(self, host: str, port: int) -> None:
        loop = asyncio.get_running_loop()
        async with asyncio.timeout(self.config.connect_timeout / 1000):
            _, protocol = await loop.create_connection(self._new_protocol, host, port)
        await protocol.closed_event.wait()

    async def _connect_loop(self, entry: ReverseConnectClientEntry) -> None:
        url = urlparse(entry.endpoint_url)
        port = url.port or DEFAULT_PORT
        while True:
            retry_delay = self.config.connect_interval
            try:
                await self._connect_and_wait_until_closed(url.hostname or "localhost", port)
            except ConnectionRefusedError:
                retry_delay = self.config.reject_timeout
                _logger.warning("Reverse connection to %s was refused", entry.endpoint_url)
            except (OSError, TimeoutError) as ex:
                _logger.warning("Could not open reverse connection to %s: %s", entry.endpoint_url, ex)
            await asyncio.sleep(retry_delay / 1000)
