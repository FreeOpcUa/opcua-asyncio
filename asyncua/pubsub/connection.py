"""
Connection which sends/generates and receives/handles pubsub message
over the network
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Self

from ..common.event_objects import PubSubTransportLimitsExceedEvent
from ..common.instantiate_util import instantiate
from ..common.methods import uamethod
from ..common.node import Node
from ..common.utils import Buffer
from ..pubsub.information_model import PubSubInformationModel
from ..ua import (
    Byte,
    EndpointDescription,
    Int32,
    LocalizedText,
    NodeId,
    NodeIds,
    ObjectIds,
    PubSubConnectionDataType,
    PubSubState,
    QualifiedName,
    String,
    UInt16,
    UInt32,
    UInt64,
    Variant,
    VariantType,
)
from ..ua.status_codes import StatusCodes
from ..ua.uaerrors import UaError, UaStatusCodeError
from ..ua.uaprotocol_auto import (
    BrokerConnectionTransportDataType,
    JsonDataSetReaderMessageDataType,
    JsonNetworkMessageContentMask,
    JsonWriterGroupMessageDataType,
    MessageSecurityMode,
    ReaderGroupDataType,
    UadpDataSetReaderMessageDataType,
    WriterGroupDataType,
)
from .json_message import JsonMetaDataMsg, JsonNetworkMsg
from .key_service import (
    UadpKeyPullResult,
    UadpKeyPullSession,
    UadpKeyServiceClient,
    UadpKeyServiceCredentials,
    UadpKeyServiceEndpoint,
    UadpKeyServiceError,
    validate_security_key_services,
)
from .mqtt import (
    MQTT_JSON_PROFILE,
    TYPE_APPLICATION,
    TYPE_DATA,
    TYPE_ENDPOINTS,
    MqttClient,
    MqttMessage,
    MqttSettings,
    build_topic,
    metadata_topic,
    qos_from_broker,
    reader_data_filter,
    reader_metadata_filter,
    topic_matches,
)
from .mqtt_json import MqttJsonTransport
from .protocols import IPubSub, PubSubReceiver
from .reader import DataSetReader, ReaderGroup
from .security import (
    UadpKeyStore,
    UadpMessageProtector,
    UadpSecurityContext,
    UadpUnknownSecurityTokenError,
)
from .uadp import (
    UADP_ANNOUNCEMENT_TYPE_CONNECTION_CONFIG,
    UadpDiscoveryAnnouncement,
    UadpDiscoveryProbe,
    UadpHeader,
    UadpNetworkMessage,
)
from .udp import OpcUdp, UdpSettings, is_multicast_address
from .utils import browse_name
from .writer import WriterGroup

if TYPE_CHECKING:
    from ..client.client import Client
    from ..server.server import Server


logger = logging.getLogger(__name__)


UDP_UADP_PROFILE = String("http://opcfoundation.org/UA-Profile/Transport/pubsub-udp-uadp")

_PROBE_RESPONSE_MIN_INTERVAL = 0.5


class PubSubConnection(PubSubInformationModel):
    _app: IPubSub | None

    def __init__(self, cfg: PubSubConnectionDataType) -> None:
        """
        Inits a PubSubConnection from opcua PubSubConnectionDataType
        """
        super().__init__()
        self._app = None
        self._cfg = cfg
        if self._cfg.PublisherId.VariantType not in [
            VariantType.Byte,
            VariantType.UInt16,
            VariantType.UInt32,
            VariantType.UInt64,
            VariantType.String,
        ]:
            raise UaError(f"No valid publisher_id: {self._cfg.PublisherId}")
        if self._cfg.TransportProfileUri not in (UDP_UADP_PROFILE, MQTT_JSON_PROFILE):
            raise UaError(f"Not supported PubSub Profile: {self._cfg.TransportProfileUri}")
        self._mqtt_client: MqttClient | None = None
        self._mqtt_filters: list[str] = []
        self._network_factory: Any = OpcUdp
        self._network_settings: Any
        if self._cfg.TransportProfileUri == MQTT_JSON_PROFILE:
            url = str(getattr(self._cfg.Address, "Url", "") or MqttSettings.url)
            transport_settings = self._cfg.TransportSettings
            self._network_settings = MqttSettings.from_key_value(
                url,
                self._cfg.ConnectionProperties,
                transport_settings if isinstance(transport_settings, BrokerConnectionTransportDataType) else None,
            )
        else:
            self._network_settings = UdpSettings.from_cfg(self._cfg)
        self._writer_groups = [WriterGroup(cfg) for cfg in self._cfg.WriterGroups]
        self._reader_groups = [ReaderGroup(cfg) for cfg in self._cfg.ReaderGroups]
        self._validate_security_settings()
        self._receiver: PubSubReceiver = self
        self._transport: asyncio.DatagramTransport | None = None
        self._protocol: OpcUdp | None = None
        self._security_key_store = UadpKeyStore()
        self._reader_security: UadpSecurityContext | None = None
        self._key_service_client: UadpKeyServiceClient | None = None
        self._key_pull_sessions: dict[str, UadpKeyPullSession] = {}
        self._discovery_transport: asyncio.DatagramTransport | None = None
        self._mqtt_transport: MqttJsonTransport | None = None
        self._writer_tasks: asyncio.Future[list[None]] | None = None
        self._reader_tasks = None
        self._announcement_task: asyncio.Task[None] | None = None
        self._announcement_seq = 0
        self._last_probe_answer: float = 0.0
        self._nodes: dict[NodeId, Node] = {}

    @staticmethod
    def _publisher_variant(publisher_id: Byte | UInt16 | UInt32 | UInt64 | String | Variant) -> Variant:
        if isinstance(publisher_id, Byte):
            return Variant(publisher_id, VariantType.Byte)
        if isinstance(publisher_id, UInt16):
            return Variant(publisher_id, VariantType.UInt16)
        if isinstance(publisher_id, UInt32):
            return Variant(publisher_id, VariantType.UInt32)
        if isinstance(publisher_id, UInt64):
            return Variant(publisher_id, VariantType.UInt64)
        if isinstance(publisher_id, int):
            return Variant(publisher_id, VariantType.UInt32)
        if isinstance(publisher_id, str) or isinstance(publisher_id, String):
            return Variant(publisher_id, VariantType.String)
        if isinstance(publisher_id, Variant):
            return publisher_id
        raise UaError(f"No valid publisher_id: {publisher_id}")

    @classmethod
    def mqtt_json(
        cls,
        name: str,
        publisher_id: Byte | UInt16 | UInt32 | UInt64 | String | Variant,
        mqtt_client: MqttClient | None = None,
        settings: MqttSettings | None = None,
        reader_groups: list[ReaderGroup] | None = None,
        writer_groups: list[WriterGroup] | None = None,
    ) -> Self:
        """
        Creates a JSON over MQTT Connection
        mqtt_client: any object implementing the MqttClient protocol, it is not created or configured here
        settings: topic prefix, default QoS and broker address
        """
        settings = settings or MqttSettings()
        cfg = PubSubConnectionDataType(
            Name=String(name),
            Enabled=True,
            PublisherId=cls._publisher_variant(publisher_id),
            TransportProfileUri=MQTT_JSON_PROFILE,
            Address=settings.get_address(),
            ConnectionProperties=settings.get_key_value(),
            TransportSettings=BrokerConnectionTransportDataType(
                ResourceUri=settings.resource_uri,
                AuthenticationProfileUri=settings.authentication_profile_uri,
            ),
        )
        o = cls(cfg)
        o._mqtt_client = mqtt_client
        o._network_settings = settings
        if writer_groups is not None:
            o._writer_groups = writer_groups
        if reader_groups is not None:
            o._reader_groups = reader_groups
        return o

    def set_mqtt_client(self, mqtt_client: MqttClient, settings: MqttSettings | None = None) -> None:
        """
        Injects the MqttClient of a connection which was created from a configuration
        """
        self._mqtt_client = mqtt_client
        if settings is not None:
            self._network_settings = settings

    def set_key_service_client(self, client: Client, credentials: UadpKeyServiceCredentials | None = None) -> None:
        """
        Registers the client used to pull UADP message keys from the Security
        Key Service (Part 14 §8.3.2).

        The client must point at the SKS server and use an encrypted channel
        security policy: GetSecurityKeys shall return Bad_SecurityModeInsufficient
        without encryption. Without credentials the SKS channel uses the
        ANONYMOUS identity; UadpKeyServiceCredentials selects USERNAME. If the
        client is not connected yet, start() connects it and applies the
        credentials; disconnecting the client stays the application's task.
        """
        self._key_service_client = UadpKeyServiceClient(client, credentials)

    @classmethod
    def udp_uadp(
        cls,
        name: str,
        publisher_id: Byte | UInt16 | UInt32 | UInt64 | String | Variant,
        network_cfg: UdpSettings,
        reader_groups: list[ReaderGroup] | None = None,
        writer_groups: list[WriterGroup] | None = None,
    ) -> Self:
        """
        Creates UDP UADP Connection
        """
        pubid = cls._publisher_variant(publisher_id)
        address = network_cfg.get_address()
        properties = network_cfg.get_key_value()
        cfg = PubSubConnectionDataType(
            Name=String(name),
            Enabled=True,
            PublisherId=pubid,
            TransportProfileUri=UDP_UADP_PROFILE,
            Address=address,  # this assignment is valid
            ConnectionProperties=properties,
        )
        o = cls(cfg)
        if writer_groups is not None:
            o._writer_groups = writer_groups
        if reader_groups is not None:
            o._reader_groups = reader_groups
        o._validate_security_settings()
        return o

    async def get_name(self) -> String | None:
        """
        the name of the connection
        """
        if self.model_is_init():
            return await self._get_node_name()
        return self._cfg.Name

    async def add_writer_group(self, writer_group: WriterGroup) -> None:
        """
        Adds a writer group
        """
        self._validate_group_security(
            "WriterGroup",
            writer_group._cfg.Name,
            writer_group._cfg.SecurityMode,
            writer_group._cfg.SecurityGroupId,
            writer_group._cfg.SecurityKeyServices,
        )
        self._cfg.WriterGroups.append(writer_group._cfg)
        self._writer_groups.append(writer_group)
        if self._node is not None and self._server is not None:
            await writer_group._init_information_model(self._node, self._server, self._app)

    async def add_reader_group(self, reader: ReaderGroup) -> None:
        """
        Adds a reader group
        """
        self._validate_reader_group_security(reader)
        self._cfg.ReaderGroups.append(reader._cfg)
        self._reader_groups.append(reader)
        if self._node is not None and self._server is not None:
            await reader._init_information_model(self._node, self._server)

    def _validate_group_security(
        self,
        kind: str,
        name: String | None,
        security_mode: MessageSecurityMode,
        security_group_id: String | None,
        security_key_services: list[EndpointDescription],
    ) -> None:
        if security_mode in (MessageSecurityMode.Sign, MessageSecurityMode.SignAndEncrypt):
            # Part 14 §6.2.5.4 Table 40: secured PubSub groups name their
            # SecurityGroupId and describe the key services serving it.
            if not security_group_id:
                raise UaError(
                    f"UADP message security ({security_mode.name}) in {kind} '{name}' requires a SecurityGroupId"
                )
            if not security_key_services:
                raise UaError(
                    f"UADP message security ({security_mode.name}) in {kind} '{name}' "
                    "requires SecurityKeyServices (Part 14 Table 40)"
                )
            validate_security_key_services(kind, name, security_key_services)
        elif security_group_id or security_key_services:
            logger.warning(
                "UADP %s '%s' sets SecurityGroupId/SecurityKeyServices with unsecured SecurityMode (%s)",
                kind,
                name,
                security_mode.name,
            )

    def _validate_reader_group_security(self, group: ReaderGroup) -> None:
        self._validate_group_security(
            "ReaderGroup",
            group._cfg.Name,
            group._cfg.SecurityMode,
            group._cfg.SecurityGroupId,
            group._cfg.SecurityKeyServices,
        )
        for reader in group._reader:
            self._validate_group_security(
                "DataSetReader",
                reader._cfg.Name,
                reader._cfg.SecurityMode,
                reader._cfg.SecurityGroupId,
                reader._cfg.SecurityKeyServices,
            )

    def _validate_security_settings(self) -> None:
        if self._cfg.TransportProfileUri == MQTT_JSON_PROFILE:
            return
        for writer_group in self._writer_groups:
            self._validate_group_security(
                "WriterGroup",
                writer_group._cfg.Name,
                writer_group._cfg.SecurityMode,
                writer_group._cfg.SecurityGroupId,
                writer_group._cfg.SecurityKeyServices,
            )
        for reader_group in self._reader_groups:
            self._validate_reader_group_security(reader_group)

    def _init_writer_group_security(self, writer_group: WriterGroup) -> None:
        mode = writer_group._cfg.SecurityMode
        if mode not in (MessageSecurityMode.Sign, MessageSecurityMode.SignAndEncrypt):
            return
        security_group_id = writer_group._cfg.SecurityGroupId
        if not security_group_id:
            raise UaError(
                f"WriterGroup '{writer_group._cfg.Name}' uses UADP message security "
                f"({mode.name}) without a SecurityGroupId"
            )
        writer_group._security_protector = UadpMessageProtector(
            str(security_group_id),
            mode,
            self._security_key_store,
            # Part 14 Table 154 bit 3: the FORCE_KEY_RESET grace period is at
            # least five times the KeepAliveTime; the protector works in seconds.
            keep_alive_time=float(writer_group._cfg.KeepAliveTime) / 1000.0,
        )

    def _secured_security_group_ids(self) -> list[str]:
        """
        SecurityGroupIds used by writer groups, reader groups and DataSetReaders
        configured with UADP message security, in configuration order.
        """
        secured = (MessageSecurityMode.Sign, MessageSecurityMode.SignAndEncrypt)
        group_ids: list[str] = []

        def collect(security_mode: MessageSecurityMode, security_group_id: String | None) -> None:
            if security_mode in secured and security_group_id:
                group_id = str(security_group_id)
                if group_id not in group_ids:
                    group_ids.append(group_id)

        for writer_group in self._writer_groups:
            collect(writer_group._cfg.SecurityMode, writer_group._cfg.SecurityGroupId)
        for reader_group in self._reader_groups:
            collect(reader_group._cfg.SecurityMode, reader_group._cfg.SecurityGroupId)
            for reader in reader_group._reader:
                collect(reader._cfg.SecurityMode, reader._cfg.SecurityGroupId)
        return group_ids

    def _secured_key_service_endpoints(self) -> list[UadpKeyServiceEndpoint]:
        """
        The validated SecurityKeyServices endpoints of all secured writer
        groups, reader groups and DataSetReaders, in configuration order.
        """
        secured = (MessageSecurityMode.Sign, MessageSecurityMode.SignAndEncrypt)
        endpoints: list[UadpKeyServiceEndpoint] = []

        def collect(
            kind: str,
            name: String | None,
            security_mode: MessageSecurityMode,
            security_key_services: list[EndpointDescription],
        ) -> None:
            if security_mode in secured:
                endpoints.extend(validate_security_key_services(kind, name, security_key_services))

        for writer_group in self._writer_groups:
            collect(
                "WriterGroup",
                writer_group._cfg.Name,
                writer_group._cfg.SecurityMode,
                writer_group._cfg.SecurityKeyServices,
            )
        for reader_group in self._reader_groups:
            collect(
                "ReaderGroup",
                reader_group._cfg.Name,
                reader_group._cfg.SecurityMode,
                reader_group._cfg.SecurityKeyServices,
            )
            for reader in reader_group._reader:
                collect(
                    "DataSetReader",
                    reader._cfg.Name,
                    reader._cfg.SecurityMode,
                    reader._cfg.SecurityKeyServices,
                )
        return endpoints

    def _check_key_service_channel_policy(self) -> None:
        """
        Part 14 Table 40: the SecurityPolicyUri of a SERVER SecurityKeyServices
        endpoint is the policy to use to connect to the SKS; the channel
        policy the application configured on the key service client must use
        it. A null or empty URI leaves the choice to the pull client (the
        best available policy it supports), so it is unconstrained.
        """
        if self._key_service_client is None:
            return
        explicit = {
            endpoint.security_policy_uri
            for endpoint in self._secured_key_service_endpoints()
            if not endpoint.security_policy_is_default
        }
        if not explicit:
            return
        channel_uri = self._key_service_client.channel_security_policy_uri
        if channel_uri not in explicit:
            raise UadpKeyServiceError(
                f"Key service client channel security policy '{channel_uri}' is not among the SecurityPolicyUri "
                f"values of the SecurityKeyServices ({', '.join(sorted(explicit))}) (Part 14 Table 40)"
            )

    async def _start_key_pull_sessions(self) -> None:
        """
        Starts one key pull session per secured SecurityGroupId (Part 14
        §5.4.5.3). The first GetSecurityKeys call is awaited inline so the
        components start in the right state; failed pulls retry in the
        background at a faster rate than the KeyLifetime.
        """
        group_ids = self._secured_security_group_ids()
        if not group_ids:
            return
        if self._key_service_client is None:
            raise UaError(
                "UADP message security requires a key service client: call set_key_service_client() before start()"
            )
        self._check_key_service_channel_policy()
        fetch = self._key_service_client.get_security_keys
        for group_id in group_ids:
            session = UadpKeyPullSession(group_id, self._security_key_store, fetch, on_result=self._on_key_pull_result)
            self._key_pull_sessions[group_id] = session
            await session.start()

    async def _stop_key_pull_sessions(self) -> None:
        for session in self._key_pull_sessions.values():
            await session.stop()
        self._key_pull_sessions.clear()

    async def _mark_failed_key_pulls_preoperational(self) -> None:
        """
        Part 14 §5.4.5.3: reader groups whose initial key pull failed stay
        PreOperational; a later successful pull recovers them.
        """
        for group_id, session in self._key_pull_sessions.items():
            if session.last_pull_succeeded:
                continue
            for reader_group in self._reader_groups:
                if self._reader_group_uses_security_group(reader_group, group_id):
                    if await reader_group.get_state() == PubSubState.Operational:
                        await reader_group._set_state(PubSubState.PreOperational)

    async def _on_key_pull_result(self, security_group_id: str, result: UadpKeyPullResult | None) -> None:
        """
        Recovers reader groups from PreOperational once keys are installed
        (Part 14 §5.4.5.3).
        """
        if result is None:
            return
        for reader_group in self._reader_groups:
            if not self._reader_group_uses_security_group(reader_group, security_group_id):
                continue
            if await reader_group.get_state() == PubSubState.PreOperational:
                await reader_group._set_state(PubSubState.Operational)

    def _reader_group_uses_security_group(self, reader_group: ReaderGroup, security_group_id: str) -> bool:
        security_mode = reader_group._cfg.SecurityMode
        if security_mode not in (MessageSecurityMode.Sign, MessageSecurityMode.SignAndEncrypt):
            return False
        return str(reader_group._cfg.SecurityGroupId or "") == security_group_id

    def _on_force_key_reset(self, token_id: int) -> None:
        """
        Part 14 Table 154 bit 3: a verified FORCE_KEY_RESET flag means the
        publisher is rotating its keys; request fresh keys. The sessions
        coalesce the requests.
        """
        logger.debug("UADP FORCE_KEY_RESET received with SecurityTokenId %s; requesting new keys", token_id)
        for session in self._key_pull_sessions.values():
            session.request_pull()

    def _unprotect_uadp(self, msg: UadpNetworkMessage, data: Buffer) -> Buffer:
        """
        Unprotect hook installed on the protocol: verifies and decrypts
        secured messages (Part 14 §7.2.4.4.3.2). An unknown SecurityTokenId
        triggers a key re-pull (Part 14 §8.3.2); the message is dropped
        either way and verified by a later pull.
        """
        context = self._reader_security
        if context is None:
            raise UaError("No UADP message security context installed")
        try:
            return context.unprotect(msg, data)
        except UadpUnknownSecurityTokenError:
            for session in self._key_pull_sessions.values():
                session.request_pull()
            raise

    def get_config(self) -> PubSubConnectionDataType:
        """
        Returns the PubSubConnection configuration.
        """
        return self._cfg

    def get_writer_group(self, name: String | None) -> WriterGroup | None:
        """
        Returns a writer group via name, if found.
        """
        return next((w for w in self._writer_groups if w._cfg.Name == name), None)

    def get_reader_group(self, name: String | None) -> ReaderGroup | None:
        """
        Returns a reader group via name, if found.
        """
        return next((r for r in self._reader_groups if r.get_name() == name), None)

    async def remove_reader_group(self, name: String | None) -> None:
        """
        Removes a reader group from the connection
        """
        r = self.get_reader_group(name)
        if r is not None and r._node is not None:
            await r._node.delete()
            del r

    async def remove_writer_group(self, name: String | None) -> None:
        """
        Removes a writer group from the connection
        """
        w = self.get_writer_group(name)
        if w is not None and w._node is not None:
            await w._node.delete()
            # del w._meta #No meta in DataSetWriter
            del w

    async def start(self) -> None:
        """
        Starts the connection, which listens to incoming messages
        and sends messages from writers
        """
        logging.info("Starting Connection %s", await self.get_name())
        is_json = self._cfg.TransportProfileUri == MQTT_JSON_PROFILE
        self._validate_security_settings()
        for group in self._writer_groups:
            msg_cfg = group.get_msg_cfg()
            if isinstance(msg_cfg, JsonWriterGroupMessageDataType) != is_json:
                raise UaError("WriterGroup message encoding does not match the connection transport")
            if isinstance(msg_cfg, JsonWriterGroupMessageDataType):
                WriterGroup._validate_keepalive(group._cfg.PublishingInterval, group._cfg.KeepAliveTime)
                WriterGroup._validate_qos_override(group._writer)
            else:
                WriterGroup._warn_keepalive(group._cfg.PublishingInterval, group._cfg.KeepAliveTime)
        for reader_group in self._reader_groups:
            for reader in reader_group._reader:
                message_settings = reader._cfg.MessageSettings
                if (isinstance(message_settings, JsonDataSetReaderMessageDataType) and not is_json) or (
                    isinstance(message_settings, UadpDataSetReaderMessageDataType) and is_json
                ):
                    raise UaError("DataSetReader message encoding does not match the connection transport")
        if self._cfg.TransportProfileUri == MQTT_JSON_PROFILE:
            await self._start_mqtt()
            return
        # Pull the UADP keys before opening the transport so secured groups
        # start in the right state (Part 14 §5.4.5.3); failures retry in the
        # background and leave the components PreOperational.
        try:
            await self._start_key_pull_sessions()
            loop = asyncio.get_event_loop()
            sock, _, _ = self._network_settings.create_socket()
            discovery_group = self._shared_discovery_group(sock.getsockname()[1])
            if discovery_group is not None:
                try:
                    self._network_settings.join_multicast_group(sock, discovery_group)
                except UaError:
                    logger.warning("Cannot join the discovery multicast group %s on the data socket", discovery_group)
            transport, protocol = await loop.create_datagram_endpoint(
                lambda: self._network_factory(self._network_settings, self._receiver, self._cfg.PublisherId),
                sock=sock,
            )
            if not isinstance(protocol, OpcUdp):
                raise UaError("UDP factory did not create an OpcUdp protocol")
            self._transport = transport
            self._protocol = protocol
            # UADP message security (Part 14 §7.2.4.4.3): incoming SecurityHeader
            # messages are verified/decrypted by the protocol hook before their
            # payload is processed; secured writer groups seal their messages.
            # Keys are pulled from the Security Key Service by the key pull
            # sessions started above (Part 14 §8.3.2).
            self._reader_security = UadpSecurityContext(
                self._security_key_store, on_force_key_reset=self._on_force_key_reset
            )
            protocol.set_unprotect(self._unprotect_uadp)
            for writer_group in self._writer_groups:
                self._init_writer_group_security(writer_group)
            if self._writer_groups:
                app = self._app
                if app is None:
                    raise UaError("Writer groups require the connection to be added to a PubSub application")
                self._writer_tasks = asyncio.gather(*[writer.run(protocol, app) for writer in self._writer_groups])
            else:
                self._writer_tasks = None
            reader_tasks = asyncio.gather(*[reader.start() for reader in self._reader_groups])
            await reader_tasks
            # ReaderGroup.start() set Operational; reader groups whose initial key
            # pull failed stay PreOperational until a later pull installs keys
            # (Part 14 §5.4.5.3).
            await self._mark_failed_key_pulls_preoperational()
            protocol.set_receiver(self._receiver)
            await self._set_state(PubSubState.Operational)
            await self._start_discovery_listener()
            rate = getattr(self._network_settings, "DiscoveryRate", 0)
            if rate > 0:
                addr = self._network_settings.discovery_address()
                self._send_discovery_announcement(addr)
                self._announcement_task = asyncio.create_task(self._discover_loop(rate))
        except Exception:
            # A failed start must not leave the key pull sessions running: a
            # retry would replace the session entries and orphan the old tasks.
            await self._stop_key_pull_sessions()
            raise

    def _shared_discovery_group(self, data_port: int) -> str | None:
        """The multicast discovery group when it sits on the data socket's port.
        Its group is then joined on the data socket instead of listening on a
        second socket: a socket cannot bind to a multicast group address, and a
        second socket on a shared port would shadow the data socket's unicast
        datagrams."""
        addr = self._network_settings.discovery_address()
        if addr[1] == data_port and is_multicast_address(addr[0]):
            return addr[0]
        return None

    async def _start_discovery_listener(self) -> None:
        """Listens on the connection's discovery address for UADP discovery probes
        (Part 14 §7.3.2.1, §9.3.1.1). The data socket is bound to the connection
        address, so probes sent to the discovery address need a dedicated socket
        that joins the discovery multicast group."""
        addr = self._network_settings.discovery_address()
        if addr == self._network_settings.required_addr():
            return
        sockname = self._transport.get_extra_info("sockname") if self._transport is not None else None
        if sockname is not None and self._shared_discovery_group(int(sockname[1])) is not None:
            return
        interface = self._network_settings.Adapter[0] if self._network_settings.Adapter else None
        settings = UdpSettings(
            Addr=addr,
            Reuse=self._network_settings.Reuse,
            TTL=self._network_settings.TTL,
            Loopback=self._network_settings.Loopback,
            Adapter=(interface, addr[1]),
        )
        try:
            # A multicast discovery address cannot be bound as a local address;
            # bind to the wildcard/interface address and let create_socket join
            # the group.
            sock, _, _ = settings.create_socket(local_host=None if is_multicast_address(addr[0]) else addr[0])
        except UaError:
            logger.warning("Cannot listen for discovery probes on %s:%s", addr[0], addr[1])
            return
        loop = asyncio.get_running_loop()
        try:
            transport, _ = await loop.create_datagram_endpoint(
                lambda: OpcUdp(settings, self, self._cfg.PublisherId),
                sock=sock,
            )
        except OSError:
            logger.warning("Cannot listen for discovery probes on %s:%s", addr[0], addr[1])
            sock.close()
            return
        self._discovery_transport = transport

    def _retained_metadata_topics(self, settings: MqttSettings, publisher_id: str) -> set[str]:
        topics: set[str] = set()
        if settings.announce_application:
            topics.add(build_topic(settings, TYPE_APPLICATION, publisher_id))
        if settings.announce_endpoints:
            topics.add(build_topic(settings, TYPE_ENDPOINTS, publisher_id))
        for group in self._writer_groups:
            if not group._cfg.Enabled or not isinstance(group.get_msg_cfg(), JsonWriterGroupMessageDataType):
                continue
            if group._cfg.Name is None:
                raise UaError("MQTT JSON requires a WriterGroup name")
            for writer in group._writer:
                if not writer._cfg.Enabled:
                    continue
                if writer._cfg.Name is None:
                    raise UaError("MQTT JSON requires a DataSetWriter name")
                topics.add(
                    metadata_topic(
                        settings,
                        publisher_id,
                        str(group._cfg.Name),
                        str(writer._cfg.Name),
                        writer._cfg.TransportSettings,
                    )
                )
        return topics

    async def _report_mqtt_transport_limit(self, actual: int, maximum: int) -> None:
        server = getattr(self, "_server", None)
        if server is None or self._node is None:
            return
        event = PubSubTransportLimitsExceedEvent(sourcenode=self._node.nodeid)
        event.Actual = actual
        event.Maximum = maximum
        event_generator = await server.get_event_generator_from_event(event, emitting_node=self._node.nodeid)
        await event_generator.trigger(message=f"MQTT packet size {actual} exceeds maximum {maximum}")

    async def _start_mqtt(self) -> None:
        mqtt_client = self._mqtt_client
        if mqtt_client is None and self._app is not None:
            mqtt_client = self._app.create_mqtt_client()
        if mqtt_client is None:
            raise UaError("No MqttClient injected or configured through PubSub.mqtt_client_factory")
        settings: MqttSettings = self._network_settings
        publisher_id = self._cfg.PublisherId.Value
        transport = MqttJsonTransport(mqtt_client, settings, publisher_id, self._report_mqtt_transport_limit)
        retained_topics = self._retained_metadata_topics(settings, str(publisher_id))
        self._mqtt_transport = transport
        try:
            application = None
            endpoints = None
            if settings.announce_application or settings.announce_endpoints:
                server = getattr(self, "_server", None)
                if server is None:
                    raise UaError("Application and endpoint announcements require an initialized Server")
                available_endpoints = await server.get_endpoints()
                if settings.announce_application:
                    if not available_endpoints:
                        raise UaError("Cannot announce ApplicationDescription without an EndpointDescription")
                    application = available_endpoints[0].Server
                if settings.announce_endpoints:
                    endpoints = available_endpoints
            await transport.start(
                self._cfg if settings.announce_connection else None,
                retained_topics,
                application,
                endpoints,
            )
            await asyncio.gather(*[reader.start() for reader in self._reader_groups])
            for group in self._reader_groups:
                for reader in group._reader:
                    await self._subscribe_reader(transport, settings, str(publisher_id), reader)
            if self._writer_groups:
                app = self._app
                if app is None:
                    raise UaError("Writer groups require the connection to be added to a PubSub application")
                self._writer_tasks = asyncio.gather(*[writer.run(transport, app) for writer in self._writer_groups])
            else:
                self._writer_tasks = None
            await self._set_state(PubSubState.Operational)
        except BaseException:
            if self._writer_tasks is not None:
                self._writer_tasks.cancel()
                await asyncio.gather(self._writer_tasks, return_exceptions=True)
                self._writer_tasks = None
            await asyncio.gather(*[group.stop() for group in self._reader_groups], return_exceptions=True)
            try:
                await self._stop_mqtt()
            except Exception:
                logger.exception("Cannot clean up MQTT transport after startup failure")
            raise

    async def _subscribe_reader(
        self, transport: MqttJsonTransport, settings: MqttSettings, publisher_id: str, reader: DataSetReader
    ) -> None:
        reader_pubid = reader._cfg.PublisherId
        pubid = str(reader_pubid.Value) if reader_pubid is not None and reader_pubid.Value is not None else "+"
        transport_settings = reader._cfg.TransportSettings
        data_topic_writers: dict[str, set[int]] = {}
        network_mask = reader._json_network_mask
        dataset_mask = reader._json_mask
        data_filter = reader_data_filter(settings, pubid, transport_settings)
        unmapped_topics: set[str] = set()

        def headerless_writer_ids(topic: str) -> set[int]:
            """Writer ids known for a data topic when no DataSetMessageHeader is present.

            Exact topics registered by metadata messages win; otherwise registered
            topic filters (wildcard QueueNames) are matched against the delivered topic.
            """
            known = data_topic_writers.get(topic)
            if known is not None:
                return set(known)
            matched: set[int] = set()
            for topic_filter, writer_ids in data_topic_writers.items():
                if ("+" in topic_filter or "#" in topic_filter) and topic_matches(topic_filter, topic):
                    matched |= writer_ids
            return matched

        async def on_data(message: MqttMessage) -> None:
            decoded = transport.decode(message, network_mask, dataset_mask, reader._cfg.DataSetFieldContentMask)
            if isinstance(decoded, JsonNetworkMsg):
                has_dataset_header = (
                    network_mask is None or JsonNetworkMessageContentMask.DataSetMessageHeader in network_mask
                )
                if not has_dataset_header:
                    wanted_writer = reader._cfg.DataSetWriterId
                    writer_ids = headerless_writer_ids(message.topic)
                    if len(writer_ids) > 1:
                        if wanted_writer != 0:
                            return
                    elif len(writer_ids) == 1 and wanted_writer not in (0, next(iter(writer_ids))):
                        return
                    elif not writer_ids and wanted_writer != 0:
                        if data_filter != message.topic:
                            if message.topic not in unmapped_topics:
                                unmapped_topics.add(message.topic)
                                logger.warning(
                                    "DataSetReader %s: dropping a headerless message on topic %s because no "
                                    "metadata maps the topic to a DataSetWriter; publish metadata from the "
                                    "writer (MetaDataUpdateTime) or pin the topic with the reader QueueName",
                                    reader._cfg.Name,
                                    message.topic,
                                )
                            return
                await reader.handle_json_message(decoded)

        async def on_metadata(message: MqttMessage) -> None:
            decoded = transport.decode(message)
            if isinstance(decoded, JsonMetaDataMsg):
                if not reader._publisher_matches(decoded.PublisherId):
                    return
                queue_name = getattr(transport_settings, "QueueName", None)
                topics = []
                if decoded.WriterGroupName:
                    topics.append(build_topic(settings, TYPE_DATA, decoded.PublisherId, decoded.WriterGroupName))
                    if decoded.DataSetWriterName:
                        topics.append(
                            build_topic(
                                settings,
                                TYPE_DATA,
                                decoded.PublisherId,
                                decoded.WriterGroupName,
                                decoded.DataSetWriterName,
                            )
                        )
                if queue_name:
                    topics.append(str(queue_name))
                for topic in topics:
                    data_topic_writers.setdefault(topic, set()).add(decoded.DataSetWriterId)
                if reader._writer_matches(decoded.DataSetWriterId):
                    await reader.handle_json_metadata(decoded)

        meta_filter = reader_metadata_filter(settings, pubid, transport_settings)
        requested_qos = getattr(transport_settings, "RequestedDeliveryGuarantee", None)
        qos = qos_from_broker(requested_qos, settings.qos)
        for topic_filter, handler in ((meta_filter, on_metadata), (data_filter, on_data)):
            granted_qos = await transport.subscribe(topic_filter, qos, handler)
            if granted_qos < qos:
                await reader._set_state(PubSubState.Error)
                if reader._subscribed is not None:
                    await reader._subscribed.on_state_change(reader._meta, PubSubState.Error)
                raise UaError(f"MQTT broker granted QoS {granted_qos} for DataSetReader {reader._cfg.Name}")
            self._mqtt_filters.append(topic_filter)

    async def _stop_mqtt(self) -> None:
        transport = self._mqtt_transport
        if transport is None:
            return
        for topic_filter in self._mqtt_filters:
            try:
                await transport.unsubscribe(topic_filter)
            except Exception:
                logger.exception("Cannot unsubscribe %s", topic_filter)
        self._mqtt_filters = []
        await transport.stop()
        self._mqtt_transport = None

    async def stop(self) -> None:
        """Stops alle activity of a connection"""
        logging.info("Stopping Connection %s", await self.get_name())
        try:
            if self._announcement_task is not None:
                self._announcement_task.cancel()
                await asyncio.gather(self._announcement_task, return_exceptions=True)
                self._announcement_task = None
            await self._stop_key_pull_sessions()
            reader_results = await asyncio.gather(
                *[reader.stop() for reader in self._reader_groups], return_exceptions=True
            )
            for reader_result in reader_results:
                if isinstance(reader_result, Exception):
                    logger.error(
                        "DataSetReader failed during connection shutdown: %s",
                        reader_result,
                        exc_info=(type(reader_result), reader_result, reader_result.__traceback__),
                    )
            if self._writer_tasks is not None:
                self._writer_tasks.cancel()
                results = await asyncio.gather(self._writer_tasks, return_exceptions=True)
                for result in results:
                    if isinstance(result, Exception):
                        logger.error(
                            "WriterGroup failed before connection shutdown: %s",
                            result,
                            exc_info=(type(result), result, result.__traceback__),
                        )
                self._writer_tasks = None
            await self._stop_mqtt()
        finally:
            if self._discovery_transport is not None:
                self._discovery_transport.close()
                self._discovery_transport = None
            if self._transport is not None:
                self._transport.close()
                self._transport = None
            if self._protocol is not None:
                self._protocol = None
            await self._set_state(PubSubState.Disabled)

    def _send_discovery_announcement(
        self,
        addr: tuple[str, int],
        include_writer_groups: bool = True,
        include_data_set_writers: bool = True,
    ) -> None:
        """Sends a PubSubConnection configuration announcement (Part 14
        §7.2.4.6.8, Table 174) to the given discovery address."""
        if self._protocol is None:
            return
        writer_groups = [writer._cfg for writer in self._writer_groups] if include_writer_groups else []
        if not include_data_set_writers:
            writer_groups = [replace(cfg, DataSetWriters=[]) for cfg in writer_groups]
        announced = PubSubConnectionDataType(
            Name=self._cfg.Name,
            Enabled=self._cfg.Enabled,
            PublisherId=self._cfg.PublisherId,
            TransportProfileUri=self._cfg.TransportProfileUri,
            Address=self._cfg.Address,
            TransportSettings=self._cfg.TransportSettings,
            WriterGroups=writer_groups,
            ReaderGroups=[],
        )
        msg = UadpNetworkMessage(
            Header=UadpHeader(PublisherId=self._protocol.get_publisher_id()),
            Payload=UadpDiscoveryAnnouncement(
                AnnouncementType=Byte(UADP_ANNOUNCEMENT_TYPE_CONNECTION_CONFIG),
                SequenceNumber=UInt16(self._announcement_seq),
                Connections=[announced],
            ),
        )
        self._protocol.send_uadp_to(addr, msg)
        self._announcement_seq = (self._announcement_seq + 1) % 0x10000

    async def _discover_loop(self, rate: int) -> None:
        addr = self._network_settings.discovery_address()
        while True:
            await asyncio.sleep(rate)
            try:
                self._send_discovery_announcement(addr)
            except Exception:
                logger.exception("Cannot send the discovery announcement to %s:%s", addr[0], addr[1])

    async def send_uadp_msg(self, msg: UadpNetworkMessage) -> None:
        """Send a pubsub message in uadp format"""
        if self._network_factory != OpcUdp:
            await self._set_state(PubSubState.Error)
            raise UaError("Sending a Uadp Encoded Message is not supported with this connection")
        if self._protocol is not None:
            self._protocol.send_uadp([msg])
        else:
            logger.error("Cannot send UADP message: protocol is None")
            raise UaError("Cannot send UADP message: protocol is None")

    def set_if(self, ps: IPubSub) -> None:
        """
        Registers an IPubSub for the connection
        """
        self._app = ps

    def set_receiver(self, receiver: PubSubReceiver) -> None:
        """
        Sets a PubSubReceiver which receives pubsub events
        """
        if self._protocol is not None:
            self._protocol.set_receiver(receiver)
        self._receiver = receiver

    async def got_uadp(self, msg: UadpNetworkMessage) -> None:
        """Handles a Uadp Message"""
        if isinstance(msg.Payload, UadpDiscoveryProbe):
            self._handle_discovery_probe(msg.Payload)
            return
        if msg.SecurityHeader is not None and self._reader_security is None:
            # Part 14 §7.2.4.4.3.2: a Subscriber shall verify the signature
            # before processing the payload and shall drop the NetworkMessage
            # if verification fails. With a reader security context the OpcUdp
            # protocol has already verified and decrypted every SecurityHeader
            # message before delivery; without it we drop instead of processing
            # an unverified payload (Part 14 §7.2.4.3).
            logger.warning("Dropping UADP message with SecurityHeader: no UADP message security context installed")
            return
        for r in self._reader_groups:
            try:
                await r.handle_msg(msg)
            except Exception:
                logger.exception("ReaderGroup %s failed to handle a UADP message", r.get_name())

    def _handle_discovery_probe(self, probe: UadpDiscoveryProbe) -> None:
        """Answers discovery probes the connection is able to serve (Part 14
        §7.2.4.6.12.4); other probes are ignored until the matching announcement
        types are implemented."""
        if self._protocol is None:
            return
        if int(probe.ProbeType) != 1 or int(probe.InformationType or 0) != 5:
            logger.debug(
                "Discovery probe type %s information %s is not answered", probe.ProbeType, probe.InformationType
            )
            return
        uris = [str(uri) for uri in probe.TransportProfileUris]
        if uris and str(self._cfg.TransportProfileUri) not in uris:
            return
        now = asyncio.get_running_loop().time()
        if now - self._last_probe_answer < _PROBE_RESPONSE_MIN_INTERVAL:
            return
        self._last_probe_answer = now
        self._send_discovery_announcement(
            self._network_settings.discovery_address(),
            include_writer_groups=probe.IncludeWriterGroups,
            include_data_set_writers=probe.IncludeDataSetWriters,
        )

    @uamethod
    async def _add_reader_group(self, parent: NodeId, rg: ReaderGroupDataType) -> NodeId:
        rgp = ReaderGroup(rg)
        await self.add_reader_group(rgp)
        if rgp._node is not None:
            return rgp._node.nodeid
        raise UaError("ReaderGroup node is not initialized")

    @uamethod
    async def _add_writer_group(self, parent: NodeId, wg: WriterGroupDataType) -> NodeId:
        wgp = WriterGroup(wg)
        await self.add_writer_group(wgp)
        if wgp._node is not None:
            return wgp._node.nodeid
        raise UaError("WriterGroup node is not initialized")

    @uamethod
    async def _remove_group(self, parent: NodeId, nid: NodeId) -> None:
        for r in self._reader_groups:
            if r._node is not None and r._node.nodeid == nid:
                await self.remove_reader_group(r.get_name())
                return
        for w in self._writer_groups:
            if w._node is not None and w._node.nodeid == nid:
                await self.remove_writer_group(w._cfg.Name)
                return
        raise UaStatusCodeError(StatusCodes.BadNodeIdUnknown)

    async def _init_information_model(self, server: Server) -> None:
        """
        Inits the information model
        """
        parent_pubsub = server.get_node(NodeIds.PublishSubscribe)
        con_type = server.get_node(NodeIds.PubSubConnectionType)
        objs = await instantiate(
            parent_pubsub,
            con_type,
            ns=1,
            bname=browse_name(self._cfg.Name),
            instantiate_optional=False,
            dname=LocalizedText(self._cfg.Name, ""),
        )
        con_var = objs[0]
        await parent_pubsub.add_reference(con_var.nodeid, NodeId(Int32(ObjectIds.HasPubSubConnection)))
        await parent_pubsub.delete_reference(con_var.nodeid, NodeIds.HasComponent)
        await self._init_node(con_var, server)
        # @FIXME currently the datatype is wrong in the AddressSpace! Need to change schema generator
        await self.set_node_value("0:PublisherId", Variant.from_python(str(self._cfg.PublisherId)))
        await self.set_node_value("0:TransportProfileUri", self._cfg.TransportProfileUri)
        await self.set_node_value(
            "0:ConnectionProperties",
            Variant(Value=self._cfg.ConnectionProperties, VariantType=VariantType.ExtensionObject),
        )
        if self._node is not None:
            addr = await self._node.get_child_from_string("0:Address")
            await addr.delete()
        object_type_id = NodeId(Int32(ObjectIds.NetworkAddressUrlType))
        await instantiate(
            con_var,
            server.get_node(object_type_id),
            ns=1,
            bname=QualifiedName("Address", 0),
            dname=LocalizedText("Address"),
        )
        con_addr = self._network_settings.get_address()
        await self.set_node_value("0:Address/0:NetworkInterface", con_addr.NetworkInterface)
        await self.set_node_value("0:Address/0:Url", con_addr.Url)
        meth = await instantiate(
            con_var,
            server.get_node(NodeIds.PubSubConnectionType_AddReaderGroup),
            ns=1,
            bname=QualifiedName("AddReaderGroup", 0),
            dname=LocalizedText("AddReaderGroup"),
        )
        server.link_method(meth[0], self._add_reader_group)
        meth = await instantiate(
            con_var,
            server.get_node(NodeIds.PubSubConnectionType_AddWriterGroup),
            ns=1,
            bname=QualifiedName("AddWriterGroup", 0),
            dname=LocalizedText("AddWriterGroup"),
        )
        server.link_method(meth[0], self._add_writer_group)
        meth = await instantiate(
            con_var,
            server.get_node(NodeIds.PubSubConnectionType_RemoveGroup),
            ns=1,
            bname=QualifiedName("RemoveGroup", 0),
            dname=LocalizedText("RemoveGroup"),
        )
        server.link_method(meth[0], self._remove_group)
        for wg in self._writer_groups:
            await wg._init_information_model(con_var, server, self._app)
        for rg in self._reader_groups:
            await rg._init_information_model(con_var, server)
