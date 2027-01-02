from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import Enum
from typing import TYPE_CHECKING, Any

from asyncua import ua
from asyncua.common.session_interface import AbstractSession
from asyncua.crypto.permission_rules import User, UserRole

from ..common.callback import CallbackType, ServerItemCallback
from ..common.utils import ServiceError, create_nonce
from ..crypto.uacrypto import x509
from .address_space import AddressSpace
from .browse_continuation import BrowseContinuationPoints
from .internal_subscription import UserIdentity
from .server_diagnostics import SessionCloseReason
from .subscription_service import SubscriptionService

if TYPE_CHECKING:
    from .internal_server import InternalServer, SockName


class SessionState(Enum):
    Created = 0
    Activated = 1
    Closed = 2


_CLIENT_USER_ID_HISTORY_LIMIT = 10


@dataclass(frozen=True)
class ChannelSecurity:
    certificate: bytes | None
    policy_uri: str
    mode: ua.MessageSecurityMode


class InternalSession(AbstractSession):
    """ """

    max_connections = 1000
    _current_connections = 0
    _counter = 10

    def __init__(
        self,
        internal_server: InternalServer,
        aspace: AddressSpace,
        submgr: SubscriptionService,
        name: str,
        user: User = User(role=UserRole.Anonymous),
        external: bool = False,
    ) -> None:
        self.logger = logging.getLogger(__name__)
        self.iserver: InternalServer = internal_server
        # define if session is external, we need to copy some objects if it is internal
        self.external = external
        self.aspace: AddressSpace = aspace
        self.subscription_service: SubscriptionService = submgr
        self.name: str = name
        self.user: User = user
        self.nonce: bytes = b""
        self.client_application_uri: str | None = None
        self.user_identity: UserIdentity | None = None
        self.client_user_id_of_session: str | None = None
        self.client_user_id_history: list[str] = []
        self._browse_continuation_points = BrowseContinuationPoints()
        self.state = SessionState.Created
        self.session_id = ua.NodeId(self._counter)
        InternalSession._counter += 1
        self.auth_token = ua.NodeId(create_nonce(32), 0, ua.NodeIdType.ByteString)
        self.channel_security: ChannelSecurity | None = None
        self.channel_owner: object | None = None
        self.session_name: str | None = None
        self.client_description: ua.ApplicationDescription = ua.ApplicationDescription()
        self.server_uri: str | None = None
        self.endpoint_url: str | None = None
        self.locale_ids: list[ua.LocaleId] = []
        self.requested_session_timeout: float = 0.0
        self.max_response_message_size: int = 0
        self.connection_time: datetime = datetime.now(UTC)
        self.last_contact: datetime = self.connection_time
        self.diagnostics = ua.SessionDiagnosticsDataType()
        self.service_counters: dict[str, ua.ServiceCounterDataType] = {}
        self.unauthorized_request_count: int = 0
        self.logger.info("Created internal session %s", self.name)
        self.session_timeout: float = 0.0
        self._last_activity: float = time.monotonic()
        self._timeout_task: asyncio.Task[None] | None = None
        if self.external:
            self.iserver.register_external_session(self)
            self.iserver.diagnostics.on_session_created(self)

    def diagnostics_snapshot(self) -> ua.SessionDiagnosticsDataType:
        self.diagnostics.SessionId = self.session_id
        self.diagnostics.SessionName = self.session_name
        self.diagnostics.ClientDescription = replace(self.client_description)
        self.diagnostics.ServerUri = self.server_uri
        self.diagnostics.EndpointUrl = self.endpoint_url
        self.diagnostics.LocaleIds = list(self.locale_ids)
        self.diagnostics.ActualSessionTimeout = self.requested_session_timeout
        self.diagnostics.MaxResponseMessageSize = self.max_response_message_size
        self.diagnostics.ClientConnectionTime = self.connection_time
        self.diagnostics.ClientLastContactTime = self.last_contact
        for field, counter in self.service_counters.items():
            setattr(self.diagnostics, field, ua.ServiceCounterDataType(counter.TotalCount, counter.ErrorCount))
        self.diagnostics.UnauthorizedRequestCount = self.unauthorized_request_count
        return self.diagnostics

    def __str__(self) -> str:
        return (
            f"InternalSession(name:{self.name}, user:{self.user}, id:{self.session_id}, auth_token:{self.auth_token})"
        )

    async def get_endpoints(
        self, parameters: ua.GetEndpointsParameters | None = None, sockname: SockName | None = None
    ) -> list[ua.EndpointDescription]:
        return await self.iserver.get_endpoints(parameters, sockname)

    def is_activated(self) -> bool:
        return self.state == SessionState.Activated

    async def create_session(
        self, parameters: ua.CreateSessionParameters, sockname: SockName | None = None
    ) -> ua.CreateSessionResult:
        self.logger.info("Create session request")
        result = ua.CreateSessionResult()
        result.SessionId = self.session_id
        result.AuthenticationToken = self.auth_token
        requested_timeout_ms = float(parameters.RequestedSessionTimeout or 0)
        revised_ms = min(
            max(requested_timeout_ms, self.iserver.min_session_timeout_ms),
            self.iserver.max_session_timeout_ms,
        )
        if revised_ms != requested_timeout_ms:
            self.logger.info("Clamping RequestedSessionTimeout %.0fms to %.0fms", requested_timeout_ms, revised_ms)
        result.RevisedSessionTimeout = revised_ms
        result.MaxRequestMessageSize = 65536
        self.session_timeout = result.RevisedSessionTimeout / 1000
        self.client_application_uri = parameters.ClientDescription.ApplicationUri
        self.session_name = parameters.SessionName
        self.client_description = parameters.ClientDescription
        self.server_uri = parameters.ServerUri
        self.endpoint_url = parameters.EndpointUrl
        self.requested_session_timeout = requested_timeout_ms
        self.max_response_message_size = parameters.MaxResponseMessageSize

        if self.iserver.certificate_validator and parameters.ClientCertificate:
            await self.iserver.certificate_validator(
                x509.load_der_x509_certificate(parameters.ClientCertificate), parameters.ClientDescription
            )

        self.nonce = create_nonce(32)
        result.ServerNonce = self.nonce

        ep_params = ua.GetEndpointsParameters()
        ep_params.EndpointUrl = parameters.EndpointUrl
        result.ServerEndpoints = await self.get_endpoints(parameters=ep_params, sockname=sockname)
        return result

    async def close_session(
        self, delete_subs: bool = True, reason: SessionCloseReason = SessionCloseReason.NORMAL
    ) -> None:
        self.logger.info("close session %s", self.name)
        if self.state == SessionState.Closed:
            return
        activated = self.is_activated()
        if activated:
            InternalSession._current_connections -= 1
        if InternalSession._current_connections < 0:
            InternalSession._current_connections = 0
        self.state = SessionState.Closed
        if self._timeout_task is not None and self._timeout_task is not asyncio.current_task():
            self._timeout_task.cancel()
        if self.external:
            self.iserver.unregister_external_session(self)
            self.iserver.diagnostics.on_session_closed(self, reason, activated)
        if delete_subs:
            await self.delete_subscriptions(
                [id for id, sub in self.subscription_service.subscriptions.items() if sub.session_id == self.session_id]
            )

    def touch(self) -> None:
        self._last_activity = time.monotonic()
        if self.iserver.diagnostics.enabled:
            self.last_contact = datetime.now(UTC)

    def _start_timeout_watchdog(self) -> None:
        if self.session_timeout <= 0:
            return
        if self._timeout_task is not None and not self._timeout_task.done():
            return
        self._timeout_task = asyncio.create_task(self._timeout_loop())

    async def _timeout_loop(self) -> None:
        try:
            while self.state is not SessionState.Closed:
                timeout = self.session_timeout
                idle = time.monotonic() - self._last_activity
                remaining = timeout - idle
                if remaining <= 0:
                    self.logger.info("Session %s idle past %ss; closing", self.name, timeout)
                    await self.close_session(True, SessionCloseReason.TIMEOUT)
                    return
                await asyncio.sleep(min(remaining, max(timeout / 4, 0.1)))
        except asyncio.CancelledError:
            pass
        except Exception:
            self.logger.exception("Session timeout watchdog crashed")

    def _identify_user(
        self, id_token: ua.UserIdentityToken | ua.ExtensionObject, security_mode: ua.MessageSecurityMode
    ) -> UserIdentity | None:
        if isinstance(id_token, ua.UserNameIdentityToken) and id_token.UserName:
            return ("UserName", id_token.UserName)
        if isinstance(id_token, ua.X509IdentityToken) and id_token.CertificateData:
            return ("X509", id_token.CertificateData)
        signed_channel = security_mode in (ua.MessageSecurityMode.Sign, ua.MessageSecurityMode.SignAndEncrypt)
        if isinstance(id_token, ua.AnonymousIdentityToken) and signed_channel and self.client_application_uri:
            return ("Anonymous", self.client_application_uri)
        return None

    def _authenticated_user_name(self) -> str | None:
        if self.user is not None and self.user.name:
            return self.user.name
        identity = self.user_identity
        if identity is not None and identity[0] == "UserName" and isinstance(identity[1], str):
            return identity[1]
        return None

    async def activate_session(
        self,
        parameters: ua.ActivateSessionParameters,
        peer_certificate: bytes | None,
        require_same_user: bool = False,
        security_mode: ua.MessageSecurityMode = ua.MessageSecurityMode.None_,
    ) -> ua.ActivateSessionResult:
        self.logger.info("activate session")
        result = ua.ActivateSessionResult()
        if self.state == SessionState.Closed:
            raise ServiceError(ua.StatusCodes.BadSessionIdInvalid)
        first_activation = self.state == SessionState.Created
        if first_activation and InternalSession._current_connections >= InternalSession.max_connections:
            raise ServiceError(ua.StatusCodes.BadMaxConnectionsReached)
        for _ in parameters.ClientSoftwareCertificates:
            result.Results.append(ua.StatusCode())
        id_token = parameters.UserIdentityToken
        if isinstance(id_token, ua.ExtensionObject) and id_token.TypeId == ua.NodeId(ua.ObjectIds.Null):
            # https://reference.opcfoundation.org/Core/Part4/v104/docs/5.6.3
            # Null or empty user token shall always be interpreted as anonymous.
            id_token = ua.AnonymousIdentityToken()
        # Check if security policy is supported
        if not isinstance(id_token, self.iserver.supported_tokens):
            self.logger.error("Rejected active session UserIdentityToken not supported")
            raise ServiceError(ua.StatusCodes.BadIdentityTokenRejected)
        if self.iserver.user_manager is not None:
            try:
                if isinstance(id_token, ua.UserNameIdentityToken):
                    username, password = self.iserver.decrypt_user_token(self, id_token)
                elif isinstance(id_token, ua.X509IdentityToken):
                    peer_certificate = self.iserver.verify_x509_token(self, id_token, parameters.UserTokenSignature)
                    username, password = None, None
                else:
                    username, password = None, None
            except (ServiceError, ua.UaStatusCodeError):
                raise
            except Exception:
                raise ServiceError(ua.StatusCodes.BadIdentityTokenInvalid)

            user = self.iserver.user_manager.get_user(
                self.iserver, username=username, password=password, certificate=peer_certificate
            )
            if inspect.isawaitable(user):
                user = await user
            if user is None:
                raise ServiceError(ua.StatusCodes.BadUserAccessDenied)
            if require_same_user and user != self.user:
                self.logger.warning("Rejected moving session %s to a new channel with a different user", self.name)
                raise ServiceError(ua.StatusCodes.BadIdentityTokenRejected)
            self.user = user
        self.user_identity = self._identify_user(id_token, security_mode)
        user_name = self._authenticated_user_name()
        if user_name is not None:
            if first_activation and self.client_user_id_of_session is None:
                self.client_user_id_of_session = user_name
            if not self.client_user_id_history or self.client_user_id_history[-1] != user_name:
                self.client_user_id_history.append(user_name)
                del self.client_user_id_history[:-_CLIENT_USER_ID_HISTORY_LIMIT]
        self.locale_ids = list(parameters.LocaleIds)
        self.subscription_service.set_user_identity(self.session_id, self.user_identity)
        self.nonce = create_nonce(32)
        result.ServerNonce = self.nonce
        self.state = SessionState.Activated
        if first_activation:
            InternalSession._current_connections += 1
        self.touch()
        self._start_timeout_watchdog()
        self.logger.info("Activated internal session %s for user %s", self.name, self.user)
        return result

    async def read(self, parameters: ua.ReadParameters) -> list[ua.DataValue]:
        if self.user is None:
            user = User()
        else:
            user = self.user
        await self.iserver.callback_service.dispatch(
            CallbackType.PreRead, ServerItemCallback(parameters, None, user, self.external)
        )
        results = self.iserver.attribute_service.read(parameters, user=user)
        await self.iserver.callback_service.dispatch(
            CallbackType.PostRead, ServerItemCallback(parameters, results, user, self.external)
        )
        return results

    async def history_read(self, parameters: ua.HistoryReadParameters) -> list[ua.HistoryReadResult]:
        return await self.iserver.history_manager.read_history(parameters)

    async def history_update(self, parameters: ua.HistoryUpdateParameters) -> list[ua.HistoryUpdateResult]:
        return self.iserver.history_manager.update_history(parameters)

    async def write(self, parameters: ua.WriteParameters) -> list[ua.StatusCode]:
        if self.user is None:
            user = User()
        else:
            user = self.user
        await self.iserver.callback_service.dispatch(
            CallbackType.PreWrite, ServerItemCallback(parameters, None, user, self.external)
        )
        write_result = await self.iserver.attribute_service.write(parameters, user=user)
        await self.iserver.callback_service.dispatch(
            CallbackType.PostWrite, ServerItemCallback(parameters, write_result, user, self.external)
        )
        return write_result

    async def browse(self, parameters: ua.BrowseParameters) -> list[ua.BrowseResult]:
        results = self.iserver.view_service.browse(parameters)
        page_size = parameters.RequestedMaxReferencesPerNode
        return [self._browse_continuation_points.first_page(result, page_size) for result in results]

    async def browse_next(self, parameters: ua.BrowseNextParameters) -> list[ua.BrowseResult]:
        release = parameters.ReleaseContinuationPoints
        return [
            self._browse_continuation_points.next_page(continuation_point, release)
            for continuation_point in parameters.ContinuationPoints
        ]

    async def register_nodes(self, nodes: list[ua.NodeId]) -> list[ua.NodeId]:
        self.logger.info("Node registration not implemented")
        return nodes

    async def unregister_nodes(self, nodes: list[ua.NodeId]) -> None:
        self.logger.info("Node registration not implemented")

    async def translate_browsepaths_to_nodeids(self, parameters: list[ua.BrowsePath]) -> list[ua.BrowsePathResult]:
        return self.iserver.view_service.translate_browsepaths_to_nodeids(parameters)

    async def add_nodes(self, parameters: list[ua.AddNodesItem]) -> list[ua.AddNodesResult]:
        return self.iserver.node_mgt_service.add_nodes(parameters, self.user)

    async def delete_nodes(self, parameters: ua.DeleteNodesParameters) -> list[ua.StatusCode]:
        return await self.iserver.node_mgt_service.delete_nodes(parameters, self.user)

    async def add_references(self, parameters: list[ua.AddReferencesItem]) -> list[ua.StatusCode]:
        return self.iserver.node_mgt_service.add_references(parameters, self.user)

    async def delete_references(self, parameters: list[ua.DeleteReferencesItem]) -> list[ua.StatusCode]:
        return self.iserver.node_mgt_service.delete_references(parameters, self.user)

    def add_method_callback(self, methodid: ua.NodeId, callback: Callable[..., Any]) -> ua.StatusCode:
        return self.aspace.add_method_callback(methodid, callback)

    async def call(self, parameters: list[ua.CallMethodRequest]) -> list[ua.CallMethodResult]:
        """COROUTINE"""
        return await self.iserver.method_service.call(parameters)

    async def create_subscription(
        self,
        parameters: ua.CreateSubscriptionParameters,
        callback: Callable[..., Any],
        request_callback: Callable[..., Any] | None = None,
    ) -> ua.CreateSubscriptionResult:
        result = await self.subscription_service.create_subscription(
            parameters, callback, self.session_id, request_callback=request_callback, user_identity=self.user_identity
        )
        return result

    async def create_monitored_items(
        self, parameters: ua.CreateMonitoredItemsParameters
    ) -> list[ua.MonitoredItemCreateResult]:
        """Returns Future"""
        subscription_result = await self.subscription_service.create_monitored_items(
            parameters,
            self.session_id,
            lambda readvalue: self.iserver.attribute_service.read_denial(readvalue, self.user),
        )
        await self.iserver.callback_service.dispatch(
            CallbackType.ItemSubscriptionCreated,
            ServerItemCallback(parameters, subscription_result, None, self.external),
        )
        return subscription_result

    async def modify_monitored_items(
        self, parameters: ua.ModifyMonitoredItemsParameters
    ) -> list[ua.MonitoredItemModifyResult]:
        subscription_result = self.subscription_service.modify_monitored_items(parameters, self.session_id)
        await self.iserver.callback_service.dispatch(
            CallbackType.ItemSubscriptionModified,
            ServerItemCallback(parameters, subscription_result, None, self.external),
        )
        return subscription_result

    async def set_monitoring_mode(self, parameters: ua.SetMonitoringModeParameters) -> list[ua.StatusCode]:
        return await self.subscription_service.set_monitoring_mode(parameters, self.session_id)

    async def set_publishing_mode(self, parameters: ua.SetPublishingModeParameters) -> list[ua.StatusCode]:
        return await self.subscription_service.set_publishing_mode(parameters, self.session_id)

    def republish(self, parameters: ua.RepublishParameters) -> ua.NotificationMessage:
        return self.subscription_service.republish(parameters, self.session_id)

    async def delete_subscriptions(self, subscription_ids: list[int]) -> list[ua.StatusCode]:
        return await self.subscription_service.delete_subscriptions(subscription_ids, self.session_id)

    async def delete_monitored_items(self, parameters: ua.DeleteMonitoredItemsParameters) -> list[ua.StatusCode]:
        # This is an async method, dues to symmetry with client code
        subscription_result = self.subscription_service.delete_monitored_items(parameters, self.session_id)
        await self.iserver.callback_service.dispatch(
            CallbackType.ItemSubscriptionDeleted,
            ServerItemCallback(parameters, subscription_result, None, self.external),
        )

        return subscription_result

    def publish(self, acks: Iterable[ua.SubscriptionAcknowledgement] | None = None) -> tuple[int, list[ua.StatusCode]]:
        return self.subscription_service.publish(acks or [], self.session_id)

    def modify_subscription(self, parameters: ua.ModifySubscriptionParameters) -> ua.ModifySubscriptionResult:
        # Sync because the underlying service is sync; the client-side UaSession
        # is async (RPC). Not part of AbstractSession because the shapes diverge.
        return self.subscription_service.modify_subscription(parameters, self.session_id)

    # The server-side override takes an extra `callback` (the per-connection
    # publish-response callback owned by the UaProcessor handling the transfer
    # request) so the rebound InternalSubscription delivers future publishes
    # to the new connection's socket. The client-side override has no such
    # need, hence the signature divergence.
    async def transfer_subscriptions(  # type: ignore[override]
        self,
        parameters: ua.TransferSubscriptionsParameters,
        callback: Callable[..., Any],
        request_callback: Callable[..., Any] | None = None,
    ) -> list[ua.TransferResult]:
        return await self.subscription_service.transfer_subscriptions(
            parameters, self.session_id, callback, request_callback=request_callback, user_identity=self.user_identity
        )
