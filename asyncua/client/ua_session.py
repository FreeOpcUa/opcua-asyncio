"""
OPC-UA Session: session-scoped state and services.

A `UaSession` owns the session lifecycle (CreateSession/ActivateSession/CloseSession),
the authentication token, the publish loop, and all session-scoped service calls
defined in `AbstractSession`. It uses a `UaClient` only as a transport.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import replace
from enum import Enum
from typing import TYPE_CHECKING, Any

from asyncua import ua
from asyncua.common.session_interface import AbstractSession
from asyncua.common.utils import Buffer, create_nonce
from asyncua.observer import Observer
from asyncua.ua.ua_binary import struct_from_binary
from asyncua.ua.uaerrors import (
    BadNoSubscription,
    BadSessionClosed,
    BadSessionIdInvalid,
    BadTimeout,
    BadUserAccessDenied,
    UaStructParsingError,
)

if TYPE_CHECKING:
    from asyncua.client.ua_client import UaClient


_logger = logging.getLogger(__name__)


class SessionState(Enum):
    NEW = "new"
    CREATING = "creating"
    CREATED = "created"
    ACTIVATING = "activating"
    ACTIVATED = "activated"
    CLOSING = "closing"
    CLOSED = "closed"


SessionActivationCallback = Callable[["UaSession"], Awaitable[ua.ActivateSessionParameters]]


def _local_namespace_uri(nodeid: ua.NodeId) -> str | None:
    if not isinstance(nodeid, ua.ExpandedNodeId) or nodeid.ServerIndex:
        return None
    return nodeid.NamespaceUri or None


class UaSession(AbstractSession):
    """
    Owns the OPC-UA session: authentication token, publish loop, subscription
    callbacks, and the AbstractSession service set. Uses a `UaClient` for
    transport-level RPC.
    """

    def __init__(self, client: UaClient) -> None:
        self.logger = logging.getLogger(f"{__name__}.UaSession")
        self._client = client
        self.authentication_token: ua.NodeId = ua.NodeId()
        self.session_id: ua.NodeId | None = None
        self.create_session_result: ua.CreateSessionResult | None = None
        self._server_nonce: bytes | None = None
        self._activation_callback: SessionActivationCallback | None = None
        self._create_parameters: ua.CreateSessionParameters | None = None
        self._recovery: asyncio.Future[Exception | None] | None = None
        self._recovery_timeout = 0.0
        self._close_lock = asyncio.Lock()
        self._state: SessionState = SessionState.NEW
        self._subscription_callbacks: dict[int, Callable[..., Any]] = {}
        self._publish_task: asyncio.Task[None] | None = None
        self._namespace_array: list[str] = []

    @property
    def observer(self) -> Observer:
        return self._client.observer

    @property
    def state(self) -> SessionState:
        return self._state

    @property
    def server_nonce(self) -> bytes | None:
        """Latest server nonce for building this session's activation parameters."""
        return self._server_nonce

    def _set_state(self, target: SessionState) -> None:
        """Set state. Callers know the right transition; no validation here."""
        self._state = target
        if target in (SessionState.CREATED, SessionState.ACTIVATED, SessionState.CLOSED):
            self._client._session_state_changed(self)

    @property
    def has_session(self) -> bool:
        """True when a server-side session exists that ActivateSession could reuse."""
        return self._state is not SessionState.CLOSED and not self.authentication_token.is_null()

    def restore_authentication_token(self, token: ua.NodeId) -> None:
        """Adopt the token used to resume an existing server-side session."""
        self.authentication_token = token
        self.rebind_authentication_token()

    def rebind_authentication_token(self) -> None:
        """Update the legacy protocol token for the default session only."""
        if self is self._client.session and self._client.protocol is not None:
            self._client.protocol.authentication_token = self.authentication_token

    def reset_authentication_token(self) -> None:
        """Forget the current token so a fresh CreateSession is required."""
        self.restore_authentication_token(ua.NodeId())

    async def _send_request(
        self,
        request: Any,
        timeout: float | None = None,
        message_type: ua.MessageType = ua.MessageType.SecureMessage,
    ) -> Buffer:
        if self is self._client.session:
            return await self._client._send_request(request, timeout, message_type)
        return await self._client._send_request(request, timeout, message_type, session=self)

    async def create_session(self, parameters: ua.CreateSessionParameters) -> ua.CreateSessionResult:
        self._check_recovery_pending()
        saved = deepcopy(parameters) if self._activation_callback is not None else None
        result = await self._create_session(parameters)
        self._create_parameters = saved
        self._recovery = None
        return result

    async def _create_session(self, parameters: ua.CreateSessionParameters) -> ua.CreateSessionResult:
        if self._client.protocol is None:
            raise ConnectionError("Connection is not open")
        self.logger.info("create_session")
        self._set_state(SessionState.CREATING)
        try:
            request = ua.CreateSessionRequest()
            request.Parameters = parameters
            data = await self._client._send_request(request)
            response = struct_from_binary(ua.CreateSessionResponse, data)
            self.logger.debug(response)
            response.ResponseHeader.ServiceResult.check()
        except BaseException:
            self._set_state(SessionState.NEW)
            raise
        self.restore_authentication_token(response.Parameters.AuthenticationToken)
        self.session_id = response.Parameters.SessionId
        self.create_session_result = response.Parameters
        self._server_nonce = response.Parameters.ServerNonce
        self._namespace_array = []
        self._set_state(SessionState.CREATED)
        return response.Parameters

    async def activate_session(self, parameters: ua.ActivateSessionParameters) -> ua.ActivateSessionResult:
        self._check_recovery_pending()
        result = await self._activate_session(parameters)
        self._recovery = None
        return result

    async def _activate_session(self, parameters: ua.ActivateSessionParameters) -> ua.ActivateSessionResult:
        self.logger.info("activate_session")
        previous_state = self._state
        self._set_state(SessionState.ACTIVATING)
        try:
            request = ua.ActivateSessionRequest()
            request.Parameters = parameters
            data = await self._send_request(request)
            response = struct_from_binary(ua.ActivateSessionResponse, data)
            self.logger.debug(response)
            response.ResponseHeader.ServiceResult.check()
        except BaseException:
            # Roll back to whichever state we were in (CREATED or ACTIVATED)
            self._state = previous_state
            raise
        self._server_nonce = response.Parameters.ServerNonce
        self._set_state(SessionState.ACTIVATED)
        return response.Parameters

    def _begin_recovery(self, timeout: float) -> bool:
        if self._activation_callback is None or self._state is not SessionState.ACTIVATED:
            return False
        self._recovery = asyncio.get_running_loop().create_future()
        self._recovery_timeout = timeout
        return True

    def _finish_recovery(self, error: Exception | None) -> None:
        if self._recovery is not None and not self._recovery.done():
            self._recovery.set_result(error)
            if error is None and self._state is SessionState.ACTIVATED:
                self.ensure_publish_loop()

    def _check_recovery_pending(self) -> None:
        if self._recovery is not None and not self._recovery.done():
            raise ConnectionError("session recovery is in progress")

    def _check_recovery(self) -> None:
        self._check_recovery_pending()
        if self._recovery is not None and (error := self._recovery.result()) is not None:
            raise ConnectionError("session recovery failed") from error

    async def _wait_for_recovery(self) -> None:
        if self._recovery is not None and not self._recovery.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._recovery), self._recovery_timeout)
            except TimeoutError as exc:
                raise ConnectionError("timed out waiting for session recovery") from exc
        self._check_recovery()

    async def _recovery_activation(self) -> ua.ActivateSessionParameters:
        assert self._activation_callback is not None
        try:
            async with asyncio.timeout(self._recovery_timeout):
                return await self._activation_callback(self)
        except Exception as exc:
            raise ValueError("session activation callback failed") from exc

    async def _recover(self) -> None:
        async with self._close_lock:
            if self._recovery is None or self._recovery.done():
                return
            await self._stop_publish_loop()
            if self.has_session:
                activation = await self._recovery_activation()
                try:
                    await self._activate_session(activation)
                    return
                except (BadSessionIdInvalid, BadSessionClosed):
                    self.reset_authentication_token()
            assert self._create_parameters is not None
            self._subscription_callbacks.clear()
            await self._create_session(replace(self._create_parameters, ClientNonce=create_nonce()))
            try:
                await self._activate_session(await self._recovery_activation())
            except (Exception, asyncio.CancelledError):
                try:
                    await self._close_session(delete_subscriptions=True)
                except Exception:
                    self.logger.warning("Failed to close replacement session %s", self.session_id, exc_info=True)
                raise

    async def _stop_publish_loop(self) -> None:
        if self._publish_task and self._publish_task is not asyncio.current_task():
            self._publish_task.cancel()
            await asyncio.gather(self._publish_task, return_exceptions=True)

    async def close_session(self, delete_subscriptions: bool) -> None:
        async with self._close_lock:
            try:
                await self._close_session(delete_subscriptions)
            finally:
                if self._state is SessionState.CLOSED:
                    self._finish_recovery(ConnectionError("session closed during recovery"))

    async def _close_session(self, delete_subscriptions: bool) -> None:
        self.logger.info("close_session")
        if self._state in (SessionState.CLOSED, SessionState.CLOSING):
            return
        await self._stop_publish_loop()
        if self._state is SessionState.NEW:
            self._set_state(SessionState.CLOSED)
            return
        if not self._client.protocol:
            self.logger.warning("close_session but connection wasn't established")
            self._set_state(SessionState.CLOSING)
            self._set_state(SessionState.CLOSED)
            return
        self._set_state(SessionState.CLOSING)
        if self._client.protocol.is_closed:
            self.logger.warning("close_session was called but connection is closed")
            self._set_state(SessionState.CLOSED)
            return
        try:
            request = ua.CloseSessionRequest()
            request.DeleteSubscriptions = delete_subscriptions
            data = await self._send_request(request)
            response = struct_from_binary(ua.CloseSessionResponse, data)
            try:
                response.ResponseHeader.ServiceResult.check()
            except BadSessionClosed:
                # Closing the session with open publish requests leads to BadSessionClosed responses;
                # ignore it.
                pass
            except BadUserAccessDenied:
                # Older versions of asyncua didn't allow closing non-activated sessions; ignore it.
                pass
        finally:
            self._set_state(SessionState.CLOSED)

    # --- View Service Set ---

    async def browse(self, parameters: ua.BrowseParameters) -> list[ua.BrowseResult]:
        self.logger.info("browse")
        request = ua.BrowseRequest()
        request.Parameters = parameters
        data = await self._send_request(request)
        response = struct_from_binary(ua.BrowseResponse, data)
        self.logger.debug(response)
        response.ResponseHeader.ServiceResult.check()
        await self._resolve_references(response.Results)
        return response.Results

    async def browse_next(self, parameters: ua.BrowseNextParameters) -> list[ua.BrowseResult]:
        self.logger.debug("browse next")
        request = ua.BrowseNextRequest()
        request.Parameters = parameters
        data = await self._send_request(request)
        response = struct_from_binary(ua.BrowseNextResponse, data)
        self.logger.debug(response)
        response.ResponseHeader.ServiceResult.check()
        await self._resolve_references(response.Parameters.Results)
        return response.Parameters.Results

    async def translate_browsepaths_to_nodeids(self, parameters: list[ua.BrowsePath]) -> list[ua.BrowsePathResult]:
        self.logger.debug("translate_browsepath_to_nodeid")
        request = ua.TranslateBrowsePathsToNodeIdsRequest()
        request.Parameters.BrowsePaths = parameters
        data = await self._send_request(request)
        response = struct_from_binary(ua.TranslateBrowsePathsToNodeIdsResponse, data)
        self.logger.debug(response)
        response.ResponseHeader.ServiceResult.check()
        targets = [target for result in response.Results for target in result.Targets]
        nodeids = await self._resolve_nodeids([target.TargetId for target in targets])
        for target, nodeid in zip(targets, nodeids, strict=True):
            target.TargetId = nodeid
        return response.Results

    async def _resolve_references(self, results: list[ua.BrowseResult]) -> None:
        references = [reference for result in results for reference in result.References]
        nodeids = await self._resolve_nodeids([reference.NodeId for reference in references])
        type_definitions = await self._resolve_nodeids([reference.TypeDefinition for reference in references])
        for reference, nodeid, type_definition in zip(references, nodeids, type_definitions, strict=True):
            reference.NodeId = nodeid
            reference.TypeDefinition = type_definition

    async def _resolve_nodeids(self, nodeids: list[ua.NodeId]) -> list[ua.NodeId]:
        """
        Replace the namespace URI of NodeIds of this server by its index in the server's NamespaceArray:
        a request field of type NodeId cannot carry a URI. NodeIds with an unknown URI are returned unchanged.
        """
        uris = {uri for nodeid in nodeids if (uri := _local_namespace_uri(nodeid))}
        if not uris.issubset(self._namespace_array):
            self._namespace_array = await self._read_namespace_array()
        return [self._resolve_nodeid(nodeid) for nodeid in nodeids]

    def _resolve_nodeid(self, nodeid: ua.NodeId) -> ua.NodeId:
        uri = _local_namespace_uri(nodeid)
        if uri is None or uri not in self._namespace_array:
            return nodeid
        return ua.ExpandedNodeId(nodeid.Identifier, self._namespace_array.index(uri))

    async def _read_namespace_array(self) -> list[str]:
        [value] = await self.read_attributes([ua.NodeIds.Server_NamespaceArray], ua.AttributeIds.Value)
        return value.Value.Value if value.Value is not None and value.Value.Value else []

    async def register_nodes(self, nodes: list[ua.NodeId]) -> list[ua.NodeId]:
        self.logger.info("register_nodes")
        request = ua.RegisterNodesRequest()
        request.Parameters.NodesToRegister = nodes
        data = await self._send_request(request)
        response = struct_from_binary(ua.RegisterNodesResponse, data)
        self.logger.debug(response)
        response.ResponseHeader.ServiceResult.check()
        return response.Parameters.RegisteredNodeIds

    async def unregister_nodes(self, nodes: list[ua.NodeId]) -> None:
        self.logger.info("unregister_nodes")
        request = ua.UnregisterNodesRequest()
        request.Parameters.NodesToUnregister = nodes
        data = await self._send_request(request)
        response = struct_from_binary(ua.UnregisterNodesResponse, data)
        self.logger.debug(response)
        response.ResponseHeader.ServiceResult.check()

    # --- Attribute Service Set ---

    async def read(self, parameters: ua.ReadParameters) -> list[ua.DataValue]:
        self.logger.debug("read")
        request = ua.ReadRequest()
        request.Parameters = parameters
        data = await self._send_request(request)
        response = struct_from_binary(ua.ReadResponse, data)
        self.logger.debug(response)
        response.ResponseHeader.ServiceResult.check()
        return response.Results

    async def write(self, parameters: ua.WriteParameters) -> list[ua.StatusCode]:
        self.logger.debug("write")
        request = ua.WriteRequest()
        request.Parameters = parameters
        data = await self._send_request(request)
        response = struct_from_binary(ua.WriteResponse, data)
        self.logger.debug(response)
        response.ResponseHeader.ServiceResult.check()
        return response.Results

    async def history_read(self, parameters: ua.HistoryReadParameters) -> list[ua.HistoryReadResult]:
        self.logger.info("history_read")
        request = ua.HistoryReadRequest()
        request.Parameters = parameters
        data = await self._send_request(request)
        response = struct_from_binary(ua.HistoryReadResponse, data)
        self.logger.debug(response)
        response.ResponseHeader.ServiceResult.check()
        return response.Results

    async def history_update(self, parameters: ua.HistoryUpdateParameters) -> list[ua.HistoryUpdateResult]:
        self.logger.info("history_update")
        request = ua.HistoryUpdateRequest()
        request.Parameters = parameters
        data = await self._send_request(request)
        response = struct_from_binary(ua.HistoryUpdateResponse, data)
        self.logger.debug(response)
        response.ResponseHeader.ServiceResult.check()
        return response.Results

    async def read_attributes(self, nodeids: list[ua.NodeId], attr: ua.AttributeIds) -> list[ua.DataValue]:
        self.logger.info("read_attributes of several nodes")
        request = ua.ReadRequest()
        for nodeid in nodeids:
            rv = ua.ReadValueId()
            rv.NodeId = nodeid
            rv.AttributeId = attr
            request.Parameters.NodesToRead.append(rv)
        data = await self._send_request(request)
        response = struct_from_binary(ua.ReadResponse, data)
        response.ResponseHeader.ServiceResult.check()
        return response.Results

    async def write_attributes(
        self,
        nodeids: list[ua.NodeId],
        datavalues: list[ua.DataValue],
        attributeid: ua.AttributeIds = ua.AttributeIds.Value,
    ) -> list[ua.StatusCode]:
        self.logger.info("write_attributes of several nodes")
        request = ua.WriteRequest()
        for idx, nodeid in enumerate(nodeids):
            attr = ua.WriteValue()
            attr.NodeId = nodeid
            attr.AttributeId = attributeid
            attr.Value = datavalues[idx]
            request.Parameters.NodesToWrite.append(attr)
        data = await self._send_request(request)
        response = struct_from_binary(ua.WriteResponse, data)
        response.ResponseHeader.ServiceResult.check()
        return response.Results

    # --- NodeManagement Service Set ---

    async def add_nodes(self, parameters: list[ua.AddNodesItem]) -> list[ua.AddNodesResult]:
        self.logger.info("add_nodes")
        request = ua.AddNodesRequest()
        request.Parameters.NodesToAdd = parameters
        data = await self._send_request(request)
        response = struct_from_binary(ua.AddNodesResponse, data)
        self.logger.debug(response)
        response.ResponseHeader.ServiceResult.check()
        return response.Results

    async def add_references(self, parameters: list[ua.AddReferencesItem]) -> list[ua.StatusCode]:
        self.logger.info("add_references")
        request = ua.AddReferencesRequest()
        request.Parameters.ReferencesToAdd = parameters
        data = await self._send_request(request)
        response = struct_from_binary(ua.AddReferencesResponse, data)
        self.logger.debug(response)
        response.ResponseHeader.ServiceResult.check()
        return response.Results

    async def delete_references(self, parameters: list[ua.DeleteReferencesItem]) -> list[ua.StatusCode]:
        self.logger.info("delete")
        request = ua.DeleteReferencesRequest()
        request.Parameters.ReferencesToDelete = parameters
        data = await self._send_request(request)
        response = struct_from_binary(ua.DeleteReferencesResponse, data)
        self.logger.debug(response)
        response.ResponseHeader.ServiceResult.check()
        return response.Parameters.Results

    async def delete_nodes(self, parameters: ua.DeleteNodesParameters) -> list[ua.StatusCode]:
        self.logger.info("delete_nodes")
        request = ua.DeleteNodesRequest()
        request.Parameters = parameters
        data = await self._send_request(request)
        response = struct_from_binary(ua.DeleteNodesResponse, data)
        self.logger.debug(response)
        response.ResponseHeader.ServiceResult.check()
        return response.Results

    # --- Method Service Set ---

    async def call(self, parameters: list[ua.CallMethodRequest]) -> list[ua.CallMethodResult]:
        request = ua.CallRequest()
        request.Parameters.MethodsToCall = parameters
        data = await self._send_request(request)
        response = struct_from_binary(ua.CallResponse, data)
        self.logger.debug(response)
        response.ResponseHeader.ServiceResult.check()
        return response.Results

    # --- Subscription Service Set ---

    async def create_subscription(
        self, parameters: ua.CreateSubscriptionParameters, callback: Callable[..., Any]
    ) -> ua.CreateSubscriptionResult:
        self.logger.debug("create_subscription")
        request = ua.CreateSubscriptionRequest()
        request.Parameters = parameters
        data = await self._send_request(request)
        response = struct_from_binary(ua.CreateSubscriptionResponse, data)
        response.ResponseHeader.ServiceResult.check()
        self._subscription_callbacks[response.Parameters.SubscriptionId] = callback
        self.logger.info("create_subscription success SubscriptionId %s", response.Parameters.SubscriptionId)
        self.ensure_publish_loop()
        return response.Parameters

    def ensure_publish_loop(self) -> None:
        if self._subscription_callbacks and (self._publish_task is None or self._publish_task.done()):
            self._publish_task = asyncio.create_task(self._publish_loop())

    async def update_subscription(self, parameters: ua.ModifySubscriptionParameters) -> ua.ModifySubscriptionResult:
        request = ua.ModifySubscriptionRequest()
        request.Parameters = parameters
        data = await self._send_request(request)
        response = struct_from_binary(ua.ModifySubscriptionResponse, data)
        response.ResponseHeader.ServiceResult.check()
        self.logger.info("update_subscription success SubscriptionId %s", parameters.SubscriptionId)
        return response.Parameters

    modify_subscription = update_subscription  # legacy support

    async def delete_subscriptions(self, subscription_ids: list[int]) -> list[ua.StatusCode]:
        self.logger.debug("delete_subscriptions %r", subscription_ids)
        ids = [int(sid) for sid in subscription_ids]
        request = ua.DeleteSubscriptionsRequest()
        request.Parameters.SubscriptionIds = ids
        data = await self._send_request(request)
        response = struct_from_binary(ua.DeleteSubscriptionsResponse, data)
        response.ResponseHeader.ServiceResult.check()
        # Only drop the local callback for ids the server confirmed deleted.
        # If the server reported a Bad status for an id, leave the registration
        # in place so the caller can decide what to do.
        for sid, status in zip(ids, response.Results):
            if status.is_good():
                self._subscription_callbacks.pop(sid, None)
            else:
                self.logger.warning("delete_subscriptions failed for %s: %s", sid, status)
        return response.Results

    async def transfer_subscriptions(self, parameters: ua.TransferSubscriptionsParameters) -> list[ua.TransferResult]:
        self.logger.info("transfer_subscriptions %s", list(parameters.SubscriptionIds))
        request = ua.TransferSubscriptionsRequest()
        request.Parameters = parameters
        data = await self._send_request(request)
        response = struct_from_binary(ua.TransferSubscriptionsResponse, data)
        response.ResponseHeader.ServiceResult.check()
        return response.Parameters.Results

    async def republish(self, subscription_id: int, retransmit_sequence_number: int) -> ua.NotificationMessage:
        self.logger.debug("republish sub=%s seq=%s", subscription_id, retransmit_sequence_number)
        request = ua.RepublishRequest()
        request.Parameters.SubscriptionId = subscription_id
        request.Parameters.RetransmitSequenceNumber = retransmit_sequence_number
        data = await self._send_request(request)
        response = struct_from_binary(ua.RepublishResponse, data)
        response.ResponseHeader.ServiceResult.check()
        return response.NotificationMessage

    async def inform_subscriptions(self, status: ua.StatusCode) -> None:
        """Inform all current subscriptions with a status code."""
        status_message = ua.StatusChangeNotification(Status=status)
        notification_message = ua.NotificationMessage(NotificationData=[status_message])
        for subid, callback in self._subscription_callbacks.items():
            try:
                parameters = ua.PublishResult(subid, NotificationMessage=notification_message)
                result = callback(parameters)
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                self.logger.exception("Exception while calling user callback")

    async def publish(self, acks: list[ua.SubscriptionAcknowledgement]) -> ua.PublishResponse:
        """Send a PublishRequest to the server."""
        self.logger.debug("publish %r", acks)
        request = ua.PublishRequest()
        request.Parameters.SubscriptionAcknowledgements = acks if acks else []
        data = await self._send_request(request, timeout=0)
        try:
            response = struct_from_binary(ua.PublishResponse, data)
        except Exception as ex:
            self.logger.exception("Error parsing notification from server")
            raise UaStructParsingError from ex
        return response

    async def _publish_loop(self) -> None:
        """
        Send PublishRequests in a loop and forward `PublishResult` to the matching subscription callback.
        """
        pending_acks: list[ua.SubscriptionAcknowledgement] = []
        while self._state not in (SessionState.CLOSING, SessionState.CLOSED):
            try:
                response = await self.publish(pending_acks)
                pending_acks = []
            except BadTimeout:
                pending_acks = []
                continue
            except BadNoSubscription:
                self.logger.info("BadNoSubscription received, ignoring because it's probably valid.")
                return
            except UaStructParsingError:
                pending_acks = []
                continue
            except asyncio.CancelledError:
                raise
            except Exception:
                self.logger.exception("Publish iteration crashed; retrying in 1s")
                pending_acks = []
                await asyncio.sleep(1.0)
                continue
            subscription_id = response.Parameters.SubscriptionId
            if not subscription_id:
                # Spec Part 4 - Section 5.13.5 "Publish": value 0 means no Subscriptions
                return
            callback = self._subscription_callbacks.get(subscription_id)
            if callback is None:
                self.logger.warning(
                    "Received data for unknown subscription %s active are %s",
                    subscription_id,
                    self._subscription_callbacks.keys(),
                )
            else:
                try:
                    result = callback(response.Parameters)
                    if asyncio.iscoroutine(result):
                        await result
                except Exception:
                    self.logger.exception("Exception while calling user callback")
            if response.Parameters.NotificationMessage.NotificationData:
                pending_acks.append(
                    ua.SubscriptionAcknowledgement(
                        SubscriptionId=subscription_id,
                        SequenceNumber=response.Parameters.NotificationMessage.SequenceNumber,
                    )
                )

    # --- MonitoredItem Service Set ---

    async def create_monitored_items(
        self, parameters: ua.CreateMonitoredItemsParameters
    ) -> list[ua.MonitoredItemCreateResult]:
        self.logger.info("create_monitored_items")
        request = ua.CreateMonitoredItemsRequest()
        request.Parameters = parameters
        data = await self._send_request(request)
        response = struct_from_binary(ua.CreateMonitoredItemsResponse, data)
        self.logger.debug(response)
        response.ResponseHeader.ServiceResult.check()
        return response.Results

    async def delete_monitored_items(self, parameters: ua.DeleteMonitoredItemsParameters) -> list[ua.StatusCode]:
        self.logger.info("delete_monitored_items")
        request = ua.DeleteMonitoredItemsRequest()
        request.Parameters = parameters
        data = await self._send_request(request)
        response = struct_from_binary(ua.DeleteMonitoredItemsResponse, data)
        self.logger.debug(response)
        response.ResponseHeader.ServiceResult.check()
        return response.Results

    async def modify_monitored_items(
        self, parameters: ua.ModifyMonitoredItemsParameters
    ) -> list[ua.MonitoredItemModifyResult]:
        self.logger.info("modify_monitored_items")
        request = ua.ModifyMonitoredItemsRequest()
        request.Parameters = parameters
        data = await self._send_request(request)
        response = struct_from_binary(ua.ModifyMonitoredItemsResponse, data)
        self.logger.debug(response)
        response.ResponseHeader.ServiceResult.check()
        return response.Results

    async def set_monitoring_mode(self, parameters: ua.SetMonitoringModeParameters) -> list[ua.uatypes.StatusCode]:
        self.logger.info("set_monitoring_mode")
        request = ua.SetMonitoringModeRequest()
        request.Parameters = parameters
        data = await self._send_request(request)
        response = struct_from_binary(ua.SetMonitoringModeResponse, data)
        self.logger.debug(response)
        response.ResponseHeader.ServiceResult.check()
        return response.Parameters.Results

    async def set_publishing_mode(self, parameters: ua.SetPublishingModeParameters) -> list[ua.uatypes.StatusCode]:
        self.logger.info("set_publishing_mode")
        request = ua.SetPublishingModeRequest()
        request.Parameters = parameters
        data = await self._send_request(request)
        response = struct_from_binary(ua.SetPublishingModeResponse, data)
        self.logger.debug(response)
        response.ResponseHeader.ServiceResult.check()
        return response.Parameters.Results
