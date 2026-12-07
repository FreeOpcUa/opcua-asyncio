"""
NetworkLayer for udp
"""

import asyncio
import logging
import socket
import struct
from dataclasses import InitVar, dataclass
from ipaddress import ip_address
from typing import Self
from urllib.parse import urlparse

from ..common.utils import Buffer
from ..ua import KeyValuePair
from ..ua.uaerrors import UaError
from ..ua.uaprotocol_auto import (
    NetworkAddressUrlDataType,
    PubSubConnectionDataType,
)
from ..ua.uatypes import (
    Byte,
    QualifiedName,
    String,
    UInt16,
    UInt32,
    UInt64,
    Variant,
    VariantType,
)
from .connection import PubSubReceiver
from .uadp import UadpNetworkMessage

logger = logging.getLogger(__name__)


def _get_address_adapter(address: NetworkAddressUrlDataType) -> tuple[tuple[str, int], str | None]:
    addr = None
    if address.NetworkInterface is not None:
        addr = address.NetworkInterface
    url = urlparse(str(address.Url))
    if url.hostname is None:
        raise UaError(f"The UDP address {address.Url} needs a host")
    return (url.hostname, url.port if url.port is not None else 4840), addr


@dataclass
class UdpSettings:
    """
    settings for the udp layer
    """

    Addr: tuple[str, int] = None  # Address, Port
    Reuse: bool = True  # Reuse Port
    TTL: int | None = None  # Sets the time to live for UDP
    Loopback: bool = True  # Sends Messages to loopback
    Adapter: tuple[str | None, int] = None  # Listening address
    Url: InitVar[str | None] = None  # Url to generate the addr

    def __post_init__(self, Url: str | None) -> None:
        if Url is not None:
            url = urlparse(Url)
            port = url.port if url.port is not None else 4840
            self.Addr = (url.hostname, port)
        if self.Adapter is None:
            self.Adapter = (None, self.Addr[1])

    @classmethod
    def from_cfg(cls, cfg: PubSubConnectionDataType) -> Self:
        address = cfg.Address
        if not isinstance(address, NetworkAddressUrlDataType):
            raise UaError(f"A UDP connection needs a NetworkAddressUrlDataType address, got {address}")
        addr, adpater = _get_address_adapter(address)
        s = cls(addr, Adapter=(adpater, addr[1]))
        s.set_key_value(cfg.ConnectionProperties)
        return s

    def get_address(self) -> NetworkAddressUrlDataType:
        adapter = "" if self.Adapter[0] is None else self.Adapter[0]
        return NetworkAddressUrlDataType(adapter, f"opc.udp://{self.Addr[0]}:{self.Addr[1]}")

    def set_key_value(self, kvs: list[KeyValuePair] | None) -> None:
        if kvs is not None:
            for kv in kvs:
                key = kv.Key.Name
                value = kv.Value
                if key == "ttl":
                    self.TTL = value.Value
                if key == "loopback" and value.VariantType == VariantType.Boolean:
                    self.Loopback = value.Value
                if key == "reuse" and value.VariantType == VariantType.Boolean:
                    self.Reuse = value.Value

    def get_key_value(self) -> list[KeyValuePair]:
        kvs = []
        if self.TTL is not None:
            kvs.append(KeyValuePair(QualifiedName("ttl"), Variant.from_python(self.TTL)))
        kvs.append(KeyValuePair(QualifiedName("reuse"), Variant.from_python(self.Reuse)))
        kvs.append(KeyValuePair(QualifiedName("loopback"), Variant.from_python(self.Loopback)))
        return kvs

    def create_socket(
        self,
    ) -> tuple[socket.socket, tuple[str, int] | tuple[str, int, int, int] | tuple[int, bytes], tuple[str, int]]:
        family, typ, proto, _, addr = socket.getaddrinfo(self.Addr[0], self.Addr[1], 0, socket.SOCK_DGRAM)[0]
        sock = socket.socket(family, typ, proto)
        if self.Reuse:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if sock.family == socket.AF_INET:
            host, port = self.Adapter
            local = ("0.0.0.0", port) if host is None else (host, port)
            if self.Loopback:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, self.Loopback)
            if self.TTL is not None:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, self.TTL)
            try:
                if ip_address(addr[0]).is_multicast:
                    req = struct.pack("=4sl", socket.inet_aton(str(addr[0])), socket.INADDR_ANY)
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, req)
            except ValueError:
                # Invalid IPAddress => no multicast
                pass
        elif sock.family == socket.AF_INET6:
            host, port = self.Adapter
            local = ("::", port) if host is None else (host, port)
            if self.Loopback:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_LOOP, int(self.Loopback))
            if self.TTL is not None:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, self.TTL)
            try:
                if ip_address(addr[0]).is_multicast:
                    req = struct.pack("=16si", socket.inet_pton(socket.AF_INET6, str(addr[0])), 0)
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_JOIN_GROUP, req)
            except ValueError:
                # Invalid IPAddress => no multicast
                pass
        else:
            raise NotImplementedError("Unsupported socket family f{sock.family}")
        sock.setblocking(False)
        sock.bind(local)
        return (sock, addr, local)


class OpcUdp(asyncio.DatagramProtocol):
    def __init__(self, cfg: UdpSettings, receiver: PubSubReceiver | None, publisher_id: Variant) -> None:
        super().__init__()
        self.cfg = cfg
        self.receiver = receiver
        self.publisher_id = publisher_id.Value

    def connection_made(self, transport: asyncio.transports.BaseTransport) -> None:
        if not isinstance(transport, asyncio.transports.DatagramTransport):
            raise TypeError(f"OpcUdp needs a datagram transport, got {transport}")
        self.transport = transport

    def datagram_received(self, data: bytes, source: tuple[str, int]) -> None:
        try:
            logger.debug("Received Datagram from %s - %s", source, data)
            buffer = Buffer(data)
            msg = UadpNetworkMessage.from_binary(buffer)
            logger.debug(msg)
            if self.receiver is not None:
                # FIXME: cor should be used
                _coro = asyncio.ensure_future(self.receiver.got_uadp(msg))  # noqa: RUF006
            else:
                logger.warning("No receiver set — dropping UADP message")
        except Exception:
            logging.exception("Received Invalid UadpPacket")

    def send_uadp(self, msgs: list[UadpNetworkMessage]) -> None:
        for msg in msgs:
            logger.debug("Sending UadpMsg %s", msg)
            self.transport.sendto(msg.to_binary(), self.cfg.Addr)

    def set_receiver(self, receiver: PubSubReceiver) -> None:
        self.receiver = receiver

    def get_publisher_id(self) -> Byte | UInt16 | UInt32 | UInt64 | String:
        """
        Returns the publisher id for creating messages
        """
        return self.publisher_id
