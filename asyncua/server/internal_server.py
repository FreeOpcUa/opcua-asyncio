"""
Internal server implementing opcu-ua interface.
Can be used on server side or to implement binary/https opc-ua servers
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from copy import copy
from datetime import UTC, datetime, timedelta
from hmac import compare_digest
from pathlib import Path
from struct import unpack_from
from typing import Any, TypeAlias
from urllib.parse import urlparse

from asyncua import ua
from asyncua.crypto.permission_rules import User, UserRole

from ..common.callback import CallbackService, EventName
from ..common.node import Node
from ..common.utils import ServiceError
from ..crypto import uacrypto
from ..crypto.security_policies import SecurityPolicy, security_policy_from_uri
from ..crypto.validator import CertificateValidatorMethod
from .address_space import AddressSpace, AttributeService, MethodService, NodeData, NodeManagementService, ViewService
from .event_generator import EventGenerator
from .history import HistoryManager
from .internal_session import InternalSession
from .server_diagnostics import ServerDiagnostics
from .subscription_service import SubscriptionService
from .user_managers import PermissiveUserManager, UserManager

_logger = logging.getLogger(__name__)

SockName: TypeAlias = tuple[str, int] | tuple[str, int, int, int]


class ServerDesc:
    def __init__(
        self,
        serv: ua.ApplicationDescription,
        cap: list[ua.ExtensionObjectField[ua.DiscoveryConfiguration]] | None = None,
    ) -> None:
        self.Server = serv
        self.Capabilities = cap


def _checked_user_manager(user_manager: UserManager) -> UserManager:
    if not isinstance(user_manager, UserManager):
        raise TypeError(f"{user_manager!r} is not a UserManager: it has no get_user method")
    return user_manager


class InternalServer:
    """
    There is one `InternalServer` for every `Server`.
    """

    def __init__(self, user_manager: UserManager | None = None) -> None:
        self.logger = logging.getLogger(__name__)
        self.callback_service = CallbackService()
        self.endpoints: list[ua.EndpointDescription] = []
        self._channel_id_counter = 5
        self.allow_remote_admin = True
        self.bind_condition_methods: bool | int = False
        self.disabled_clock = False  # for debugging, we may want to disable clock that writes too much in log
        self._known_servers: dict[str | None, ServerDesc] = {}  # used if we are a discovery server
        # auth_token -> InternalSession: lets a fresh UaProcessor reattach to an existing
        # session on ActivateSession (spec Part 4 §6.7 reconnect path).
        self._external_sessions: dict[ua.NodeId, "InternalSession"] = {}
        # Server-side limits — clamp client-requested values to avoid resource exhaustion
        # when clients abandon long-lived sessions. Tighten on a per-deployment basis.
        self.max_session_timeout_ms: float = 600_000
        self.min_session_timeout_ms: float = 5_000
        self.max_unacked_messages_per_subscription: int = 5_000
        self.max_monitored_item_queue_size: int = 10_000
        # Per-connection inbound message queue depth. data_received() refuses
        # further frames and closes the transport once this many parsed
        # messages are queued behind the processor coroutine.
        self.max_pending_messages_per_connection: int = 500
        # Maximum number of accepted TCP connections (pre-activation included).
        # Refused at connection_made() to prevent FD exhaustion via parked sockets
        # that never call ActivateSession.
        self.max_connections: int = 1_000
        # Connections that haven't activated a session this many seconds after
        # connecting are closed by the binary server. 0 disables the watchdog.
        self.max_pending_activation_seconds: float = 30.0
        # Subscription parameter clamps — protect against clients that ask for
        # near-infinite RevisedLifetimeCount and then close the session without
        # deleting subscriptions (CVE-2022-24298 family). Orphaned-subscription
        # lifetime is RevisedLifetimeCount * RevisedPublishingInterval, so the
        # count cap is what matters; PublishingInterval is left to the client.
        self.max_lifetime_count: int = 15_000
        self.max_keep_alive_count: int = 5_000
        # Total subscription count cap across the whole server. Past this,
        # CreateSubscription returns BadTooManySubscriptions.
        self.max_subscriptions: int = 1_000
        self.certificate: Any = None
        self.private_key: Any = None
        self.aspace = AddressSpace()
        self.attribute_service = AttributeService(self.aspace)
        self.view_service = ViewService(self.aspace)
        self.method_service = MethodService(self.aspace)
        self.node_mgt_service = NodeManagementService(self.aspace)
        self.asyncio_transports: list[Any] = []
        self.subscription_service: SubscriptionService = SubscriptionService(self.aspace, iserver=self)
        self.diagnostics = ServerDiagnostics(self.subscription_service)
        self.history_manager = HistoryManager(self)
        if user_manager is None:
            _logger.info("No user manager specified. Using default permissive manager instead.")
            user_manager = PermissiveUserManager()
        self.user_manager: UserManager = _checked_user_manager(user_manager)
        self.certificate_validator: CertificateValidatorMethod | None = None
        """hook to validate a certificate, raises a ServiceError when not valid"""
        # create a session to use on server side
        self.isession = InternalSession(
            self, self.aspace, self.subscription_service, "Internal", user=User(role=UserRole.Admin)
        )
        self.current_time_node = Node(self.isession, ua.NodeId(ua.ObjectIds.Server_ServerStatus_CurrentTime))
        self.server_status_node = Node(self.isession, ua.NodeId(ua.ObjectIds.Server_ServerStatus))
        self.time_task: asyncio.Task[None] | None = None
        self.diagnostics_task: asyncio.Task[None] | None = None
        self._diagnostics_start_enabled: bool = False
        self._time_task_stop = False
        self.match_discovery_endpoint_url: bool = True
        self.match_discovery_source_ip: bool = True
        self.supported_tokens: tuple[type, ...] = (
            ua.AnonymousIdentityToken,
            ua.X509IdentityToken,
            ua.UserNameIdentityToken,
        )

    async def init(self, shelffile: Path | None = None) -> None:
        await self.load_standard_address_space(shelffile)
        await self._address_space_fixes()
        await self.setup_nodes()
        await self.history_manager.init()
        if self.bind_condition_methods:
            await self.setup_condition_methods()

    async def setup_condition_methods(self) -> None:
        for etype in (ua.ObjectIds.RefreshStartEventType, ua.ObjectIds.RefreshEndEventType):
            evgen = EventGenerator(self.isession)
            await evgen.init(ua.NodeId(etype), add_generates_event=False)
            if type(self.bind_condition_methods) is int:
                evgen.event.Severity = self.bind_condition_methods
            self.subscription_service.standard_events[etype] = evgen

        self.isession.add_method_callback(
            ua.NodeId(ua.ObjectIds.ConditionType_ConditionRefresh), self.subscription_service.condition_refresh
        )
        self.isession.add_method_callback(
            ua.NodeId(ua.ObjectIds.ConditionType_ConditionRefresh2), self.subscription_service.condition_refresh
        )

    async def setup_nodes(self) -> None:
        """
        Set up some nodes as defined by spec
        """
        uries = ["http://opcfoundation.org/UA/"]
        ns_node = Node(self.isession, ua.NodeId(ua.ObjectIds.Server_NamespaceArray))
        await ns_node.write_value(uries)

        params = ua.WriteParameters()
        for nodeid in (
            ua.ObjectIds.Server_ServerCapabilities_OperationLimits_MaxNodesPerRead,
            ua.ObjectIds.Server_ServerCapabilities_OperationLimits_MaxNodesPerHistoryReadData,
            ua.ObjectIds.Server_ServerCapabilities_OperationLimits_MaxNodesPerHistoryReadEvents,
            ua.ObjectIds.Server_ServerCapabilities_OperationLimits_MaxNodesPerWrite,
            ua.ObjectIds.Server_ServerCapabilities_OperationLimits_MaxNodesPerHistoryUpdateData,
            ua.ObjectIds.Server_ServerCapabilities_OperationLimits_MaxNodesPerHistoryUpdateEvents,
            ua.ObjectIds.Server_ServerCapabilities_OperationLimits_MaxNodesPerMethodCall,
            ua.ObjectIds.Server_ServerCapabilities_OperationLimits_MaxNodesPerBrowse,
            ua.ObjectIds.Server_ServerCapabilities_OperationLimits_MaxNodesPerRegisterNodes,
            ua.ObjectIds.Server_ServerCapabilities_OperationLimits_MaxNodesPerTranslateBrowsePathsToNodeIds,
            ua.ObjectIds.Server_ServerCapabilities_OperationLimits_MaxNodesPerNodeManagement,
            ua.ObjectIds.Server_ServerCapabilities_OperationLimits_MaxMonitoredItemsPerCall,
        ):
            attr = ua.WriteValue()
            attr.NodeId = ua.NodeId(nodeid)
            attr.AttributeId = ua.AttributeIds.Value
            attr.Value = ua.DataValue(
                ua.Variant(10000, ua.VariantType.UInt32),
                StatusCode=ua.StatusCode(ua.StatusCodes.Good),
                SourceTimestamp=datetime.now(UTC),
            )
            params.NodesToWrite.append(attr)
        result = await self.isession.write(params)
        result[0].check()

    async def load_standard_address_space(self, shelf_file: Path | None = None) -> None:
        if shelf_file:
            if shelf_file.is_file() or shelf_file.with_suffix(".db").is_file():  # noqa: ASYNC240
                # import address space from shelf
                self.aspace.load_aspace_shelf(shelf_file)
                return
        # import address space from code generated from xml
        from .standard_address_space import standard_address_space

        await asyncio.to_thread(standard_address_space.fill_address_space, self.node_mgt_service)
        # import address space directly from xml, this has performance impact so disabled
        # importer = xmlimporter.XmlImporter(self.node_mgt_service)
        # importer.import_xml("/path/to/python-asyncua/schemas/Opc.Ua.NodeSet2.xml", self)
        if shelf_file:
            # path was supplied, but file doesn't exist - create one for next start up
            await asyncio.to_thread(self.aspace.make_aspace_shelf, shelf_file)

    async def _address_space_fixes(self) -> None:
        """
        Looks like the xml definition of address space has some error. This is a good place to fix them
        """
        it = ua.AddReferencesItem()
        it.SourceNodeId = ua.NodeId(ua.ObjectIds.BaseObjectType)
        it.ReferenceTypeId = ua.NodeId(ua.ObjectIds.Organizes)
        it.IsForward = False
        it.TargetNodeId = ua.NodeId(ua.ObjectIds.ObjectTypesFolder)
        it.TargetNodeClass = ua.NodeClass.Object

        it2 = ua.AddReferencesItem()
        it2.SourceNodeId = ua.NodeId(ua.ObjectIds.BaseDataType)
        it2.ReferenceTypeId = ua.NodeId(ua.ObjectIds.Organizes)
        it2.IsForward = False
        it2.TargetNodeId = ua.NodeId(ua.ObjectIds.DataTypesFolder)
        it2.TargetNodeClass = ua.NodeClass.Object

        results = await self.isession.add_references([it, it2])
        for res in results:
            res.check()

    def load_address_space(self, path: str | Path) -> None:
        """
        Load address space from path
        """
        self.aspace.load(path)

    def dump_address_space(self, path: str | Path) -> None:
        """
        Dump current address space to path
        """
        self.aspace.dump(path)

    async def start(self) -> None:
        self.logger.info("starting internal server")
        for edp in self.endpoints:
            self._known_servers[edp.Server.ApplicationUri] = ServerDesc(edp.Server)
        status = copy(await self.server_status_node.read_value()) or ua.ServerStatusDataType()
        status.State = ua.ServerState.Running
        status.StartTime = datetime.now(UTC)
        await self.server_status_node.write_value(status)
        await Node(self.isession, ua.NodeId(ua.ObjectIds.Server_ServerStatus_State)).write_value(
            ua.ServerState.Running, ua.VariantType.Int32
        )
        await Node(self.isession, ua.NodeId(ua.ObjectIds.Server_ServerStatus_StartTime)).write_value(status.StartTime)
        await self._init_diagnostics_nodes()
        if not self.disabled_clock:
            self.time_task = asyncio.create_task(self._set_current_time_loop())
        self.diagnostics_task = asyncio.create_task(self._set_diagnostics_loop())

    async def stop(self) -> None:
        self.logger.info("stopping internal server")
        self._time_task_stop = True
        if self.time_task:
            await self.time_task
        if self.diagnostics_task:
            self.diagnostics_task.cancel()
            try:
                await self.diagnostics_task
            except asyncio.CancelledError:
                pass
        self.method_service.stop()
        await self.isession.close_session()
        await self.history_manager.stop()

    async def _set_current_time_loop(self) -> None:
        while not self._time_task_stop:
            status = copy(await self.server_status_node.read_value())
            status.CurrentTime = datetime.now(UTC)
            await self.server_status_node.write_value(status)
            await self.current_time_node.write_value(status.CurrentTime)
            await asyncio.sleep(1)

    async def _init_diagnostics_nodes(self) -> None:
        await self._write_diagnostics_snapshot()
        enabled_flag = ua.NodeId(ua.ObjectIds.Server_ServerDiagnostics_EnabledFlag)
        variant = ua.Variant(self._diagnostics_start_enabled, ua.VariantType.Boolean)
        await self.write_attribute_value(enabled_flag, ua.DataValue(variant))
        if self._diagnostics_start_enabled:
            self.diagnostics.on_enabled_flag_written(True)
        self.set_attribute_value_setter(enabled_flag, self._on_enabled_flag_written)

    async def enable_diagnostics(self) -> None:
        """
        Start collecting diagnostics data. Same effect as writing TRUE to the
        EnabledFlag node from a client: resets all counters (Part 5 §6.3.3).
        Before start() the request is remembered and applied while initializing
        the diagnostics nodes.
        """
        if self.diagnostics_task is None:
            self._diagnostics_start_enabled = True
            return
        await self._set_diagnostics_enabled_flag(True)

    async def disable_diagnostics(self) -> None:
        """
        Stop collecting diagnostics data and freeze the diagnostic nodes at
        their current values. Same effect as writing FALSE to the EnabledFlag
        node from a client.
        """
        if self.diagnostics_task is None:
            self._diagnostics_start_enabled = False
            return
        await self._set_diagnostics_enabled_flag(False)

    async def _set_diagnostics_enabled_flag(self, enabled: bool) -> None:
        enabled_flag = ua.NodeId(ua.ObjectIds.Server_ServerDiagnostics_EnabledFlag)
        await self.write_attribute_value(enabled_flag, ua.DataValue(ua.Variant(enabled, ua.VariantType.Boolean)))

    def _on_enabled_flag_written(self, node: NodeData, attr: ua.AttributeIds, value: ua.DataValue) -> None:
        node.attributes[attr].value = value
        if attr != ua.AttributeIds.Value or value.Value is None or value.Value.Value is None:
            return
        self.diagnostics.on_enabled_flag_written(bool(value.Value.Value))

    async def _set_diagnostics_loop(self) -> None:
        while not self._time_task_stop:
            if self.diagnostics.enabled:
                try:
                    await self._write_diagnostics_snapshot()
                except Exception:
                    self.logger.exception("Error while writing diagnostics nodes")
            await asyncio.sleep(1)

    async def _write_diagnostics_snapshot(self) -> None:
        now = datetime.now(UTC)
        for nodeid, variant in self.diagnostics.node_values(self.diagnostics.snapshot()).items():
            current = self.read_attribute_value(nodeid).Value
            if current is not None and current.VariantType == variant.VariantType and current.Value == variant.Value:
                continue
            await self.write_attribute_value(nodeid, ua.DataValue(variant, SourceTimestamp=now))

    def get_new_channel_id(self) -> int:
        self._channel_id_counter += 1
        return self._channel_id_counter

    def add_endpoint(self, endpoint: ua.EndpointDescription) -> None:
        self.endpoints.append(endpoint)

    def _mangle_endpoint_url(
        self,
        ep_url: str,
        params_ep_url: str | None = None,
        sockname: SockName | None = None,
    ) -> str:
        url = urlparse(ep_url)
        if self.match_discovery_endpoint_url and params_ep_url:
            try:
                netloc = urlparse(params_ep_url).netloc
            except ValueError:
                netloc = ""
            if netloc:
                return url._replace(netloc=netloc).geturl()
        if self.match_discovery_source_ip and sockname:
            host = f"[{sockname[0]}]" if ":" in sockname[0] else sockname[0]
            return url._replace(netloc=f"{host}:{sockname[1]}").geturl()
        return url.geturl()

    async def get_endpoints(
        self, params: ua.GetEndpointsParameters | None = None, sockname: SockName | None = None
    ) -> list[ua.EndpointDescription]:
        self.logger.info("get endpoint")
        edps = []
        params_ep_url = params.EndpointUrl if params else None
        for edp in self.endpoints:
            edp = copy(edp)
            edp.EndpointUrl = self._mangle_endpoint_url(
                edp.EndpointUrl or "", params_ep_url=params_ep_url, sockname=sockname
            )
            edp.Server = copy(edp.Server)
            edp.Server.DiscoveryUrls = [
                self._mangle_endpoint_url(url, params_ep_url=params_ep_url, sockname=sockname)
                for url in edp.Server.DiscoveryUrls
            ]
            edps.append(edp)
        return edps

    def find_servers(
        self, params: ua.FindServersParameters, sockname: SockName | None = None
    ) -> list[ua.ApplicationDescription]:
        servers = []
        params_server_uris = [uri.split(":") for uri in params.ServerUris] if params.ServerUris else []
        our_application_uris = [edp.Server.ApplicationUri for edp in self.endpoints]
        for desc in self._known_servers.values():
            if params_server_uris:
                if desc.Server.ApplicationUri is None:
                    continue
                serv_uri = desc.Server.ApplicationUri.split(":")
                if not any(serv_uri[: len(uri)] == uri for uri in params_server_uris):
                    continue
            if desc.Server.ApplicationUri in our_application_uris:
                serv = copy(desc.Server)
                serv.DiscoveryUrls = [
                    self._mangle_endpoint_url(url, params_ep_url=params.EndpointUrl, sockname=sockname)
                    for url in serv.DiscoveryUrls
                ]
            else:
                serv = desc.Server
            servers.append(serv)
        return servers

    def register_server(
        self,
        server: ua.RegisteredServer,
        conf: list[ua.ExtensionObjectField[ua.DiscoveryConfiguration]] | None = None,
    ) -> None:
        appdesc = ua.ApplicationDescription()
        appdesc.ApplicationUri = server.ServerUri
        appdesc.ProductUri = server.ProductUri
        # FIXME: select name from client locale
        appdesc.ApplicationName = server.ServerNames[0]
        appdesc.ApplicationType = server.ServerType
        appdesc.DiscoveryUrls = server.DiscoveryUrls
        # FIXME: select discovery uri using reachability from client network
        appdesc.GatewayServerUri = server.GatewayServerUri
        self._known_servers[server.ServerUri] = ServerDesc(appdesc, conf)

    def register_server2(self, params: ua.RegisterServer2Parameters) -> list[ua.StatusCode]:
        self.register_server(params.Server, params.DiscoveryConfiguration)
        return [ua.StatusCode() for _ in params.DiscoveryConfiguration]

    def create_session(
        self, name: str, user: User = User(role=UserRole.Anonymous), external: bool = False
    ) -> InternalSession:
        return InternalSession(self, self.aspace, self.subscription_service, name, user=user, external=external)

    def lookup_external_session(self, auth_token: ua.NodeId) -> "InternalSession | None":
        return self._external_sessions.get(auth_token)

    def register_external_session(self, session: "InternalSession") -> None:
        self._external_sessions[session.auth_token] = session

    def unregister_external_session(self, session: "InternalSession") -> None:
        self._external_sessions.pop(session.auth_token, None)

    async def enable_history_data_change(
        self, node: Node, period: timedelta | None = timedelta(days=7), count: int = 0
    ) -> None:
        """
        Set attribute Historizing of node to True and start storing data for history
        """
        await node.write_attribute(ua.AttributeIds.Historizing, ua.DataValue(ua.Variant.boolean(True)))
        await node.set_attr_bit(ua.AttributeIds.AccessLevel, ua.AccessLevel.HistoryRead)
        await node.set_attr_bit(ua.AttributeIds.UserAccessLevel, ua.AccessLevel.HistoryRead)
        await self.history_manager.historize_data_change(node, period, count)

    async def disable_history_data_change(self, node: Node) -> None:
        """
        Set attribute Historizing of node to False and stop storing data for history
        """
        await node.write_attribute(ua.AttributeIds.Historizing, ua.DataValue(ua.Variant.boolean(False)))
        await node.unset_attr_bit(ua.AttributeIds.AccessLevel, ua.AccessLevel.HistoryRead)
        await node.unset_attr_bit(ua.AttributeIds.UserAccessLevel, ua.AccessLevel.HistoryRead)
        await self.history_manager.dehistorize(node)

    async def enable_history_event(
        self, source: Node, period: timedelta | None = timedelta(days=7), count: int = 0
    ) -> None:
        """
        Set attribute History Read of object events to True and start storing data for history
        """
        event_notifier = await source.read_event_notifier()
        if ua.EventNotifier.SubscribeToEvents not in event_notifier:
            raise ua.UaError("Node does not generate events", event_notifier)
        if ua.EventNotifier.HistoryRead not in event_notifier:
            event_notifier.add(ua.EventNotifier.HistoryRead)
            await source.set_event_notifier(event_notifier)
        await self.history_manager.historize_event(source, period, count)

    async def disable_history_event(self, source: Node) -> None:
        """
        Set attribute History Read of node to False and stop storing data for history
        """
        await source.unset_attr_bit(ua.AttributeIds.EventNotifier, ua.EventNotifier.HistoryRead)
        await self.history_manager.dehistorize(source)

    def subscribe_server_callback(self, event: EventName, handle: Callable[..., Any]) -> None:
        """
        Create a subscription from event to handle
        """
        self.callback_service.addListener(event, handle)

    def unsubscribe_server_callback(self, event: EventName, handle: Callable[..., Any]) -> None:
        """
        Remove a subscription from event to handle
        """
        self.callback_service.removeListener(event, handle)

    async def write_attribute_value(
        self, nodeid: ua.NodeId, datavalue: ua.DataValue, attr: ua.AttributeIds = ua.AttributeIds.Value
    ) -> ua.StatusCode:
        """
        directly write datavalue to the Attribute, bypassing some checks and structure creation,
        so it is a little faster
        """
        return await self.aspace.write_attribute_value(nodeid, attr, datavalue)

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
        self.aspace.set_attribute_value_callback(nodeid, attr, callback)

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
        self.aspace.set_attribute_value_setter(nodeid, attr, setter)

    def read_attribute_value(self, nodeid: ua.NodeId, attr: int = ua.AttributeIds.Value) -> ua.DataValue:
        """
        directly read datavalue of the Attribute
        """
        return self.aspace.read_attribute_value(nodeid, attr)

    def set_user_manager(self, user_manager: UserManager) -> None:
        """
        set up a function which that will check for authorize users. Input function takes username
        and password as parameters and returns True of user is allowed access, False otherwise.
        """
        self.user_manager = _checked_user_manager(user_manager)

    def _user_token_policy(
        self, isession: InternalSession, token_type: ua.UserTokenType
    ) -> type[SecurityPolicy] | None:
        """
        Security policy the endpoint used by the session requires for a user token,
        None when the session does not use an endpoint
        """
        security = isession.channel_security
        if security is None:
            return None
        for edp in self.endpoints:
            if edp.SecurityMode != security.mode or edp.SecurityPolicyUri != security.policy_uri:
                continue
            for policy in edp.UserIdentityTokens:
                if policy.TokenType == token_type:
                    return security_policy_from_uri(policy.SecurityPolicyUri or security.policy_uri)
        self.logger.warning("Rejected %s user token, the endpoint does not offer it", token_type.name)
        raise ServiceError(ua.StatusCodes.BadIdentityTokenRejected)

    def _check_user_token_algorithm(self, algorithm: str | None, required: str) -> None:
        """
        See specs part 4, 7.40.4: the user token policy selects the algorithm
        """
        if (algorithm or "") != required:
            self.logger.warning("Rejected user token with algorithm %r, the endpoint requires %r", algorithm, required)
            raise ServiceError(ua.StatusCodes.BadSecurityPolicyRejected)

    def decrypt_user_token(
        self, isession: InternalSession, token: ua.UserNameIdentityToken
    ) -> tuple[str | None, str | None]:
        """
        unpack the username and password for the benefit of the user defined user manager
        """
        user_name = token.UserName
        password = token.Password

        policy = self._user_token_policy(isession, ua.UserTokenType.UserName)
        if policy is not None and password:
            self._check_user_token_algorithm(token.EncryptionAlgorithm, policy.AsymmetricEncryptionURI)

        if not token.EncryptionAlgorithm:
            return user_name, None if password is None else password.decode("utf-8")
        if password is None:
            raise ValueError("No password to decrypt")
        if token.EncryptionAlgorithm == "http://www.w3.org/2001/04/xmlenc#rsa-1_5":
            raw_pw = uacrypto.decrypt_rsa15(self.private_key, password)
        elif token.EncryptionAlgorithm == "http://www.w3.org/2001/04/xmlenc#rsa-oaep":
            raw_pw = uacrypto.decrypt_rsa_oaep(self.private_key, password)
        elif token.EncryptionAlgorithm == "http://opcfoundation.org/UA/security/rsa-oaep-sha2-256":
            raw_pw = uacrypto.decrypt_rsa_oaep_sha256(self.private_key, password)
        else:
            self.logger.warning("Unknown password encoding %s", token.EncryptionAlgorithm)
            raise ValueError("Unknown password encoding")
        return user_name, self._password_from_secret(raw_pw, isession.nonce).decode("utf-8")

    @staticmethod
    def _password_from_secret(secret: bytes, server_nonce: bytes) -> bytes:
        if len(secret) < 4:
            raise ValueError("Wrong length in encrypted password")
        token_end = 4 + unpack_from("<I", secret)[0]
        if token_end > len(secret):
            raise ValueError("Wrong length in encrypted password")
        password_end = token_end - len(server_nonce)
        if not server_nonce or password_end < 4 or not compare_digest(secret[password_end:token_end], server_nonce):
            raise ValueError("Encrypted password does not carry the server nonce of the session")
        return secret[4:password_end]

    def verify_x509_token(
        self, isession: InternalSession, token: ua.X509IdentityToken, signature: ua.SignatureData
    ) -> bytes:
        """
        verify certificate signature
        """
        certificate_data = token.CertificateData
        cert = uacrypto.x509_from_der(certificate_data)
        alg = signature.Algorithm
        sig = signature.Signature

        challenge = b""
        if self.certificate is not None:
            challenge += uacrypto.der_from_x509(self.certificate)
        if isession.nonce is not None:
            challenge += isession.nonce

        if not (alg and sig):
            raise ValueError("No signature")
        if cert is None or certificate_data is None:
            raise ValueError("No certificate")

        policy = self._user_token_policy(isession, ua.UserTokenType.Certificate)
        if policy is not None:
            self._check_user_token_algorithm(alg, policy.AsymmetricSignatureURI)

        if alg == "http://www.w3.org/2000/09/xmldsig#rsa-sha1":
            uacrypto.verify_sha1(cert, challenge, sig)
        elif alg == "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256":
            uacrypto.verify_sha256(cert, challenge, sig)
        elif alg == "http://opcfoundation.org/UA/security/rsa-pss-sha2-256":
            uacrypto.verify_pss_sha256(cert, challenge, sig)
        else:
            self.logger.warning("Unknown certificate signature algorithm %s", alg)
            raise ValueError("Unknown algorithm")

        return certificate_data
