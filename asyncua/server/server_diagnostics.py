"""
ServerDiagnostics: counter and gauge collection as defined in
OPC UA Part 5, sections 6.3.3 (ServerDiagnosticsType/EnabledFlag),
6.3.4 (SessionsDiagnosticsSummaryType), 12.9
(ServerDiagnosticsSummaryDataType), 12.11 (SessionDiagnosticsDataType),
12.12 (SessionSecurityDiagnosticsDataType) and 12.15
(SubscriptionDiagnosticsDataType).
"""

from __future__ import annotations

from dataclasses import fields
from enum import Enum
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from asyncua import ua

if TYPE_CHECKING:
    from .internal_session import InternalSession
    from .internal_subscription import InternalSubscription
    from .subscription_service import SubscriptionService


class SessionCloseReason(Enum):
    NORMAL = "normal"
    TIMEOUT = "timeout"
    ABORT = "abort"


_SECURITY_REJECTED_NAMES = frozenset(
    {
        "BadUserAccessDenied",
        "BadIdentityTokenInvalid",
        "BadIdentityTokenRejected",
        "BadUserSignatureInvalid",
        "BadApplicationSignatureInvalid",
        "BadSecurityPolicyRejected",
        "BadSecurityChecksFailed",
        "BadCertificateInvalid",
        "BadCertificateUntrusted",
        "BadCertificateTimeInvalid",
        "BadCertificateUriInvalid",
        "BadCertificateUseNotAllowed",
        "BadCertificateRevoked",
    }
)

_SESSION_SERVICE_REQUEST_IDS = frozenset(
    {
        ua.ObjectIds.CreateSessionRequest_Encoding_DefaultBinary,
        ua.ObjectIds.ActivateSessionRequest_Encoding_DefaultBinary,
    }
)

_TOTAL_REQUEST_FIELD = "TotalRequestCount"

_AUTH_MECHANISM_BY_TOKEN_KIND = {
    "UserName": ua.UserTokenType.UserName.name,
    "X509": ua.UserTokenType.Certificate.name,
    "Anonymous": ua.UserTokenType.Anonymous.name,
}

_WIRE_ENCODING = "UA Binary"


def _build_service_field_map() -> dict[int, str]:
    defaults = ua.SessionDiagnosticsDataType()
    mapping: dict[int, str] = {}
    for field in fields(ua.SessionDiagnosticsDataType):
        if not field.name.endswith("Count"):
            continue
        if not isinstance(getattr(defaults, field.name), ua.ServiceCounterDataType):
            continue
        request_typeid = getattr(ua.ObjectIds, f"{field.name[: -len('Count')]}Request_Encoding_DefaultBinary", None)
        if request_typeid is not None:
            mapping[request_typeid] = field.name
    return mapping


_SERVICE_FIELD_BY_TYPEID = _build_service_field_map()

_SUMMARY_FIELDS = (
    "ServerViewCount",
    "CurrentSessionCount",
    "CumulatedSessionCount",
    "SecurityRejectedSessionCount",
    "RejectedSessionCount",
    "SessionTimeoutCount",
    "SessionAbortCount",
    "CurrentSubscriptionCount",
    "CumulatedSubscriptionCount",
    "PublishingIntervalCount",
    "SecurityRejectedRequestsCount",
    "RejectedRequestsCount",
)


class ServerDiagnostics:
    """
    Collects the values of ServerDiagnosticsSummaryDataType (i=2275), its
    child variables (i=2276..2288, i=3705), the SessionDiagnosticsArray
    (i=3707), the SessionSecurityDiagnosticsArray (i=3708) and the
    SubscriptionDiagnosticsArray (i=2290) from a single source of truth.
    All methods are called from the server event loop; no locking is needed.
    """

    def __init__(self, subscription_service: SubscriptionService) -> None:
        self._subscription_service = subscription_service
        self._sessions: dict[ua.NodeId, InternalSession] = {}
        self.enabled: bool = False
        self._cumulated_session_count = 0
        self._security_rejected_session_count = 0
        self._rejected_session_count = 0
        self._session_timeout_count = 0
        self._session_abort_count = 0
        self._cumulated_subscription_count = 0
        self._security_rejected_requests_count = 0
        self._rejected_requests_count = 0

    def on_session_created(self, session: InternalSession) -> None:
        self._sessions[session.session_id] = session
        if self.enabled:
            self._cumulated_session_count += 1

    def on_session_closed(self, session: InternalSession, reason: SessionCloseReason, activated: bool) -> None:
        self._sessions.pop(session.session_id, None)
        if not self.enabled:
            return
        if reason is SessionCloseReason.TIMEOUT:
            self._session_timeout_count += 1
        elif reason is SessionCloseReason.ABORT and activated:
            self._session_abort_count += 1

    def get_session(self, session_id: ua.NodeId) -> InternalSession | None:
        return self._sessions.get(session_id)

    def on_request_rejected(self, code: ua.StatusCode, typeid: ua.NodeId) -> None:
        if not self.enabled:
            return
        self._rejected_requests_count += 1
        security = code.name in _SECURITY_REJECTED_NAMES
        if security:
            self._security_rejected_requests_count += 1
        if typeid.NamespaceIndex == 0 and typeid.Identifier in _SESSION_SERVICE_REQUEST_IDS:
            self._rejected_session_count += 1
            if security:
                self._security_rejected_session_count += 1

    def on_request_processed(
        self, session: InternalSession | None, typeid: ua.NodeId, code: ua.StatusCode | None
    ) -> None:
        if session is None or not self.enabled:
            return
        counters = session.service_counters
        total = counters.get(_TOTAL_REQUEST_FIELD)
        if total is None:
            total = counters[_TOTAL_REQUEST_FIELD] = ua.ServiceCounterDataType()
        total.TotalCount += 1
        if code is not None:
            total.ErrorCount += 1
            if code.name == "BadUserAccessDenied":
                session.unauthorized_request_count += 1
        if typeid.NamespaceIndex != 0 or not isinstance(typeid.Identifier, int):
            return
        field = _SERVICE_FIELD_BY_TYPEID.get(typeid.Identifier)
        if field is None:
            return
        counter = counters.get(field)
        if counter is None:
            counter = counters[field] = ua.ServiceCounterDataType()
        counter.TotalCount += 1
        if code is not None:
            counter.ErrorCount += 1

    def on_subscription_created(self) -> None:
        if self.enabled:
            self._cumulated_subscription_count += 1

    def on_enabled_flag_written(self, enabled: bool) -> None:
        if enabled:
            self.reset()
            self.enabled = True
        else:
            self.enabled = False

    def reset(self) -> None:
        self._cumulated_session_count = len(self._sessions)
        self._security_rejected_session_count = 0
        self._rejected_session_count = 0
        self._session_timeout_count = 0
        self._session_abort_count = 0
        self._cumulated_subscription_count = len(self._subscription_service.subscriptions)
        self._security_rejected_requests_count = 0
        self._rejected_requests_count = 0
        for session in self._sessions.values():
            session.diagnostics = ua.SessionDiagnosticsDataType()
            session.service_counters.clear()
            session.unauthorized_request_count = 0
        for sub in self._subscription_service.subscriptions.values():
            sub.reset_diagnostics_counters()

    def snapshot(self) -> ua.ServerDiagnosticsSummaryDataType:
        subscriptions = self._subscription_service.subscriptions
        intervals = {
            sub.data.RevisedPublishingInterval
            for sub in subscriptions.values()
            if sub.data.RevisedPublishingInterval > 0
        }
        summary = ua.ServerDiagnosticsSummaryDataType()
        summary.CurrentSessionCount = len(self._sessions)
        summary.CumulatedSessionCount = self._cumulated_session_count
        summary.SecurityRejectedSessionCount = self._security_rejected_session_count
        summary.RejectedSessionCount = self._rejected_session_count
        summary.SessionTimeoutCount = self._session_timeout_count
        summary.SessionAbortCount = self._session_abort_count
        summary.CurrentSubscriptionCount = len(subscriptions)
        summary.CumulatedSubscriptionCount = self._cumulated_subscription_count
        summary.PublishingIntervalCount = len(intervals)
        summary.SecurityRejectedRequestsCount = self._security_rejected_requests_count
        summary.RejectedRequestsCount = self._rejected_requests_count
        return summary

    def session_snapshot(
        self, session: InternalSession, subscriptions: list[InternalSubscription] | None = None
    ) -> ua.SessionDiagnosticsDataType:
        if hasattr(session, "diagnostics_snapshot"):
            entry = session.diagnostics_snapshot()
        else:
            entry = ua.SessionDiagnosticsDataType()
            entry.SessionId = session.session_id
            entry.SessionName = session.session_name
            entry.ClientDescription = session.client_description
            entry.ServerUri = session.server_uri
            entry.EndpointUrl = session.endpoint_url
            entry.LocaleIds = list(session.locale_ids)
            entry.ActualSessionTimeout = session.requested_session_timeout
            entry.MaxResponseMessageSize = session.max_response_message_size
            entry.ClientConnectionTime = session.connection_time
            entry.ClientLastContactTime = session.last_contact
            for field, counter in session.service_counters.items():
                setattr(entry, field, ua.ServiceCounterDataType(counter.TotalCount, counter.ErrorCount))
            entry.UnauthorizedRequestCount = session.unauthorized_request_count
        if subscriptions is None:
            subscriptions = [
                sub for sub in self._subscription_service.subscriptions.values() if sub.session_id == session.session_id
            ]
        entry.CurrentSubscriptionsCount = len(subscriptions)
        entry.CurrentMonitoredItemsCount = sum(sub.monitored_item_srv.monitored_items_count for sub in subscriptions)
        if session.channel_owner is not None:
            entry.CurrentPublishRequestsInQueue = len(getattr(session.channel_owner, "_publish_requests", ()))
        return entry

    def session_security_snapshot(self, session: InternalSession) -> ua.SessionSecurityDiagnosticsDataType:
        entry = ua.SessionSecurityDiagnosticsDataType()
        entry.SessionId = session.session_id
        entry.ClientUserIdOfSession = session.client_user_id_of_session
        entry.ClientUserIdHistory = list(session.client_user_id_history)
        if session.user_identity is not None:
            entry.AuthenticationMechanism = _AUTH_MECHANISM_BY_TOKEN_KIND.get(session.user_identity[0])
        entry.Encoding = _WIRE_ENCODING
        if session.endpoint_url:
            entry.TransportProtocol = urlparse(session.endpoint_url).scheme or None
        security = session.channel_security
        if security is not None:
            entry.SecurityMode = security.mode
            entry.SecurityPolicyUri = security.policy_uri
            entry.ClientCertificate = security.certificate
        return entry

    def _session_diagnostics_array(self) -> ua.Variant:
        subs_by_session: dict[ua.NodeId, list[InternalSubscription]] = {}
        for sub in self._subscription_service.subscriptions.values():
            subs_by_session.setdefault(sub.session_id, []).append(sub)
        entries = [
            self.session_snapshot(session, subs_by_session.get(session.session_id, []))
            for session in self._sessions.values()
        ]
        if not entries:
            return ua.Variant([], ua.VariantType.ExtensionObject, is_array=True)
        return ua.Variant.from_python(entries)

    def _session_security_diagnostics_array(self) -> ua.Variant:
        entries = [self.session_security_snapshot(session) for session in self._sessions.values()]
        if not entries:
            return ua.Variant([], ua.VariantType.ExtensionObject, is_array=True)
        return ua.Variant.from_python(entries)

    def _subscription_diagnostics_array(self) -> ua.Variant:
        entries = [sub.diagnostics_snapshot() for sub in self._subscription_service.subscriptions.values()]
        if not entries:
            return ua.Variant([], ua.VariantType.ExtensionObject, is_array=True)
        return ua.Variant.from_python(entries)

    def node_values(self, summary: ua.ServerDiagnosticsSummaryDataType) -> dict[ua.NodeId, ua.Variant]:
        values: dict[ua.NodeId, ua.Variant] = {
            ua.NodeId(ua.ObjectIds.Server_ServerDiagnostics_ServerDiagnosticsSummary): ua.Variant.from_python(summary)
        }
        for field in _SUMMARY_FIELDS:
            node_id = getattr(ua.ObjectIds, f"Server_ServerDiagnostics_ServerDiagnosticsSummary_{field}")
            values[ua.NodeId(node_id)] = ua.Variant(getattr(summary, field), ua.VariantType.UInt32)
        values[ua.NodeId(ua.ObjectIds.Server_ServerDiagnostics_SessionsDiagnosticsSummary_SessionDiagnosticsArray)] = (
            self._session_diagnostics_array()
        )
        values[
            ua.NodeId(ua.ObjectIds.Server_ServerDiagnostics_SessionsDiagnosticsSummary_SessionSecurityDiagnosticsArray)
        ] = self._session_security_diagnostics_array()
        values[ua.NodeId(ua.ObjectIds.Server_ServerDiagnostics_SubscriptionDiagnosticsArray)] = (
            self._subscription_diagnostics_array()
        )
        return values
