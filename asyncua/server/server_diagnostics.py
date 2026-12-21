"""
ServerDiagnostics: counter and gauge collection as defined in
OPC UA Part 5, sections 6.3.3 (ServerDiagnosticsType/EnabledFlag) and 12.9
(ServerDiagnosticsSummaryDataType).
"""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING

from asyncua import ua

if TYPE_CHECKING:
    from .internal_session import InternalSession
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
    Collects the values of ServerDiagnosticsSummaryDataType (i=2275) and its
    child variables (i=2276..2288, i=3705) from a single source of truth.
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

    def node_values(self, summary: ua.ServerDiagnosticsSummaryDataType) -> dict[ua.NodeId, ua.Variant]:
        values: dict[ua.NodeId, ua.Variant] = {
            ua.NodeId(ua.ObjectIds.Server_ServerDiagnostics_ServerDiagnosticsSummary): ua.Variant.from_python(summary)
        }
        for field in _SUMMARY_FIELDS:
            node_id = getattr(ua.ObjectIds, f"Server_ServerDiagnostics_ServerDiagnosticsSummary_{field}")
            values[ua.NodeId(node_id)] = ua.Variant(getattr(summary, field), ua.VariantType.UInt32)
        return values
