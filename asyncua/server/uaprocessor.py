import asyncio
import copy
import logging
import time
from collections import deque
from typing import Any, Literal

from cryptography.exceptions import InvalidSignature

from asyncua import ua

from ..common.connection import SecureConnection, TransportLimits
from ..common.utils import Buffer, ServiceError
from ..crypto import uacrypto
from ..crypto.permission_rules import User
from ..crypto.security_policies import SecurityPolicyFactory, SecurityPolicyNone
from ..ua.ua_binary import Primitives, nodeid_from_binary, struct_from_binary, struct_to_binary, uatcp_to_binary
from .internal_server import InternalServer, InternalSession
from .internal_session import ChannelSecurity
from .server_diagnostics import SessionCloseReason

_logger = logging.getLogger(__name__)

_SESSIONLESS_REQUESTS = frozenset(
    {
        ua.ObjectIds.CreateSessionRequest_Encoding_DefaultBinary,
        ua.ObjectIds.CloseSessionRequest_Encoding_DefaultBinary,
        ua.ObjectIds.ActivateSessionRequest_Encoding_DefaultBinary,
        ua.ObjectIds.FindServersRequest_Encoding_DefaultBinary,
        ua.ObjectIds.GetEndpointsRequest_Encoding_DefaultBinary,
        ua.ObjectIds.RegisterServerRequest_Encoding_DefaultBinary,
        ua.ObjectIds.RegisterServer2Request_Encoding_DefaultBinary,
    }
)

_DISCOVERY_REQUESTS = frozenset(
    {
        ua.ObjectIds.FindServersRequest_Encoding_DefaultBinary,
        ua.ObjectIds.GetEndpointsRequest_Encoding_DefaultBinary,
        ua.ObjectIds.CloseSecureChannelRequest_Encoding_DefaultBinary,
    }
)

MIN_HELLO_BUFFER_SIZE = 8192


class PublishRequestData:
    def __init__(
        self,
        requesthdr: ua.RequestHeader,
        seqhdr: ua.SequenceHeader,
        results: list[ua.StatusCode],
    ) -> None:
        self.requesthdr = requesthdr
        self.seqhdr = seqhdr
        self.results = results
        self.timestamp = time.monotonic()

    def has_timed_out(self, now: float) -> bool:
        return self.requesthdr.TimeoutHint != 0 and self.requesthdr.TimeoutHint / 1000 < now - self.timestamp


class UaProcessor:
    """
    Processor for OPC UA messages. Implements the OPC UA protocol for the server side.
    """

    def __init__(self, internal_server: InternalServer, transport: asyncio.Transport, limits: TransportLimits) -> None:
        self.iserver: InternalServer = internal_server
        self.name = transport.get_extra_info("peername")
        self.sockname = transport.get_extra_info("sockname")
        self.session: InternalSession | None = None
        self.session_last_activity: float | None = None
        self._transport = transport
        # deque for Publish Requests
        self._publish_requests: deque[PublishRequestData] = deque()
        # queue for publish results callbacks (using SubscriptionId)
        # rely on dict insertion order (therefore can't use set())
        self._publish_results_subs: dict[ua.IntegerId, Literal[True]] = {}
        self._limits = copy.deepcopy(limits)  # Copy limits because they get overriden
        self._discovery_policy = SecurityPolicyNone()
        self._connection = SecureConnection(self._discovery_policy, self._limits)
        self._closing: bool = False
        self._hello_received: bool = False
        self._session_watchdog_task: asyncio.Task[None] | None = None
        self._watchdog_interval: float = 1.0

    def set_policies(self, policies: list[SecurityPolicyFactory]) -> None:
        self._connection.set_policy_factories(policies)

    def send_response(
        self,
        requesthandle: int,
        seqhdr: ua.SequenceHeader,
        response: Any,
        msgtype: ua.MessageType = ua.MessageType.SecureMessage,
    ) -> None:
        response.ResponseHeader.RequestHandle = requesthandle
        data = self._connection.message_to_binary(
            struct_to_binary(response), message_type=msgtype, request_id=seqhdr.RequestId
        )
        if self.iserver.diagnostics.enabled and self.session is not None:
            if len(data) > self.session.max_response_message_size:
                self.session.max_response_message_size = len(data)
        self._transport.write(data)

    def open_secure_channel(
        self, algohdr: ua.AsymmetricAlgorithmHeader, seqhdr: ua.SequenceHeader, body: Buffer
    ) -> None:
        request = struct_from_binary(ua.OpenSecureChannelRequest, body)

        if not self._connection.is_open():
            # Only call select_policy if the channel isn't open. Otherwise
            # it will break the Secure channel renewal.
            self._connection.select_policy(
                algohdr.SecurityPolicyURI, algohdr.SenderCertificate, request.Parameters.SecurityMode
            )

        channel = self._connection.open(request.Parameters, self.iserver)
        # send response
        response = ua.OpenSecureChannelResponse()
        response.Parameters = channel
        self.send_response(request.RequestHeader.RequestHandle, seqhdr, response, ua.MessageType.SecureOpen)

    def _check_channel_allows(self, request_id: Any) -> None:
        on_unconfigured_policy = self._connection.security_policy is self._discovery_policy
        if on_unconfigured_policy and request_id not in _DISCOVERY_REQUESTS:
            _logger.warning("Rejected request %s on a SecureChannel that only allows discovery", request_id)
            raise ServiceError(ua.StatusCodes.BadSecurityPolicyRejected)

    def get_publish_request(self, subscription_id: ua.IntegerId) -> PublishRequestData | None:
        now = time.monotonic()
        while True:
            if not self._publish_requests:
                # only store one callback per subscription
                self._publish_results_subs[subscription_id] = True
                _logger.info(
                    "Server wants to send publish answer but no publish request is available,"
                    "enqueuing publish results callback, length of queue is %s",
                    len(self._publish_results_subs),
                )
                return None
            # We pop left from the Publish Request deque (FIFO)
            requestdata = self._publish_requests.popleft()
            if not requestdata.has_timed_out(now):
                # Continue and use `requestdata` only if there was no timeout
                break
            self._send_publish_request_timeout(requestdata)
        return requestdata

    def _evict_publish_request(self) -> None:
        # "When a Server receives a new Publish request that exceeds its
        # limit it shall de-queue the oldest Publish request and return a
        # response with the result set to Bad_TooManyPublishRequests."
        # A timed-out request gets BadTimeout instead and substitutes for
        # the oldest eviction, since reaping it also frees a slot.
        now = time.monotonic()
        for i, requestdata in enumerate(self._publish_requests):
            if requestdata.has_timed_out(now):
                del self._publish_requests[i]
                self._send_publish_request_timeout(requestdata)
                return
        if not self._publish_requests:
            return
        oldest = self._publish_requests.popleft()
        response = ua.ServiceFault()
        response.ResponseHeader.ServiceResult = ua.StatusCode(ua.StatusCodes.BadTooManyPublishRequests)
        self.send_response(oldest.requesthdr.RequestHandle, oldest.seqhdr, response)

    def _send_publish_request_timeout(self, requestdata: PublishRequestData) -> None:
        # "If the request timed out, a Bad_Timeout Service result is
        # sent and another Publish request is used."
        response = ua.ServiceFault()
        response.ResponseHeader.ServiceResult = ua.StatusCode(ua.StatusCodes.BadTimeout)
        self.send_response(requestdata.requesthdr.RequestHandle, requestdata.seqhdr, response)

    def _answer_publish_requests(self, status_code: int) -> None:
        while self._publish_requests:
            requestdata = self._publish_requests.popleft()
            response = ua.ServiceFault()
            response.ResponseHeader.ServiceResult = ua.StatusCode(status_code)
            self.send_response(requestdata.requesthdr.RequestHandle, requestdata.seqhdr, response)

    async def forward_publish_response(self, result: ua.PublishResult, requestdata: PublishRequestData) -> None:
        """
        Try to send a `PublishResponse` with the given `PublishResult`.
        """
        # _logger.info("forward publish response %s", result)
        response = ua.PublishResponse()
        response.Parameters = result
        result.Results = requestdata.results
        self.send_response(requestdata.requesthdr.RequestHandle, requestdata.seqhdr, response)

    async def process(self, header: ua.Header, body: Buffer) -> bool:
        try:
            msg = self._connection.receive_from_header_and_body(header, body)
        except ua.uaerrors.BadRequestTooLarge as e:
            _logger.warning("Received request that exceed the transport limits")
            err = ua.ErrorMessage(ua.StatusCode(e.code), str(e))
            data = uatcp_to_binary(ua.MessageType.Error, err)
            self._transport.write(data)
            return False
        except ua.uaerrors.BadUserAccessDenied:
            _logger.warning("Unauthenticated user attempted to connect")
            return False
        if isinstance(msg, ua.Message):
            if header.MessageType == ua.MessageType.SecureOpen:
                security_header = msg.SecurityHeader()
                if not isinstance(security_header, ua.AsymmetricAlgorithmHeader):
                    raise ServiceError(ua.StatusCodes.BadTcpMessageTypeInvalid)
                self.open_secure_channel(security_header, msg.SequenceHeader(), msg.body())
            elif header.MessageType == ua.MessageType.SecureClose:
                self._connection.close()
                return False
            elif header.MessageType == ua.MessageType.SecureMessage:
                return await self.process_message(msg.SequenceHeader(), msg.body())
        elif isinstance(msg, ua.Hello):
            if self._hello_received:
                _logger.warning("Received a repeated Hello message from %s", self.name)
                err = ua.ErrorMessage(
                    ua.StatusCode(ua.StatusCodes.BadTcpMessageTypeInvalid), "Hello was already received"
                )
                self._transport.write(uatcp_to_binary(ua.MessageType.Error, err))
                return False
            if min(msg.ReceiveBufferSize, msg.SendBufferSize) < MIN_HELLO_BUFFER_SIZE:
                _logger.warning(
                    "Received a Hello message from %s with buffer sizes %s/%s below the minimum",
                    self.name,
                    msg.ReceiveBufferSize,
                    msg.SendBufferSize,
                )
                err = ua.ErrorMessage(
                    ua.StatusCode(ua.StatusCodes.BadTcpInternalError),
                    f"Hello buffer sizes are below {MIN_HELLO_BUFFER_SIZE} bytes",
                )
                self._transport.write(uatcp_to_binary(ua.MessageType.Error, err))
                return False
            self._hello_received = True
            ack = self._limits.create_acknowledge_and_set_limits(msg)
            data = uatcp_to_binary(ua.MessageType.Acknowledge, ack)
            self._transport.write(data)
        elif isinstance(msg, ua.ErrorMessage):
            _logger.warning("Received an error message type")
        elif msg is None:
            pass  # msg is a ChunkType.Intermediate of an ua.MessageType.SecureMessage
        else:
            _logger.warning("Unsupported message type: %s", header.MessageType)
            raise ServiceError(ua.StatusCodes.BadTcpMessageTypeInvalid)
        return True

    async def process_message(self, seqhdr: ua.SequenceHeader, body: Buffer) -> bool:
        """
        Process incoming messages.
        """
        typeid = nodeid_from_binary(body)
        requesthdr = struct_from_binary(ua.RequestHeader, body)
        _logger.debug("process_message %r %r", typeid, requesthdr)
        try:
            result = await self._process_message(typeid, requesthdr, seqhdr, body)
        except ua.uaerrors.BadUserAccessDenied:
            user: User | str
            if self.session:
                user = self.session.user
            else:
                user = "Someone"
            _logger.warning("%s attempted to do something they are not permitted to do", user)
            code = ua.StatusCode(ua.StatusCodes.BadUserAccessDenied)
            self.iserver.diagnostics.on_request_rejected(code, typeid)
            self.iserver.diagnostics.on_request_processed(self.session, typeid, code)
            response = ua.ServiceFault()
            response.ResponseHeader.ServiceResult = code
            self.send_response(requesthdr.RequestHandle, seqhdr, response)
            return True
        except (ServiceError, ua.UaStatusCodeError) as e:
            status = ua.StatusCode(e.code)
            self.iserver.diagnostics.on_request_rejected(status, typeid)
            self.iserver.diagnostics.on_request_processed(self.session, typeid, status)
            response = ua.ServiceFault()
            response.ResponseHeader.ServiceResult = status
            _logger.error("sending service fault response: %s (%s)", status.doc, status.name)
            self.send_response(requesthdr.RequestHandle, seqhdr, response)
            return True
        except Exception as e:
            _logger.exception("Error while processing message")
            classification = (
                ua.StatusCodes.BadUserSignatureInvalid
                if isinstance(e, InvalidSignature)
                else ua.StatusCodes.BadInternalError
            )
            code = ua.StatusCode(classification)
            self.iserver.diagnostics.on_request_rejected(code, typeid)
            self.iserver.diagnostics.on_request_processed(self.session, typeid, code)
            response = ua.ServiceFault()
            response.ResponseHeader.ServiceResult = ua.StatusCode(ua.StatusCodes.BadInternalError)
            self.send_response(requesthdr.RequestHandle, seqhdr, response)
            return True
        self.iserver.diagnostics.on_request_processed(self.session, typeid, None)
        return result

    async def _process_message(
        self, typeid: ua.NodeId, requesthdr: ua.RequestHeader, seqhdr: ua.SequenceHeader, body: Buffer
    ) -> bool:
        request_id = typeid.Identifier if typeid.NamespaceIndex == 0 else None
        self._check_channel_allows(request_id)
        if request_id in _SESSIONLESS_REQUESTS:
            # The connection is first created without a user being attached, and then during activation the
            user = None
        elif self.session is None:
            _logger.warning("Received a request of type %d without an existing session", typeid.Identifier)
            raise ua.uaerrors.BadUserAccessDenied
        else:
            self._check_session_binding(requesthdr)
            user = self.session.user
            if self._connection.security_policy.permissions is not None:
                if not self._connection.security_policy.permissions.check_validity(user, typeid, body):
                    raise ua.uaerrors.BadUserAccessDenied

        self.session_last_activity = time.monotonic()
        if self.session is not None:
            self.session.touch()

        if request_id == ua.ObjectIds.CreateSessionRequest_Encoding_DefaultBinary:
            _logger.info("Create session request (%s)", user)
            params = struct_from_binary(ua.CreateSessionParameters, body)
            self._check_client_certificate(params.ClientCertificate)
            # create the session on server
            self.session = self.iserver.create_session(self.name, external=True)
            self.session.channel_security = self._channel_security()
            self.session.channel_owner = self
            # get a session creation result to send back
            sessiondata = await self.session.create_session(params, sockname=self.sockname)
            self._closing = False
            self._session_watchdog_task = asyncio.create_task(self._session_watchdog_loop(self.session.session_timeout))
            response = ua.CreateSessionResponse()
            response.Parameters = sessiondata
            if self._connection.security_policy.host_certificate:
                response.Parameters.ServerCertificate = self._connection.security_policy.host_certificate
            data = b""
            if self._connection.security_policy.peer_certificate is not None:
                data += self._connection.security_policy.peer_certificate
            if params.ClientNonce is not None:
                data += params.ClientNonce
            response.Parameters.ServerSignature.Signature = (
                self._connection.security_policy.asymmetric_cryptography.signature(data)
            )
            response.Parameters.ServerSignature.Algorithm = self._connection.security_policy.AsymmetricSignatureURI
            # _logger.info("sending create session response")
            self.send_response(requesthdr.RequestHandle, seqhdr, response)

        elif request_id == ua.ObjectIds.CloseSessionRequest_Encoding_DefaultBinary:
            _logger.info("Close session request (%s)", user)
            if self.session:
                self._check_session_binding(requesthdr)
                deletesubs = Primitives.Boolean.unpack(body)
                self._closing = True
                self._answer_publish_requests(ua.StatusCodes.BadSessionClosed)
                await self.session.close_session(deletesubs)
            else:
                _logger.info("Request to close non-existing session (%s)", user)

            close_session_response = ua.CloseSessionResponse()
            _logger.info("sending close session response (%s)", user)
            self.send_response(requesthdr.RequestHandle, seqhdr, close_session_response)

        elif request_id == ua.ObjectIds.ActivateSessionRequest_Encoding_DefaultBinary:
            _logger.info("Activate session request (%s)", user)
            activate_session_params = struct_from_binary(ua.ActivateSessionParameters, body)
            session = self._session_to_activate(requesthdr)
            moving = session.channel_owner is not self
            if moving:
                self._check_session_move(session)
            self._verify_client_signature(session, activate_session_params)
            activate_session_result = await session.activate_session(
                activate_session_params,
                self._signed_peer_certificate(),
                require_same_user=moving,
                security_mode=self._connection.security_policy.Mode,
            )
            if self.session is not session:
                self._attach_session(session)
            activate_session_response = ua.ActivateSessionResponse()
            activate_session_response.Parameters = activate_session_result
            # _logger.info("sending read response")
            self.send_response(requesthdr.RequestHandle, seqhdr, activate_session_response)
        elif request_id == ua.ObjectIds.GetEndpointsRequest_Encoding_DefaultBinary:
            _logger.info("get endpoints request (%s)", user)
            get_endpoints_params = struct_from_binary(ua.GetEndpointsParameters, body)
            endpoints = await self.iserver.get_endpoints(get_endpoints_params, sockname=self.sockname)
            get_endpoints_response = ua.GetEndpointsResponse()
            get_endpoints_response.Endpoints = endpoints
            # _logger.info("sending get endpoints response")
            self.send_response(requesthdr.RequestHandle, seqhdr, get_endpoints_response)

        elif request_id == ua.ObjectIds.FindServersRequest_Encoding_DefaultBinary:
            _logger.info("find servers request (%s)", user)
            find_servers_params = struct_from_binary(ua.FindServersParameters, body)
            servers = self.iserver.find_servers(find_servers_params, sockname=self.sockname)
            find_servers_response = ua.FindServersResponse()
            find_servers_response.Servers = servers
            # _logger.info("sending find servers response")
            self.send_response(requesthdr.RequestHandle, seqhdr, find_servers_response)

        elif request_id == ua.ObjectIds.RegisterServerRequest_Encoding_DefaultBinary:
            _logger.info("register server request %s", user)
            serv = struct_from_binary(ua.RegisteredServer, body)
            self.iserver.register_server(serv)
            register_server_response = ua.RegisterServerResponse()
            # _logger.info("sending register server response")
            self.send_response(requesthdr.RequestHandle, seqhdr, register_server_response)

        elif request_id == ua.ObjectIds.RegisterServer2Request_Encoding_DefaultBinary:
            _logger.info("register server 2 request %s", user)
            register_server2_params = struct_from_binary(ua.RegisterServer2Parameters, body)
            register_server2_results = self.iserver.register_server2(register_server2_params)
            register_server2_response = ua.RegisterServer2Response()
            register_server2_response.ConfigurationResults = register_server2_results
            # _logger.info("sending register server 2 response")
            self.send_response(requesthdr.RequestHandle, seqhdr, register_server2_response)
        elif request_id == ua.ObjectIds.CloseSecureChannelRequest_Encoding_DefaultBinary:
            _logger.info("close secure channel request (%s)", user)
            self._connection.close()
            close_secure_channel_response = ua.CloseSecureChannelResponse()
            self.send_response(requesthdr.RequestHandle, seqhdr, close_secure_channel_response)
            return False
        else:
            # All services that require an active session
            if not self.session:
                _logger.info("Request service that need a session (%s)", user)
                raise ServiceError(ua.StatusCodes.BadSessionIdInvalid)
            if not self.session.is_activated():
                _logger.info("Request service that needs a activated session (%s)", user)
                raise ServiceError(ua.StatusCodes.BadSessionNotActivated)

            if request_id == ua.ObjectIds.ReadRequest_Encoding_DefaultBinary:
                _logger.info("Read request (%s)", user)
                read_params = struct_from_binary(ua.ReadParameters, body)
                read_results = await self.session.read(read_params)
                read_response = ua.ReadResponse()
                read_response.Results = read_results
                # _logger.info("sending read response")
                self.send_response(requesthdr.RequestHandle, seqhdr, read_response)

            elif request_id == ua.ObjectIds.WriteRequest_Encoding_DefaultBinary:
                _logger.info("Write request (%s)", user)
                write_params = struct_from_binary(ua.WriteParameters, body)
                write_results = await self.session.write(write_params)
                write_response = ua.WriteResponse()
                write_response.Results = write_results
                # _logger.info("sending write response")
                self.send_response(requesthdr.RequestHandle, seqhdr, write_response)

            elif request_id == ua.ObjectIds.BrowseRequest_Encoding_DefaultBinary:
                _logger.info("Browse request (%s)", user)
                browse_params = struct_from_binary(ua.BrowseParameters, body)
                browse_results = await self.session.browse(browse_params)
                browse_response = ua.BrowseResponse()
                browse_response.Results = browse_results
                # _logger.info("sending browse response")
                self.send_response(requesthdr.RequestHandle, seqhdr, browse_response)

            elif request_id == ua.ObjectIds.BrowseNextRequest_Encoding_DefaultBinary:
                _logger.info("Browse next request (%s)", user)
                browse_next_params = struct_from_binary(ua.BrowseNextParameters, body)
                browse_next_results = await self.session.browse_next(browse_next_params)
                browse_next_response = ua.BrowseNextResponse()
                browse_next_response.Parameters.Results = browse_next_results
                self.send_response(requesthdr.RequestHandle, seqhdr, browse_next_response)

            elif request_id == ua.ObjectIds.TranslateBrowsePathsToNodeIdsRequest_Encoding_DefaultBinary:
                _logger.info("translate browsepaths to nodeids request (%s)", user)
                translate_params = struct_from_binary(ua.TranslateBrowsePathsToNodeIdsParameters, body)
                paths = await self.session.translate_browsepaths_to_nodeids(translate_params.BrowsePaths)
                translate_response = ua.TranslateBrowsePathsToNodeIdsResponse()
                translate_response.Results = paths
                # _logger.info("sending translate browsepaths to nodeids response")
                self.send_response(requesthdr.RequestHandle, seqhdr, translate_response)

            elif request_id == ua.ObjectIds.AddNodesRequest_Encoding_DefaultBinary:
                _logger.info("add nodes request (%s)", user)
                add_nodes_params = struct_from_binary(ua.AddNodesParameters, body)
                add_nodes_results = await self.session.add_nodes(add_nodes_params.NodesToAdd)
                add_nodes_response = ua.AddNodesResponse()
                add_nodes_response.Results = add_nodes_results
                # _logger.info("sending add node response")
                self.send_response(requesthdr.RequestHandle, seqhdr, add_nodes_response)

            elif request_id == ua.ObjectIds.DeleteNodesRequest_Encoding_DefaultBinary:
                _logger.info("delete nodes request (%s)", user)
                delete_nodes_params = struct_from_binary(ua.DeleteNodesParameters, body)
                delete_nodes_results = await self.session.delete_nodes(delete_nodes_params)
                delete_nodes_response = ua.DeleteNodesResponse()
                delete_nodes_response.Results = delete_nodes_results
                # _logger.info("sending delete node response")
                self.send_response(requesthdr.RequestHandle, seqhdr, delete_nodes_response)

            elif request_id == ua.ObjectIds.AddReferencesRequest_Encoding_DefaultBinary:
                _logger.info("add references request (%s)", user)
                add_references_params = struct_from_binary(ua.AddReferencesParameters, body)
                add_references_results = await self.session.add_references(add_references_params.ReferencesToAdd)
                add_references_response = ua.AddReferencesResponse()
                add_references_response.Results = add_references_results
                # _logger.info("sending add references response")
                self.send_response(requesthdr.RequestHandle, seqhdr, add_references_response)

            elif request_id == ua.ObjectIds.DeleteReferencesRequest_Encoding_DefaultBinary:
                _logger.info("delete references request (%s)", user)
                delete_references_params = struct_from_binary(ua.DeleteReferencesParameters, body)
                delete_references_results = await self.session.delete_references(
                    delete_references_params.ReferencesToDelete
                )
                delete_references_response = ua.DeleteReferencesResponse()
                delete_references_response.Parameters.Results = delete_references_results
                # _logger.info("sending delete references response")
                self.send_response(requesthdr.RequestHandle, seqhdr, delete_references_response)

            elif request_id == ua.ObjectIds.CreateSubscriptionRequest_Encoding_DefaultBinary:
                _logger.info("create subscription request (%s)", user)
                create_subscription_params = struct_from_binary(ua.CreateSubscriptionParameters, body)
                create_subscription_result = await self.session.create_subscription(
                    create_subscription_params, self.forward_publish_response, request_callback=self.get_publish_request
                )
                create_subscription_response = ua.CreateSubscriptionResponse()
                create_subscription_response.Parameters = create_subscription_result
                # _logger.info("sending create subscription response")
                self.send_response(requesthdr.RequestHandle, seqhdr, create_subscription_response)

            elif request_id == ua.ObjectIds.ModifySubscriptionRequest_Encoding_DefaultBinary:
                _logger.info("modify subscription request")
                modify_subscription_params = struct_from_binary(ua.ModifySubscriptionParameters, body)

                modify_subscription_result = self.session.modify_subscription(modify_subscription_params)

                modify_subscription_response = ua.ModifySubscriptionResponse()
                modify_subscription_response.Parameters = modify_subscription_result

                # _logger.info("sending modify subscription response")
                self.send_response(requesthdr.RequestHandle, seqhdr, modify_subscription_response)

            elif request_id == ua.ObjectIds.DeleteSubscriptionsRequest_Encoding_DefaultBinary:
                _logger.info("delete subscriptions request (%s)", user)
                delete_subscriptions_params = struct_from_binary(ua.DeleteSubscriptionsParameters, body)
                delete_subscriptions_results = await self.session.delete_subscriptions(
                    delete_subscriptions_params.SubscriptionIds
                )
                if not self.session.subscription_service.has_subscriptions(self.session.session_id):
                    self._answer_publish_requests(ua.StatusCodes.BadNoSubscription)
                delete_subscriptions_response = ua.DeleteSubscriptionsResponse()
                delete_subscriptions_response.Results = delete_subscriptions_results
                # _logger.info("sending delete subscription response")
                self.send_response(requesthdr.RequestHandle, seqhdr, delete_subscriptions_response)

            elif request_id == ua.ObjectIds.CreateMonitoredItemsRequest_Encoding_DefaultBinary:
                _logger.info("create monitored items request (%s)", user)
                create_monitored_items_params = struct_from_binary(ua.CreateMonitoredItemsParameters, body)
                create_monitored_items_results = await self.session.create_monitored_items(
                    create_monitored_items_params
                )
                create_monitored_items_response = ua.CreateMonitoredItemsResponse()
                create_monitored_items_response.Results = create_monitored_items_results
                # _logger.info("sending create monitored items response")
                self.send_response(requesthdr.RequestHandle, seqhdr, create_monitored_items_response)

            elif request_id == ua.ObjectIds.ModifyMonitoredItemsRequest_Encoding_DefaultBinary:
                _logger.info("modify monitored items request (%s)", user)
                modify_monitored_items_params = struct_from_binary(ua.ModifyMonitoredItemsParameters, body)
                modify_monitored_items_results = await self.session.modify_monitored_items(
                    modify_monitored_items_params
                )
                modify_monitored_items_response = ua.ModifyMonitoredItemsResponse()
                modify_monitored_items_response.Results = modify_monitored_items_results
                # _logger.info("sending modify monitored items response")
                self.send_response(requesthdr.RequestHandle, seqhdr, modify_monitored_items_response)

            elif request_id == ua.ObjectIds.DeleteMonitoredItemsRequest_Encoding_DefaultBinary:
                _logger.info("delete monitored items request (%s)", user)
                delete_monitored_items_params = struct_from_binary(ua.DeleteMonitoredItemsParameters, body)
                delete_monitored_items_results = await self.session.delete_monitored_items(
                    delete_monitored_items_params
                )
                delete_monitored_items_response = ua.DeleteMonitoredItemsResponse()
                delete_monitored_items_response.Results = delete_monitored_items_results
                # _logger.info("sending delete monitored items response")
                self.send_response(requesthdr.RequestHandle, seqhdr, delete_monitored_items_response)

            elif request_id == ua.ObjectIds.HistoryReadRequest_Encoding_DefaultBinary:
                _logger.info("history read request (%s)", user)
                history_read_params = struct_from_binary(ua.HistoryReadParameters, body)
                history_read_results = await self.session.history_read(history_read_params)
                history_read_response = ua.HistoryReadResponse()
                history_read_response.Results = history_read_results
                # _logger.info("sending history read response")
                self.send_response(requesthdr.RequestHandle, seqhdr, history_read_response)

            elif request_id == ua.ObjectIds.RegisterNodesRequest_Encoding_DefaultBinary:
                _logger.info("register nodes request (%s)", user)
                register_nodes_params = struct_from_binary(ua.RegisterNodesParameters, body)
                _logger.info("Node registration not implemented")
                register_nodes_response = ua.RegisterNodesResponse()
                register_nodes_response.Parameters.RegisteredNodeIds = register_nodes_params.NodesToRegister
                # _logger.info("sending register nodes response")
                self.send_response(requesthdr.RequestHandle, seqhdr, register_nodes_response)

            elif request_id == ua.ObjectIds.UnregisterNodesRequest_Encoding_DefaultBinary:
                _logger.info("unregister nodes request (%s)", user)
                struct_from_binary(ua.UnregisterNodesParameters, body)
                unregister_nodes_response = ua.UnregisterNodesResponse()
                # _logger.info("sending unregister nodes response")
                self.send_response(requesthdr.RequestHandle, seqhdr, unregister_nodes_response)

            elif request_id == ua.ObjectIds.PublishRequest_Encoding_DefaultBinary:
                _logger.debug("publish request (%s)", user)
                if not self.session:
                    return False
                publish_params = struct_from_binary(ua.PublishParameters, body)
                subscriptions, ack_results = self.session.publish(publish_params.SubscriptionAcknowledgements)
                requestdata = PublishRequestData(requesthdr=requesthdr, seqhdr=seqhdr, results=ack_results)
                # If there is an enqueued publish results callback, try to call it immediately
                while self._publish_results_subs:
                    subscription_id = next(iter(self._publish_results_subs))
                    self._publish_results_subs.pop(subscription_id)
                    subscription = self.session.subscription_service.subscriptions.get(subscription_id)
                    if subscription is None or subscription.session_id != self.session.session_id:
                        # subscription is no longer active
                        continue
                    if await subscription.publish_results(requestdata):
                        # publish request has been consumed
                        break
                else:
                    if len(self._publish_requests) >= self.publish_request_limit(subscriptions):
                        self._evict_publish_request()
                    # Store the Publish Request (will be used to send publish answers from server)
                    self._publish_requests.append(requestdata)

            elif request_id == ua.ObjectIds.RepublishRequest_Encoding_DefaultBinary:
                _logger.info("re-publish request (%s)", user)
                republish_params = struct_from_binary(ua.RepublishParameters, body)
                msg = self.session.republish(republish_params)
                republish_response = ua.RepublishResponse()
                republish_response.NotificationMessage = msg
                self.send_response(requesthdr.RequestHandle, seqhdr, republish_response)

            elif request_id == ua.ObjectIds.TransferSubscriptionsRequest_Encoding_DefaultBinary:
                _logger.info("transfer subscriptions request (%s)", user)
                transfer_subscriptions_params = struct_from_binary(ua.TransferSubscriptionsParameters, body)
                transfer_subscriptions_results = await self.session.transfer_subscriptions(
                    transfer_subscriptions_params,
                    self.forward_publish_response,
                    request_callback=self.get_publish_request,
                )
                transfer_subscriptions_response = ua.TransferSubscriptionsResponse()
                transfer_subscriptions_response.Parameters.Results = transfer_subscriptions_results
                self.send_response(requesthdr.RequestHandle, seqhdr, transfer_subscriptions_response)

            elif request_id == ua.ObjectIds.CallRequest_Encoding_DefaultBinary:
                _logger.info("call request (%s)", user)
                call_params = struct_from_binary(ua.CallParameters, body)
                call_results = await self.session.call(call_params.MethodsToCall)
                call_response = ua.CallResponse()
                call_response.Results = call_results
                self.send_response(requesthdr.RequestHandle, seqhdr, call_response)

            elif request_id == ua.ObjectIds.SetMonitoringModeRequest_Encoding_DefaultBinary:
                _logger.info("set monitoring mode request (%s)", user)
                set_monitoring_mode_params = struct_from_binary(ua.SetMonitoringModeParameters, body)
                set_monitoring_mode_results = await self.session.set_monitoring_mode(set_monitoring_mode_params)
                set_monitoring_mode_response = ua.SetMonitoringModeResponse()
                set_monitoring_mode_response.Parameters.Results = set_monitoring_mode_results
                _logger.info("sending set monitoring mode response")
                self.send_response(requesthdr.RequestHandle, seqhdr, set_monitoring_mode_response)

            elif request_id == ua.ObjectIds.SetPublishingModeRequest_Encoding_DefaultBinary:
                _logger.info("set publishing mode request (%s)", user)
                set_publishing_mode_params = struct_from_binary(ua.SetPublishingModeParameters, body)
                set_publishing_mode_results = await self.session.set_publishing_mode(set_publishing_mode_params)
                set_publishing_mode_response = ua.SetPublishingModeResponse()
                set_publishing_mode_response.Parameters.Results = set_publishing_mode_results
                _logger.info("sending set publishing mode response")
                self.send_response(requesthdr.RequestHandle, seqhdr, set_publishing_mode_response)

            else:
                _logger.warning("Unknown message received %s (%s)", typeid, user)
                raise ServiceError(ua.StatusCodes.BadServiceUnsupported)

        return True

    def _channel_security(self) -> ChannelSecurity:
        policy = self._connection.security_policy
        return ChannelSecurity(self._signed_peer_certificate(), policy.URI, policy.Mode)

    def _signed_peer_certificate(self) -> bytes | None:
        policy = self._connection.security_policy
        if policy.Mode == ua.MessageSecurityMode.None_:
            return None
        return policy.peer_certificate

    def _check_client_certificate(self, client_certificate: bytes | None) -> None:
        policy = self._connection.security_policy
        if policy.Mode == ua.MessageSecurityMode.None_:
            return
        try:
            certificate = uacrypto.x509_from_der(client_certificate)
        except ValueError:
            raise ServiceError(ua.StatusCodes.BadCertificateInvalid)
        if certificate is None or uacrypto.der_from_x509(certificate) != policy.peer_certificate:
            _logger.warning("CreateSession certificate does not match the SecureChannel certificate")
            raise ServiceError(ua.StatusCodes.BadSecurityChecksFailed)

    def _check_session_binding(self, requesthdr: ua.RequestHeader) -> None:
        if self.session is None or requesthdr.AuthenticationToken != self.session.auth_token:
            raise ServiceError(ua.StatusCodes.BadSessionIdInvalid)
        if self.session.channel_owner is not self:
            raise ServiceError(ua.StatusCodes.BadSecureChannelIdInvalid)

    def _session_to_activate(self, requesthdr: ua.RequestHeader) -> InternalSession:
        session = self.iserver.lookup_external_session(requesthdr.AuthenticationToken)
        if session is None:
            _logger.info("request to activate non-existing session")
            raise ServiceError(ua.StatusCodes.BadSessionIdInvalid)
        return session

    def _check_session_move(self, session: InternalSession) -> None:
        if not session.is_activated() or session.channel_security != self._channel_security():
            _logger.warning("Rejected moving session %s to a SecureChannel with different security", session.name)
            raise ServiceError(ua.StatusCodes.BadSecurityChecksFailed)

    def _verify_client_signature(self, session: InternalSession, params: ua.ActivateSessionParameters) -> None:
        policy = self._connection.security_policy
        data = session.nonce if policy.host_certificate is None else policy.host_certificate + session.nonce
        try:
            policy.asymmetric_cryptography.verify(data, params.ClientSignature.Signature or b"")
        except (InvalidSignature, uacrypto.InvalidSignature):
            raise ServiceError(ua.StatusCodes.BadApplicationSignatureInvalid)

    def _attach_session(self, session: InternalSession) -> None:
        self.session = session
        session.channel_owner = self
        self._closing = False
        if self._session_watchdog_task is None or self._session_watchdog_task.done():
            self._session_watchdog_task = asyncio.create_task(self._session_watchdog_loop(session.session_timeout))
        for sub in self.iserver.subscription_service.subscriptions.values():
            if sub.session_id == session.session_id:
                sub.pub_result_callback = self.forward_publish_response
                sub.pub_request_callback = self.get_publish_request

    def publish_request_limit(self, subscription_count: int) -> int:
        # "A Server should limit the number of active Publish
        # requests to avoid an infinite number since it is
        # expected that the Publish requests are queued in the
        # Server. But a Server shall accept more queued Publish
        # requests than created Subscriptions."
        # TODO Make the limit configurable
        return subscription_count + 10

    async def close(self, reason: SessionCloseReason = SessionCloseReason.ABORT) -> None:
        """
        Drop the per-processor watchdog when the client connection is lost.

        Spec Part 4 §6.7: an activated external session with live Subscriptions
        must outlive its TCP connection so the client can transfer/reactivate
        them on a new SecureChannel. The session is reachable via the iserver
        registry by AuthenticationToken; its own InternalSession._timeout_loop
        will close it after session_timeout of inactivity.

        Sessions with no Subscriptions, internal sessions, and not-yet-activated
        sessions still close immediately on transport loss.
        """
        _logger.info("Cleanup client connection: %s", self.name)
        self._closing = True
        try:
            if self._session_watchdog_task and self._session_watchdog_task is not asyncio.current_task():
                self._session_watchdog_task.cancel()
                try:
                    await self._session_watchdog_task
                except (asyncio.CancelledError, Exception):
                    pass
        finally:
            if self.session and self._should_close_session_on_transport_loss():
                await self.session.close_session(True, reason)

    def _should_close_session_on_transport_loss(self) -> bool:
        if self.session is None or self.session.channel_owner is not self:
            return False
        if not self.session.external or not self.session.is_activated():
            return True
        has_subs = any(
            sub.session_id == self.session.session_id
            for sub in self.iserver.subscription_service.subscriptions.values()
        )
        return not has_subs

    async def _session_watchdog_loop(self, session_timeout: float) -> None:
        """
        Checks if the session is alive
        """
        timeout = min(session_timeout / 2, self._watchdog_interval)
        while not self._closing:
            await asyncio.sleep(timeout)
            if self.session_last_activity is None:
                continue
            if time.monotonic() - self.session_last_activity > session_timeout:
                _logger.warning("Session timed out after %ss of inactivity", session_timeout)
                await self.close(SessionCloseReason.TIMEOUT)
