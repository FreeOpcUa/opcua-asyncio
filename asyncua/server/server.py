"""
High level interface to pure python OPC-UA server
"""

from __future__ import annotations

import asyncio
import logging
import math
import socket
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import ParseResult, urlparse

from asyncua import ua

from ..client import Client
from ..common.callback import CallbackType
from ..common.connection import TransportLimits
from ..common.event_objects import BaseEvent
from ..common.events import get_default_filter_from_event_type, get_filter_from_event_type
from ..common.manage_nodes import delete_nodes
from ..common.node import Node
from ..common.shortcuts import Shortcuts
from ..common.structures import StructGenerator, load_enums, load_type_definitions
from ..common.structures104 import load_data_type_definitions
from ..common.subscription import Subscription, SubscriptionHandler
from ..common.ua_utils import get_nodes_of_namespace, require_type
from ..common.xmlexporter import XmlExporter
from ..common.xmlimporter import XmlImporter
from ..crypto import security_policies, uacrypto, validator
from ..crypto.permission_rules import PermissionRuleset, SimpleRoleRuleset
from ..pubsub.pubsub import PubSub
from .address_space import NodeData
from .binary_server_asyncio import BinaryServer
from .event_generator import EventGenerator
from .internal_server import InternalServer
from .reverse_connect import ReverseConnectConfig, ReverseConnectManager
from .user_managers import UserManager

_logger = logging.getLogger(__name__)


class Server:
    """
    High level Server class

    This class creates an asyncua server with default values

    Create your own namespace and then populate your server address space
    using use the get_root() or get_objects() to get Node objects.
    and get_event_object() to fire events.
    Then start server. See server-example.py
    All methods are threadsafe

    If you need more flexibility you call directly the Ua Service methods
    on the iserver or iserver.isession object members.

    During startup the standard address space will be constructed, which may be
    time-consuming when running a server on a less powerful device (e.g. a
    Raspberry Pi). In order to improve startup performance, an optional path to a
    cache file can be passed to the server constructor.
    If the parameter is defined, the address space will be loaded from the
    cache file or the file will be created if it does not exist yet.
    As a result the first startup will be even slower due to the cache file
    generation but all further start ups will be significantly faster.
    ┌────────┐
    │ Server │ ── BinaryServer ── OPCUAProtocol ── UaProcessor
    │        │ ── InternalServer ── InternalSession
    └────────┘                   ── SubscriptionService

    :ivar product_uri:
    :ivar name:
    :ivar iserver: `InternalServer` instance
    :ivar bserver: binary protocol server `BinaryServer`
    :ivar nodes: shortcuts to common nodes - `Shortcuts` instance
    :ivar socket_address:
        A tuple of IP address and port describing the server socket address. Used when the IP address of the network
        interface is different from the endpoint IP offered to the client during discovery. Helpful when the server
        is running behind NAT or inside a Docker container, where the client connects to an external IP, while the
        server listens on some internal IP.
    """

    def __init__(self, iserver: InternalServer | None = None, user_manager: UserManager | None = None) -> None:
        self.endpoint: ParseResult = urlparse("opc.tcp://0.0.0.0:4840/freeopcua/server/")
        self._application_uri: str = "urn:freeopcua:python:server"
        self.product_uri: str = "urn:freeopcua.github.io:python:server"
        self.name: str = "FreeOpcUa Python Server"
        self.manufacturer_name: str = "FreeOpcUa"
        self.application_type: ua.ApplicationType = ua.ApplicationType.ClientAndServer
        self.iserver: InternalServer = iserver if iserver else InternalServer(user_manager=user_manager)
        self.bserver: BinaryServer | None = None
        self.socket_address: tuple[str, int] | None = None
        self.reverse_connect: ReverseConnectConfig | None = None
        self._reverse_connect_manager: ReverseConnectManager | None = None
        self._discovery_clients: dict[str, Client] = {}
        self._discovery_period: int = 60
        self._discovery_handle: asyncio.Task[None] | None = None
        self._policies: list[security_policies.SecurityPolicyFactory] = []
        self.nodes: Shortcuts = Shortcuts(self.iserver.isession)
        # enable all endpoints by default
        self._security_policy: list[ua.SecurityPolicyType] = [
            ua.SecurityPolicyType.NoSecurity,
            ua.SecurityPolicyType.Basic256Sha256_SignAndEncrypt,
            ua.SecurityPolicyType.Basic256Sha256_Sign,
            ua.SecurityPolicyType.Aes128Sha256RsaOaep_SignAndEncrypt,
            ua.SecurityPolicyType.Aes128Sha256RsaOaep_Sign,
            ua.SecurityPolicyType.Aes256Sha256RsaPss_Sign,
            ua.SecurityPolicyType.Aes256Sha256RsaPss_SignAndEncrypt,
        ]
        # allow all certificates by default
        self._permission_ruleset: PermissionRuleset = SimpleRoleRuleset()
        # Use acceptable limits
        buffer_sz = 65535
        max_msg_sz = 100 * 1024 * 1024  # 100mb
        self.limits: TransportLimits = TransportLimits(
            max_recv_buffer=buffer_sz,
            max_send_buffer=buffer_sz,
            max_chunk_count=math.ceil(max_msg_sz / buffer_sz),  # Round up to allow max msg size
            max_message_size=max_msg_sz,
        )
        self._pubsub: PubSub | None = None
        self._started: bool = False

    async def init(self, shelf_file: Path | None = None) -> None:
        await self.iserver.init(shelf_file)
        await self.set_application_uri(self._application_uri)
        sa_node = self.get_node(ua.NodeIds.Server_ServerArray)
        await sa_node.write_value([self._application_uri])
        # TODO: ServiceLevel is 255 default, should be calculated in later Versions
        sl_node = self.get_node(ua.NodeIds.Server_ServiceLevel)
        await sl_node.write_value(255, ua.VariantType.Byte)

        await self.set_build_info(self.product_uri, self.manufacturer_name, self.name, "1.0pre", "0", datetime.now())

    def set_match_discovery_endpoint_url(self, match_discovery_endpoint_url: bool) -> None:
        """
        Enables or disables the matching of the EndpointUrl request parameter during discovery.

        When True (default), the host/port of endpoints sent during the discovery is modified to the host/port
        which is specified in the EndpointUrl request parameter.
        """
        self.iserver.match_discovery_endpoint_url = match_discovery_endpoint_url

    def set_match_discovery_client_ip(self, match_discovery_client_ip: bool) -> None:
        """
        Enables or disables the matching of an endpoint IP to a client IP during discovery.

        When True (default), the IP address of endpoints sent during the discovery is modified to an IP address
        of the server network interface used to communicate with the client. Disabling comes handy when the real
        client IP is different from the client IP that the server sees (e.g., behind NAT or inside Docker container).
        Do not call unless you know what you are doing.
        """
        self.iserver.match_discovery_source_ip = match_discovery_client_ip

    def set_force_server_timestamp(self, force_server_timestamp: bool) -> None:
        """
        Enables or disables automatically setting ServerTimestamp on Value attributes
        """
        self.iserver.aspace.force_server_timestamp = force_server_timestamp

    def set_enforce_value_rank(self, enforce_value_rank: bool) -> None:
        """
        Enables or disables rejecting writes whose value does not match the ValueRank of the variable

        When True (default), client writes and server-side Node writes of such a value fail with BadTypeMismatch.
        Server.write_attribute_value skips this check.
        """
        self.iserver.aspace.enforce_value_rank = enforce_value_rank

    async def set_build_info(
        self,
        product_uri: str,
        manufacturer_name: str,
        product_name: str,
        software_version: str,
        build_number: str,
        build_date: datetime,
    ) -> None:
        if not all(
            isinstance(arg, str)
            for arg in [product_uri, manufacturer_name, product_name, software_version, build_number]
        ):
            raise TypeError(f"""Expected all str got
                product_uri: {type(product_uri)},
                manufacturer_name: {type(manufacturer_name)},
                product_name: {type(product_name)},
                software_version: {type(software_version)},
                build_number: {type(build_number)}
                instead!""")

        if not isinstance(build_date, datetime):
            raise TypeError(f"Expected datetime got {type(build_date)} instead!")

        status_node = self.get_node(ua.NodeIds.Server_ServerStatus)
        build_node = self.get_node(ua.NodeIds.Server_ServerStatus_BuildInfo)

        status = await status_node.read_value()
        if status is None:
            # first time
            status = ua.ServerStatusDataType()
            status.SecondsTillShutdown = 0

        status.BuildInfo.ProductUri = product_uri
        status.BuildInfo.ManufacturerName = manufacturer_name
        status.BuildInfo.ProductName = product_name
        status.BuildInfo.SoftwareVersion = software_version
        status.BuildInfo.BuildNumber = build_number
        status.BuildInfo.BuildDate = build_date

        await status_node.write_value(status)
        await build_node.write_value(status.BuildInfo)

        # we also need to update all individual nodes :/
        product_uri_node = self.get_node(ua.NodeIds.Server_ServerStatus_BuildInfo_ProductUri)
        product_name_node = self.get_node(ua.NodeIds.Server_ServerStatus_BuildInfo_ProductName)
        product_manufacturer_name_node = self.get_node(ua.NodeIds.Server_ServerStatus_BuildInfo_ManufacturerName)
        product_software_version_node = self.get_node(ua.NodeIds.Server_ServerStatus_BuildInfo_SoftwareVersion)
        product_build_number_node = self.get_node(ua.NodeIds.Server_ServerStatus_BuildInfo_BuildNumber)
        product_build_date_node = self.get_node(ua.NodeIds.Server_ServerStatus_BuildInfo_BuildDate)

        await product_uri_node.write_value(status.BuildInfo.ProductUri)
        await product_name_node.write_value(status.BuildInfo.ProductName)
        await product_manufacturer_name_node.write_value(status.BuildInfo.ManufacturerName)
        await product_software_version_node.write_value(status.BuildInfo.SoftwareVersion)
        await product_build_number_node.write_value(status.BuildInfo.BuildNumber)
        await product_build_date_node.write_value(status.BuildInfo.BuildDate)

    async def __aenter__(self) -> Server:
        await self.start()
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc_value: BaseException | None, traceback: Any
    ) -> None:
        await self.stop()

    def __str__(self) -> str:
        return f"OPC UA Server({self.endpoint.geturl()})"

    __repr__ = __str__

    async def load_certificate(self, path_or_content: str | bytes | Path, format: str | None = None) -> None:
        """
        load server certificate from file, either pem or der
        """
        self.iserver.certificate = await uacrypto.load_certificate(path_or_content, format)

    async def load_private_key(
        self, path_or_content: str | Path | bytes, password: str | bytes | None = None, format: str | None = None
    ) -> None:
        self.iserver.private_key = await uacrypto.load_private_key(path_or_content, password, format)

    def disable_clock(self, val: bool = True) -> None:
        """
        for debugging you may want to disable clock that write every second
        to address space
        """
        self._check_not_started("disable_clock")
        self.iserver.disabled_clock = val

    async def enable_diagnostics(self) -> None:
        """
        Start collecting ServerDiagnostics data (Part 5 §6.3.3). Equivalent to
        writing TRUE to the EnabledFlag node: all counters are reset and the
        diagnostics nodes start updating. Diagnostics are disabled by default.
        May be called before or after start(); before start() the request is
        applied while the diagnostics nodes are initialized.
        """
        await self.iserver.enable_diagnostics()

    async def disable_diagnostics(self) -> None:
        """
        Stop collecting ServerDiagnostics data (Part 5 §6.3.3). Equivalent to
        writing FALSE to the EnabledFlag node: the diagnostics nodes freeze at
        their current values and counters stop advancing. May be called before
        or after start().
        """
        await self.iserver.disable_diagnostics()

    def get_application_uri(self) -> str:
        return self._application_uri

    async def set_application_uri(self, uri: str) -> None:
        """
        Set application/server URI.
        This uri is supposed to be unique. If you intend to register
        your server to a discovery server, it really should be unique in
        your system!
        default is : "urn:freeopcua:python:server"

        Per OPC UA Part 5 §6.3.1, both NamespaceArray[1] and ServerArray[0]
        shall equal the ApplicationUri.
        """
        self._application_uri = uri
        ns_node = self.get_node(ua.NodeIds.Server_NamespaceArray)
        uries = await ns_node.read_value()
        if len(uries) > 1:
            uries[1] = uri  # application uri is always namespace 1
        else:
            uries.append(uri)
        await ns_node.write_value(uries)

        # Keep ServerArray in sync (Part 5 §6.3.1)
        sa_node = self.get_node(ua.NodeIds.Server_ServerArray)
        server_array = await sa_node.read_value()
        if server_array:
            server_array[0] = uri
        else:
            server_array = [uri]
        await sa_node.write_value(server_array)

    async def find_servers(self, uris: list[str] | None = None) -> list[ua.ApplicationDescription]:
        """
        find_servers. mainly implemented for symmetry with client
        """
        if uris is None:
            uris = []
        params = ua.FindServersParameters()
        params.EndpointUrl = self.endpoint.geturl()
        params.ServerUris = uris
        return self.iserver.find_servers(params)

    async def register_to_discovery(
        self,
        url: str = "opc.tcp://localhost:4840",
        period: int = 60,
        discovery_configuration: ua.DiscoveryConfiguration | None = None,
    ) -> None:
        """
        Register to an OPC-UA Discovery server. Registering must be renewed at
        least every 10 minutes, so this method will use our asyncio thread to
        re-register every period seconds
        if period is 0 registration is not automatically renewed
        """
        # FIXME: have a period per discovery
        if period and self._discovery_handle:
            self._discovery_handle.cancel()
        if url in self._discovery_clients:
            await self._discovery_clients[url].disconnect_sessionless()
        self._discovery_clients[url] = Client(url)
        await self._discovery_clients[url].connect_sessionless()
        await self._discovery_clients[url].register_server(self, discovery_configuration)
        await self._discovery_clients[url].disconnect_sessionless()
        self._discovery_period = period
        if period:
            self._discovery_handle = asyncio.create_task(self._run_renewal_loop())

    async def _run_renewal_loop(self) -> None:
        while True:
            try:
                await self._renew_registration()
            except Exception as e:
                _logger.warning("Error during registration renewal: %s", e)
            await asyncio.sleep(self._discovery_period)

    async def unregister_from_discovery(
        self, url: str = "opc.tcp://localhost:4840", discovery_configuration: ua.DiscoveryConfiguration | None = None
    ) -> None:
        """
        stop registration thread
        """
        await self._discovery_clients[url].connect_sessionless()
        await self._discovery_clients[url].unregister_server(self, discovery_configuration)
        await self._discovery_clients[url].disconnect_sessionless()
        del self._discovery_clients[url]
        if not self._discovery_clients and self._discovery_handle:
            self._discovery_handle.cancel()

    async def _renew_registration(self) -> None:
        for client in self._discovery_clients.values():
            await client.connect_sessionless()
            await client.register_server(self)  # FIXME discovery_configuration?
            await client.disconnect_sessionless()

    def allow_remote_admin(self, allow: bool) -> None:
        """
        Enable or disable the builtin Admin user from network clients
        """
        self.iserver.allow_remote_admin = allow

    def set_endpoint(self, url: str) -> None:
        self._check_not_started("set_endpoint")
        self.endpoint = urlparse(url)

    async def get_endpoints(self) -> list[ua.EndpointDescription]:
        return await self.iserver.get_endpoints()

    def set_security_policy(
        self,
        security_policy: list[ua.SecurityPolicyType],
        permission_ruleset: PermissionRuleset | None = None,
    ) -> None:
        """
        Method setting up the security policies for connections
        to the server, where security_policy is a list of integers.
        During server initialization, all endpoints are enabled:

                security_policy = [
                            ua.SecurityPolicyType.NoSecurity,
                            ua.SecurityPolicyType.Basic256Sha256_SignAndEncrypt,
                            ua.SecurityPolicyType.Basic256Sha256_Sign
                                ]

        E.g. to limit the number of endpoints and disable no encryption:

                set_security_policy([
                            ua.SecurityPolicyType.Basic256Sha256_SignAndEncrypt])

        A client can still open a channel with SecurityPolicy None when NoSecurity is not in the list,
        but only GetEndpoints and FindServers are answered on it.

        """
        self._check_not_started("set_security_policy")
        if permission_ruleset is not None and not isinstance(permission_ruleset, PermissionRuleset):
            raise TypeError(f"{permission_ruleset!r} is not a PermissionRuleset: it has no check_validity method")
        self._security_policy = security_policy
        if permission_ruleset is not None:
            self._permission_ruleset = permission_ruleset

    def set_security_IDs(self, policy_ids: list[str]) -> None:
        """
        DEPRECATED!
        Only available for backwards compatibility.
        Use set_identity_tokens instead.
        """
        _logger.warning("set_security_IDs is deprecated, use set_identity_tokens instead!")
        tokens: list[type] = []
        if "Anonymous" in policy_ids:
            tokens.append(ua.AnonymousIdentityToken)
        if "Basic256Sha256" in policy_ids:
            tokens.append(ua.X509IdentityToken)
        if "Username" in policy_ids:
            tokens.append(ua.UserNameIdentityToken)
        self.set_identity_tokens(tokens)

    def set_identity_tokens(self, tokens: list[type]) -> None:
        """
        Method setting up allowed identity token types for authentication.

        E.g. to disable anonymous clients:

            set_identity_tokens([ua.X509IdentityToken, ua.UserNameIdentityToken])
        """
        self.iserver.supported_tokens = tuple(tokens)

    async def _setup_server_nodes(self) -> None:
        # to be called just before starting server since it needs all parameters to be setup
        no_cert = False
        for policy_type in self._security_policy:
            policy, mode, level = security_policies.SECURITY_POLICY_TYPE_MAP[policy_type]
            if policy is not security_policies.SecurityPolicyNone and not (
                self.iserver.certificate and self.iserver.private_key
            ):
                no_cert = True
                continue
            self._set_endpoints(policy, mode, level)
            self._policies.append(
                security_policies.SecurityPolicyFactory(
                    policy,
                    mode,
                    self.iserver.certificate,
                    self.iserver.private_key,
                    permission_ruleset=self._permission_ruleset,
                )
            )

        if no_cert:
            _logger.warning("Endpoints other than open requested but private key and certificate are not set.")

    def _set_endpoints(
        self, policy: type[security_policies.SecurityPolicy], mode: ua.MessageSecurityMode, level: int
    ) -> None:
        idtokens = []
        tokens = self.iserver.supported_tokens
        if ua.AnonymousIdentityToken in tokens:
            idtoken = ua.UserTokenPolicy()
            idtoken.PolicyId = "anonymous"
            idtoken.TokenType = ua.UserTokenType.Anonymous
            idtoken.SecurityPolicyUri = security_policies.SecurityPolicyNone.URI
            idtokens.append(idtoken)

        if ua.X509IdentityToken in tokens:
            idtoken = ua.UserTokenPolicy()
            idtoken.PolicyId = "certificate"
            idtoken.TokenType = ua.UserTokenType.Certificate
            # always request signing
            if mode == ua.MessageSecurityMode.None_:
                # find first policy with signing
                for token_policy_type in self._security_policy:
                    token_policy, token_mode, _ = security_policies.SECURITY_POLICY_TYPE_MAP[token_policy_type]
                    if token_mode == ua.MessageSecurityMode.None_:
                        continue
                    idtoken.SecurityPolicyUri = token_policy.URI
                    idtokens.append(idtoken)
                    break
                else:
                    _logger.warning("No signing policy available, user certificate cannot get verified")
            else:
                idtoken.SecurityPolicyUri = policy.URI
                idtokens.append(idtoken)

        if ua.UserNameIdentityToken in tokens:
            idtoken = ua.UserTokenPolicy()
            idtoken.PolicyId = "username"
            idtoken.TokenType = ua.UserTokenType.UserName
            if mode != ua.MessageSecurityMode.None_:
                # use same policy for encryption
                idtoken.SecurityPolicyUri = policy.URI
            # try to avoid plaintext password, find first policy with encryption
            elif self.iserver.certificate and self.iserver.private_key:
                for token_policy_type in self._security_policy:
                    token_policy, token_mode, _ = security_policies.SECURITY_POLICY_TYPE_MAP[token_policy_type]
                    if token_mode != ua.MessageSecurityMode.SignAndEncrypt:
                        continue
                    idtoken.SecurityPolicyUri = token_policy.URI
                    break
                else:
                    _logger.warning("No encrypting policy available, password may get transferred in plaintext")
                    idtoken.SecurityPolicyUri = security_policies.SecurityPolicyNone.URI
            else:
                _logger.warning("No encrypting policy available, password may get transferred in plaintext")
                idtoken.SecurityPolicyUri = security_policies.SecurityPolicyNone.URI
            idtokens.append(idtoken)

        appdesc = ua.ApplicationDescription()
        appdesc.ApplicationName = ua.LocalizedText(self.name)
        appdesc.ApplicationUri = self._application_uri
        appdesc.ApplicationType = self.application_type
        appdesc.ProductUri = self.product_uri
        appdesc.DiscoveryUrls.append(self.endpoint.geturl())

        edp = ua.EndpointDescription()
        edp.EndpointUrl = self.endpoint.geturl()
        edp.Server = appdesc
        if self.iserver.certificate:
            edp.ServerCertificate = uacrypto.der_from_x509(self.iserver.certificate)
        edp.SecurityMode = mode
        edp.SecurityPolicyUri = policy.URI
        edp.UserIdentityTokens = idtokens
        edp.TransportProfileUri = "http://opcfoundation.org/UA-Profile/Transport/uatcp-uasc-uabinary"
        edp.SecurityLevel = level
        self.iserver.add_endpoint(edp)

    def set_server_name(self, name: str) -> None:
        self._check_not_started("set_server_name")
        self.name = name

    def _check_not_started(self, setter: str) -> None:
        if self._started:
            raise ua.UaError(f"{setter} has no effect on a started server; call it before start()")

    async def start(self) -> None:
        """
        Start to listen on network
        """
        if self.iserver.certificate is not None:
            # Log warnings about the certificate
            uacrypto.check_certificate(self.iserver.certificate, self._application_uri, socket.gethostname())
        await self._setup_server_nodes()
        await self.iserver.start()
        try:
            ipaddress, port = self._get_bind_socket_info()
            self.bserver = BinaryServer(self.iserver, ipaddress, port, self.limits)
            self.bserver.set_policies(self._policies)
            await self.bserver.start()
        except Exception as exp:
            _logger.exception("%s error starting server", self)
            await self.iserver.stop()
            raise exp
        else:
            self._started = True
            _logger.debug("%s server started", self)

        if self.reverse_connect is not None:
            self._reverse_connect_manager = ReverseConnectManager(
                iserver=self.iserver,
                policies=self._policies,
                closing_tasks=self.bserver.closing_tasks,
                limits=self.limits,
                server_uri=self._application_uri,
                server_endpoint_url=self.endpoint.geturl(),
                config=self.reverse_connect,
            )
            await self._reverse_connect_manager.start()

    def _get_bind_socket_info(self) -> tuple[str | None, int | None]:
        if self.socket_address is not None:
            return self.socket_address
        return self.endpoint.hostname, self.endpoint.port

    async def stop(self) -> None:
        """
        Stop server
        """
        self._started = False
        if self._discovery_handle:
            self._discovery_handle.cancel()
            self._discovery_handle = None

        if self._discovery_clients:
            await asyncio.gather(*[client.disconnect() for client in self._discovery_clients.values()])
        if self._reverse_connect_manager is not None:
            await self._reverse_connect_manager.stop()
        if self.bserver is not None:
            await self.bserver.stop()
        await self.iserver.stop()
        if self._pubsub is not None:
            await self._pubsub.stop()
        _logger.debug("%s Internal server stopped, everything closed", self)

    def get_root_node(self) -> Node:
        """
        Get Root node of server. Returns a Node object.
        """
        return self.get_node(ua.NodeIds.RootFolder)

    def get_objects_node(self) -> Node:
        """
        Get Objects node of server. Returns a Node object.
        """
        return self.get_node(ua.NodeIds.ObjectsFolder)

    def get_node(self, nodeid: ua.NodeId) -> Node:
        return Node(self.iserver.isession, nodeid)

    def get_node_from_string(self, nodeid: str) -> Node:
        """
        Get the node of a NodeId string such as "ns=2;i=3".
        """
        return self.get_node(ua.NodeId.from_string(nodeid))

    async def create_subscription(
        self,
        period: float,
        handler: SubscriptionHandler | None = None,
        *,
        queue_maxsize: int = 1000,
    ) -> Subscription:
        """
        Create a subscription; without a handler, iterate the subscription to receive its notifications.
        """
        if not isinstance(period, int | float):
            raise TypeError(
                f"period must be a number of milliseconds, got {type(period).__name__}: "
                "use create_subscription_with_params for ua.CreateSubscriptionParameters"
            )
        params = ua.CreateSubscriptionParameters()
        params.RequestedPublishingInterval = period
        params.RequestedLifetimeCount = 3000
        params.RequestedMaxKeepAliveCount = 10000
        params.MaxNotificationsPerPublish = 0
        params.PublishingEnabled = True
        params.Priority = 0
        return await self.create_subscription_with_params(params, handler, queue_maxsize=queue_maxsize)

    async def create_subscription_with_params(
        self,
        params: ua.CreateSubscriptionParameters,
        handler: SubscriptionHandler | None = None,
        *,
        queue_maxsize: int = 1000,
    ) -> Subscription:
        subscription = Subscription(
            self.iserver.isession,
            params,
            handler,
            queue_maxsize=queue_maxsize,
        )
        await subscription.init()
        return subscription

    async def get_event_filter(
        self, evtypes: Sequence[ua.NodeId], where_clause_generation: bool = True
    ) -> ua.EventFilter:
        """
        Build an event filter selecting every field of the event types, as `events.get_filter_from_event_type`.
        """
        nodes = [self.get_node(evtype) for evtype in evtypes]
        return await get_filter_from_event_type(nodes, where_clause_generation)

    async def get_default_event_filter(
        self, evtypes: Sequence[ua.NodeId], where_clause_generation: bool = True
    ) -> ua.EventFilter:
        """
        Build an event filter selecting the default fields of the event types,
        as `events.get_default_filter_from_event_type`.
        """
        nodes = [self.get_node(evtype) for evtype in evtypes]
        return await get_default_filter_from_event_type(nodes, where_clause_generation)

    async def get_namespace_array(self) -> list[str]:
        """
        get all namespace defined in server
        """
        return await self.nodes.namespace_array.read_value()

    async def register_namespace(self, uri: str) -> int:
        """
        Register a new namespace. Nodes should in custom namespace, not 0.
        """
        uries = await self.nodes.namespace_array.read_value()
        if uri in uries:
            return uries.index(uri)
        uries.append(uri)
        await self.nodes.namespace_array.write_value(uries)
        return len(uries) - 1

    async def get_namespace_index(self, uri: str) -> int:
        """
        get index of a namespace using its uri
        """
        uries = await self.get_namespace_array()
        return uries.index(uri)

    async def get_event_generator(
        self, etype: ua.NodeId = ua.NodeIds.BaseEventType, emitting_node: ua.NodeId = ua.NodeIds.Server
    ) -> EventGenerator:
        """
        Return a generator firing events of an event type from the address space.
        """
        ev_gen = EventGenerator(self.iserver.isession)
        await ev_gen.init(etype, emitting_node)
        return ev_gen

    async def get_event_generator_from_event(
        self, event: BaseEvent, emitting_node: ua.NodeId = ua.NodeIds.Server
    ) -> EventGenerator:
        """
        Return a generator firing the given event object.
        """
        ev_gen = EventGenerator(self.iserver.isession)
        await ev_gen.init_from_event(event, emitting_node)
        return ev_gen

    async def create_custom_data_type(
        self,
        ns: int,
        name: str,
        basetype: ua.NodeId = ua.NodeIds.BaseDataType,
        properties: list[tuple[Any, ...]] | None = None,
        description: str | None = None,
    ) -> Node:
        if properties is None:
            properties = []
        base_t = self.get_node(basetype)

        custom_t = await base_t.add_data_type(ns, name, description)
        for prop in properties:
            datatype = None
            if len(prop) > 2:
                datatype = prop[2]
            await custom_t.add_property(
                ns, prop[0], ua.get_default_value(prop[1]), varianttype=prop[1], datatype=datatype
            )
        return custom_t

    async def create_custom_event_type(
        self,
        ns: int,
        name: str,
        basetype: ua.NodeId = ua.NodeIds.BaseEventType,
        properties: list[tuple[Any, ...]] | None = None,
    ) -> Node:
        if properties is None:
            properties = []
        return await self._create_custom_type(ns, name, basetype, properties, [], [])

    async def create_custom_object_type(
        self,
        ns: int,
        name: str,
        basetype: ua.NodeId = ua.NodeIds.BaseObjectType,
        properties: list[tuple[Any, ...]] | None = None,
        variables: list[tuple[Any, ...]] | None = None,
        methods: list[tuple[Any, ...]] | None = None,
    ) -> Node:
        if properties is None:
            properties = []
        if variables is None:
            variables = []
        if methods is None:
            methods = []
        return await self._create_custom_type(ns, name, basetype, properties, variables, methods)

    # def create_custom_reference_type(self, ns, name, basetype=ua.ObjectIds.BaseReferenceType, properties=[]):
    # return self._create_custom_type(ns, name, basetype, properties)

    async def create_custom_variable_type(
        self,
        ns: int,
        name: str,
        basetype: ua.NodeId = ua.NodeIds.BaseVariableType,
        properties: list[tuple[Any, ...]] | None = None,
        variables: list[tuple[Any, ...]] | None = None,
        methods: list[tuple[Any, ...]] | None = None,
    ) -> Node:
        if properties is None:
            properties = []
        if variables is None:
            variables = []
        if methods is None:
            methods = []
        base_t = self.get_node(basetype)
        custom_t = await base_t.add_variable_type(ns, name, await base_t.read_data_type())
        return await self._add_custom_type_children(custom_t, ns, properties, variables, methods)

    async def _create_custom_type(
        self,
        ns: int,
        name: str,
        basetype: ua.NodeId,
        properties: list[tuple[Any, ...]],
        variables: list[tuple[Any, ...]],
        methods: list[tuple[Any, ...]],
    ) -> Node:
        base_t = self.get_node(basetype)
        custom_t = await base_t.add_object_type(ns, name)
        return await self._add_custom_type_children(custom_t, ns, properties, variables, methods)

    async def _add_custom_type_children(
        self,
        custom_t: Node,
        ns: int,
        properties: list[tuple[Any, ...]],
        variables: list[tuple[Any, ...]],
        methods: list[tuple[Any, ...]],
    ) -> Node:
        for prop in properties:
            datatype = None
            if len(prop) > 2:
                datatype = prop[2]
            await custom_t.add_property(
                ns, prop[0], ua.get_default_value(prop[1]), varianttype=prop[1], datatype=datatype
            )
        for variable in variables:
            datatype = None
            if len(variable) > 2:
                datatype = variable[2]
            await custom_t.add_variable(
                ns, variable[0], ua.get_default_value(variable[1]), varianttype=variable[1], datatype=datatype
            )
        for method in methods:
            await custom_t.add_method(ns, method[0], method[1], method[2], method[3])
        return custom_t

    async def import_xml(
        self, path: str | Path, strict_mode: bool = True, auto_load_definitions: bool = True
    ) -> list[ua.NodeId]:
        """
        Import the nodes of an XML nodeset file and return their NodeIds.
        """
        importer = XmlImporter(self, strict_mode, auto_load_definitions)
        return await importer.import_xml(path)

    async def import_xml_string(
        self, xml: str, strict_mode: bool = True, auto_load_definitions: bool = True
    ) -> list[ua.NodeId]:
        """
        Import the nodes of an XML nodeset text and return their NodeIds.
        """
        importer = XmlImporter(self, strict_mode, auto_load_definitions)
        return await importer.import_xml_string(xml)

    async def export_xml(self, nodes: Iterable[Node], path: str, export_values: bool = False) -> None:
        """
        Export defined nodes to xml
        :param export_value: export values from variants
        """
        exp = XmlExporter(self, export_values=export_values)
        await exp.build_etree(nodes)
        await exp.write_xml(path)

    async def export_xml_by_ns(
        self, path: str, namespaces: list[str | int] | None = None, export_values: bool = False
    ) -> None:
        """
        Export nodes of one or more namespaces to an XML file.
        Namespaces used by nodes are always exported for consistency.
        :param path: name of the xml file to write
        :param namespaces: list of string uris or int indexes of the namespace to export,
        :param export_values: export values from variants
         if not provide all ns are used except 0
        """
        if namespaces is None:
            namespaces = []
        nodes = await get_nodes_of_namespace(self, namespaces)
        await self.export_xml(nodes, path, export_values=export_values)

    async def delete_nodes(
        self, nodes: Sequence[Node], recursive: bool = False
    ) -> tuple[list[Node], list[ua.StatusCode]]:
        return await delete_nodes(self.iserver.isession, nodes, recursive)

    async def historize_node_data_change(
        self, node: Node, period: timedelta | None = timedelta(days=7), count: int = 0
    ) -> None:
        """
        Start historizing the value of a variable or property; see history module
        :param period: time delta to store the history; older data will be deleted from the storage
        :param count: number of changes to store in the history
        """
        require_type(node, Node, "node", "pass one Node and loop over several nodes")
        await self.iserver.enable_history_data_change(node, period, count)

    async def dehistorize_node_data_change(self, node: Node) -> None:
        """
        Stop historizing the value of a variable or property; see history module
        """
        require_type(node, Node, "node", "pass one Node and loop over several nodes")
        await self.iserver.disable_history_data_change(node)

    async def historize_node_event(
        self, node: Node, period: timedelta | None = timedelta(days=7), count: int = 0
    ) -> None:
        """
        Start historizing the events a node (typically a UA object) emits; see history module
        :param period: time delta to store the history; older data will be deleted from the storage
        :param count: number of events to store in the history
        """
        require_type(node, Node, "node", "pass one Node and loop over several nodes")
        await self.iserver.enable_history_event(node, period, count)

    async def dehistorize_node_event(self, node: Node) -> None:
        """
        Stop historizing the events a node (typically a UA object) emits; see history module
        """
        require_type(node, Node, "node", "pass one Node and loop over several nodes")
        await self.iserver.disable_history_event(node)

    def subscribe_server_callback(self, event: CallbackType, handle: Callable[..., Any]) -> None:
        self.iserver.subscribe_server_callback(event, handle)

    def unsubscribe_server_callback(self, event: CallbackType, handle: Callable[..., Any]) -> None:
        self.iserver.unsubscribe_server_callback(event, handle)

    def link_method(self, node: Node, callback: Callable[..., Any]) -> None:
        """
        Link a python function to a UA method in the address space; required when a UA method has been imported
        to the address space via XML; the python executable must be linked manually
        :param node: UA method node
        :param callback: python function that the UA method will call
        """
        self.iserver.isession.add_method_callback(node.nodeid, callback)

    async def load_type_definitions(
        self, nodes: list[Node] | None = None
    ) -> tuple[list[StructGenerator], dict[str, Any]]:
        """
        load custom structures from our server.
        Server side this can be used to create python objects from custom structures
        imported through xml into server
        """
        _logger.warning("Deprecated since spec 1.04, call load_data_type_definitions")
        return await load_type_definitions(self, nodes)

    async def load_data_type_definitions(self, node: Node | None = None) -> dict[str, type[Any]]:
        """
        Load custom types (custom structures/extension objects) definition from server
        Generate Python classes for custom structures/extension objects defined in server
        These classes will be available in ua module
        """
        return await load_data_type_definitions(self, node)

    async def load_enums(self) -> dict[str, type[Any]]:
        """
        load UA structures and generate python Enums in ua module for custom enums in server
        """
        _logger.warning("Deprecated since spec 1.04, call load_data_type_definitions")
        return await load_enums(self)

    async def write_attribute_value(
        self, nodeid: ua.NodeId, datavalue: ua.DataValue, attr: ua.AttributeIds = ua.AttributeIds.Value
    ) -> None:
        """
        directly write datavalue to the Attribute, bypassing some checks and structure creation,
        so it is a little faster; raise `UaStatusCodeError` if the write fails
        """
        (await self.iserver.write_attribute_value(nodeid, datavalue, attr)).check()

    def set_attribute_value_callback(
        self,
        nodeid: ua.NodeId,
        callback: Callable[[ua.NodeId, ua.AttributeIds], ua.DataValue],
        attr: ua.AttributeIds = ua.AttributeIds.Value,
    ) -> None:
        """
        Set a callback function to the Attribute that returns a value for read_attribute_value() instead of the
        written value. Note that it does not trigger the datachange_callbacks unlike write_attribute_value().
        """
        self.iserver.set_attribute_value_callback(nodeid, callback, attr)

    def set_attribute_value_setter(
        self,
        nodeid: ua.NodeId,
        setter: Callable[[NodeData, ua.AttributeIds, ua.DataValue], None],
        attr: ua.AttributeIds = ua.AttributeIds.Value,
    ) -> None:
        """
        Set a setter function for the Attribute. This setter will be called when a new value is set using
        write_attribute_value() instead of directly writing the value. This is useful, for example, if you want to
        intercept writes to certain attributes to perform some kind of validation of the value to be written and return
        appropriate status codes to the client.
        """
        self.iserver.set_attribute_value_setter(nodeid, setter, attr)

    def read_attribute_value(self, nodeid: ua.NodeId, attr: int = ua.AttributeIds.Value) -> ua.DataValue:
        """
        directly read datavalue of the Attribute
        """
        return self.iserver.read_attribute_value(nodeid, attr)

    async def read_attributes(
        self, nodes: Sequence[Node], attr: ua.AttributeIds = ua.AttributeIds.Value
    ) -> list[ua.DataValue]:
        """
        directly read the attributes of multiple nodes.
        async for compatibility with client API
        """
        nodeids = [node.nodeid for node in nodes]
        return [self.iserver.read_attribute_value(nodeid, attr) for nodeid in nodeids]

    def set_certificate_validator(self, validator: validator.CertificateValidatorMethod) -> None:
        """
        Assign a method to be called when certificate needs to be validated.

        Function is called with certificate and application description and should raise the correct status code
        when invalid.

            async def example_validation_method(certificate: x509.Certificate, app_description: ua.ApplicationDescription):
                ...
                if not_valid_condition:
                    raise ServiceError(ua.StatusCodes.BadCertificateInvalid)
        """
        self.iserver.certificate_validator = validator

    async def get_pubsub(self) -> PubSub:
        """
        gets the pubsub model
        """
        if self._pubsub is None:
            self._pubsub = PubSub(server=self)
            await self._pubsub.init_information_model()
        return self._pubsub
