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
from .uadp import UadpNetworkMessage, UadpUnprotect

logger = logging.getLogger(__name__)

UADP_DISCOVERY_ADDRESS: tuple[str, int] = ("224.0.2.14", 4840)


def _url_addr(url: str) -> tuple[str, int]:
    parsed = urlparse(url)
    if parsed.hostname is None:
        raise UaError(f"The UDP address {url} needs a host")
    return parsed.hostname, parsed.port if parsed.port is not None else 4840


def _get_address_adapter(address: NetworkAddressUrlDataType) -> tuple[tuple[str, int], str | None]:
    addr = None
    if address.NetworkInterface is not None:
        addr = address.NetworkInterface
    return _url_addr(str(address.Url)), addr


def _validate_interface(host: str | None) -> str | None:
    if host is None:
        return None
    try:
        ip_address(host)
    except ValueError:
        raise UaError(f"The NetworkInterface {host!r} must be an IP address") from None
    return host


def is_multicast_address(host: str) -> bool:
    try:
        return ip_address(host).is_multicast
    except ValueError:
        return False


@dataclass
class UdpSettings:
    """
    settings for the udp layer
    """

    Addr: tuple[str, int] | None = None  # Address, Port
    Reuse: bool = True  # Reuse Port
    TTL: int | None = None  # Sets the time to live for UDP
    Loopback: bool = True  # Sends Messages to loopback
    Adapter: tuple[str | None, int] | None = None  # Listening address
    DiscoveryRate: int = 0  # Interval in seconds of the discovery announcement task (0 disables it)
    DiscoveryAddr: tuple[str, int] | None = UADP_DISCOVERY_ADDRESS  # Address used for discovery announcements
    Url: InitVar[str | None] = None  # Url to generate the addr

    def __post_init__(self, Url: str | None) -> None:
        if Url is not None:
            self.Addr = _url_addr(Url)
        if self.Adapter is None:
            self.Adapter = (None, self.required_addr()[1])
        elif not self.Adapter[0]:
            self.Adapter = (None, self.Adapter[1])
        if self.DiscoveryAddr is None:
            self.DiscoveryAddr = UADP_DISCOVERY_ADDRESS

    def discovery_address(self) -> tuple[str, int]:
        return self.DiscoveryAddr or UADP_DISCOVERY_ADDRESS

    def required_addr(self) -> tuple[str, int]:
        if self.Addr is None:
            raise UaError("UdpSettings needs an Addr or a Url")
        return self.Addr

    def _listening_adapter(self) -> tuple[str | None, int]:
        if self.Adapter is None:
            return None, self.required_addr()[1]
        return self.Adapter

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
        host, port = self.required_addr()
        interface = self._listening_adapter()[0]
        return NetworkAddressUrlDataType("" if interface is None else interface, f"opc.udp://{host}:{port}")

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
                if key == "discovery_rate" and isinstance(value.Value, int):
                    self.DiscoveryRate = int(value.Value)
                if key == "discovery_address" and isinstance(value.Value, str):
                    self.DiscoveryAddr = _url_addr(value.Value)

    def get_key_value(self) -> list[KeyValuePair]:
        kvs = []
        if self.TTL is not None:
            kvs.append(KeyValuePair(QualifiedName("ttl"), Variant.from_python(self.TTL)))
        kvs.append(KeyValuePair(QualifiedName("reuse"), Variant.from_python(self.Reuse)))
        kvs.append(KeyValuePair(QualifiedName("loopback"), Variant.from_python(self.Loopback)))
        if self.DiscoveryRate:
            kvs.append(KeyValuePair(QualifiedName("discovery_rate"), Variant.from_python(self.DiscoveryRate)))
        if self.DiscoveryAddr is not None and self.DiscoveryAddr != UADP_DISCOVERY_ADDRESS:
            host, port = self.DiscoveryAddr
            kvs.append(
                KeyValuePair(
                    QualifiedName("discovery_address"),
                    Variant.from_python(f"opc.udp://{host}:{port}"),
                )
            )
        return kvs

    def create_socket(
        self,
        local_host: str | None = None,
    ) -> tuple[socket.socket, tuple[str, int] | tuple[str, int, int, int] | tuple[int, bytes], tuple[str, int]]:
        host, port = self._listening_adapter()
        interface = _validate_interface(host)
        destination = self.required_addr()
        try:
            family, typ, proto, _, addr = socket.getaddrinfo(*destination, 0, socket.SOCK_DGRAM)[0]
        except OSError as exc:
            raise UaError(f"Cannot resolve the UDP address {destination[0]}: {exc}") from exc
        sock = socket.socket(family, typ, proto)
        try:
            if self.Reuse:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            local: tuple[str, int]
            if family == socket.AF_INET:
                target = ip_address(addr[0])
                if self.Loopback:
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, self.Loopback)
                if self.TTL is not None:
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, self.TTL)
                if target.is_multicast:
                    if interface is not None:
                        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(interface))
                        join_interface = interface
                    else:
                        join_interface = "0.0.0.0"
                    membership = struct.pack("=4s4s", socket.inet_aton(str(target)), socket.inet_aton(join_interface))
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
                    local = ("0.0.0.0", port)
                else:
                    if str(target) == "255.255.255.255":
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    local = ("0.0.0.0", port) if interface is None else (interface, port)
            elif family == socket.AF_INET6:
                if self.Loopback:
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_LOOP, int(self.Loopback))
                if self.TTL is not None:
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, self.TTL)
                if ip_address(addr[0]).is_multicast:
                    membership = struct.pack("=16sI", socket.inet_pton(socket.AF_INET6, str(addr[0])), 0)
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_JOIN_GROUP, membership)
                    local = ("::", port)
                else:
                    local = ("::", port) if interface is None else (interface, port)
            else:
                raise NotImplementedError(f"Unsupported socket family {family}")
            if local_host is not None:
                local = (local_host, port)
            sock.bind(local)
        except OSError as exc:
            sock.close()
            raise UaError(f"Cannot set up a UDP socket for {destination} on interface {interface!r}: {exc}") from exc
        sock.setblocking(False)
        return (sock, addr, local)

    def join_multicast_group(self, sock: socket.socket, group: str, interface: str | None = None) -> None:
        """Adds a multicast group membership on an existing socket."""
        try:
            family, _, _, _, addr = socket.getaddrinfo(group, 0, socket.SOCK_DGRAM)[0]
        except OSError as exc:
            raise UaError(f"Cannot resolve the UDP address {group}: {exc}") from exc
        try:
            if family == socket.AF_INET:
                join_interface = interface if interface is not None else "0.0.0.0"
                membership = struct.pack(
                    "=4s4s", socket.inet_aton(str(ip_address(addr[0]))), socket.inet_aton(join_interface)
                )
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
            elif family == socket.AF_INET6:
                membership = struct.pack("=16sI", socket.inet_pton(socket.AF_INET6, str(addr[0])), 0)
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_JOIN_GROUP, membership)
            else:
                raise NotImplementedError(f"Unsupported socket family {family}")
        except OSError as exc:
            raise UaError(f"Cannot join the multicast group {group}: {exc}") from exc


_PUBLISHER_ID_WRAPPER_TYPES: dict[VariantType, type] = {
    VariantType.Byte: Byte,
    VariantType.UInt16: UInt16,
    VariantType.UInt32: UInt32,
    VariantType.UInt64: UInt64,
    VariantType.String: String,
}


def _publisher_id_value(publisher_id: Variant) -> Byte | UInt16 | UInt32 | UInt64 | String:
    """
    Return a PublisherId as the wrapper type that matches its VariantType.

    The UADP header encoder selects the wire type flags via isinstance checks,
    so storing a bare ``Variant.Value`` (losing the type) would either emit the
    id with the wrong type or raise when packing it. Wrapping here keeps the
    natural int/str inputs that flow through the connection working.
    """
    try:
        wrapper = _PUBLISHER_ID_WRAPPER_TYPES[publisher_id.VariantType]
    except KeyError:
        raise UaError(f"No valid publisher_id VariantType: {publisher_id.VariantType}") from None
    return wrapper(publisher_id.Value)


class OpcUdp(asyncio.DatagramProtocol):
    def __init__(self, cfg: UdpSettings, receiver: PubSubReceiver | None, publisher_id: Variant) -> None:
        super().__init__()
        self.cfg = cfg
        self.receiver = receiver
        self.publisher_id = _publisher_id_value(publisher_id)
        self._unprotect: UadpUnprotect | None = None

    def connection_made(self, transport: asyncio.DatagramTransport) -> None:  # type: ignore[override]
        self.transport = transport

    def set_unprotect(self, unprotect: UadpUnprotect) -> None:
        """
        Sets the hook that verifies and decrypts secured UADP messages before
        their payload is processed (Part 14 §7.2.4.4.3.2).
        """
        self._unprotect = unprotect

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            logger.debug("Received Datagram from %s - %s", addr, data)
            buffer = Buffer(data)
            msg = UadpNetworkMessage.from_binary(buffer, unprotect=self._unprotect)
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
            self.transport.sendto(msg.to_binary(), self.cfg.required_addr())

    def send_uadp_to(self, addr: tuple[str, int], msg: UadpNetworkMessage) -> None:
        logger.debug("Sending UadpMsg to %s - %s", addr, msg)
        self.transport.sendto(msg.to_binary(), addr)

    def set_receiver(self, receiver: PubSubReceiver) -> None:
        self.receiver = receiver

    def get_publisher_id(self) -> Byte | UInt16 | UInt32 | UInt64 | String:
        """
        Returns the publisher id for creating messages
        """
        return self.publisher_id
