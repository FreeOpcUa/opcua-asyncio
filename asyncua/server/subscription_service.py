"""
server side implementation of subscription service
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

from asyncua import ua
from asyncua.common import uamethod, utils
from asyncua.common.callback import CallbackType, ServerItemCallback

from .address_space import AddressSpace
from .internal_subscription import InternalSubscription, UserIdentity
from .monitored_item_service import ReadDenial

if TYPE_CHECKING:
    from asyncua.common.events import Event

    from .internal_server import InternalServer
    from .internal_session import InternalSession


class SubscriptionService:
    """
    Manages subscriptions on the server side.
    There is one `SubscriptionService` instance for every `Server`/`InternalServer`.
    """

    def __init__(self, aspace: AddressSpace, iserver: "InternalServer | None" = None) -> None:
        self.logger = logging.getLogger(__name__)
        self.aspace: AddressSpace = aspace
        self.iserver: "InternalServer | None" = iserver
        self.subscriptions: dict[int, InternalSubscription] = {}
        self._sub_id_counter = 77
        self.standard_events: dict[int, Any] = {}
        self._conditions: dict[ua.NodeId, Any] = {}

    async def create_subscription(
        self,
        params: ua.CreateSubscriptionParameters,
        callback: Callable[..., Any],
        session_id: ua.NodeId,
        request_callback: Callable[..., Any] | None = None,
        user_identity: UserIdentity | None = None,
    ) -> ua.CreateSubscriptionResult:
        self.logger.info("create subscription")
        max_subs = self.iserver.max_subscriptions if self.iserver else 1_000
        if len(self.subscriptions) >= max_subs:
            self.logger.warning("Refusing subscription: at max_subscriptions=%s", max_subs)
            raise utils.ServiceError(ua.StatusCodes.BadTooManySubscriptions)
        result = ua.CreateSubscriptionResult()
        result.RevisedPublishingInterval = params.RequestedPublishingInterval
        result.RevisedLifetimeCount = self._clamp_lifetime_count(params.RequestedLifetimeCount)
        result.RevisedMaxKeepAliveCount = self._clamp_keep_alive_count(params.RequestedMaxKeepAliveCount)
        self._sub_id_counter += 1
        result.SubscriptionId = self._sub_id_counter
        no_acks_limit = self.iserver.max_unacked_messages_per_subscription if self.iserver else 5000
        max_queue_size = self.iserver.max_monitored_item_queue_size if self.iserver else 10_000
        internal_sub = InternalSubscription(
            result,
            self.aspace,
            callback,
            session_id,
            request_callback=request_callback,
            delete_callback=lambda: self.subscriptions.pop(result.SubscriptionId, None),
            no_acks_limit=no_acks_limit,
            max_queue_size=max_queue_size,
            publishing_enabled=params.PublishingEnabled,
            max_notifications_per_publish=params.MaxNotificationsPerPublish,
            user_identity=user_identity,
            items_deleted_callback=functools.partial(
                self._dispatch_items_deleted, is_external=request_callback is not None
            ),
            priority=params.Priority,
        )
        await internal_sub.start()
        self.subscriptions[result.SubscriptionId] = internal_sub
        if self.iserver is not None:
            self.iserver.diagnostics.on_subscription_created()
        return result

    async def _dispatch_items_deleted(
        self, params: ua.DeleteMonitoredItemsParameters, results: list[ua.StatusCode], is_external: bool
    ) -> None:
        if self.iserver is None:
            return
        try:
            await self.iserver.callback_service.dispatch(
                CallbackType.ItemSubscriptionDeleted,
                ServerItemCallback(params, results, None, is_external),
            )
        except Exception:
            self.logger.exception("Exception in callback for deleted items of subscription %s", params.SubscriptionId)

    def _clamp_lifetime_count(self, requested: int) -> int:
        if self.iserver is None:
            return requested
        cap = self.iserver.max_lifetime_count
        return min(requested, cap) if requested > 0 else cap

    def _clamp_keep_alive_count(self, requested: int) -> int:
        if self.iserver is None:
            return requested
        cap = self.iserver.max_keep_alive_count
        return min(requested, cap) if requested > 0 else cap

    def _find_owned_subscription(self, subscription_id: int, session_id: ua.NodeId) -> InternalSubscription | None:
        sub = self.subscriptions.get(subscription_id)
        if sub is None or sub.session_id != session_id:
            return None
        return sub

    def _get_owned_subscription(self, subscription_id: int, session_id: ua.NodeId) -> InternalSubscription:
        sub = self._find_owned_subscription(subscription_id, session_id)
        if sub is None:
            raise utils.ServiceError(ua.StatusCodes.BadSubscriptionIdInvalid)
        return sub

    def has_subscriptions(self, session_id: ua.NodeId) -> bool:
        return any(sub.session_id == session_id for sub in self.subscriptions.values())

    def modify_subscription(
        self, params: ua.ModifySubscriptionParameters, session_id: ua.NodeId
    ) -> ua.ModifySubscriptionResult:
        self.logger.info("modify subscription")
        result = ua.ModifySubscriptionResult()
        sub = self._get_owned_subscription(params.SubscriptionId, session_id)
        sub.modify_count += 1
        sub.max_notifications_per_publish = params.MaxNotificationsPerPublish
        if params.RequestedPublishingInterval > 0 and sub.data.RevisedPublishingInterval > 0:
            sub.data.RevisedPublishingInterval = params.RequestedPublishingInterval
        if params.RequestedLifetimeCount > 0:
            sub.data.RevisedLifetimeCount = self._clamp_lifetime_count(params.RequestedLifetimeCount)
        if params.RequestedMaxKeepAliveCount > 0:
            sub.data.RevisedMaxKeepAliveCount = self._clamp_keep_alive_count(params.RequestedMaxKeepAliveCount)
        result.RevisedPublishingInterval = sub.data.RevisedPublishingInterval
        result.RevisedLifetimeCount = sub.data.RevisedLifetimeCount
        result.RevisedMaxKeepAliveCount = sub.data.RevisedMaxKeepAliveCount
        return result

    async def delete_subscriptions(self, ids: list[int], session_id: ua.NodeId) -> list[ua.StatusCode]:
        self.logger.info("delete subscriptions: %s", ids)
        res: list[ua.StatusCode] = []
        existing_subs: list[InternalSubscription] = []
        for i in ids:
            sub = self._find_owned_subscription(i, session_id)
            if sub is None:
                res.append(ua.StatusCode(ua.StatusCodes.BadSubscriptionIdInvalid))
            else:
                del self.subscriptions[i]
                existing_subs.append(sub)
                res.append(ua.StatusCode())
        stop_results = await asyncio.gather(*[sub.stop() for sub in existing_subs], return_exceptions=True)
        for stop_result in stop_results:
            if isinstance(stop_result, Exception):
                self.logger.warning("Exception while stopping subscription", exc_info=stop_result)
        return res

    def publish(
        self, acks: Iterable[ua.SubscriptionAcknowledgement], session_id: ua.NodeId
    ) -> tuple[int, list[ua.StatusCode]]:
        self.logger.info("publish request with acks %s", acks)
        if not self.has_subscriptions(session_id):
            raise utils.ServiceError(ua.StatusCodes.BadNoSubscription)
        results: list[ua.StatusCode] = []
        subscriptions_taken: set[int] = set()
        for ack in acks:
            sub = self._find_owned_subscription(ack.SubscriptionId, session_id)
            if sub is None:
                results.append(ua.StatusCode(ua.StatusCodes.BadSubscriptionIdInvalid))
            else:
                sub.publish([ack.SequenceNumber])
                subscriptions_taken.add(sub.data.SubscriptionId)
                results.append(ua.StatusCode())
        for subscription_id in subscriptions_taken:
            self.subscriptions[subscription_id].publish_request_count += 1
        return len(self.subscriptions), results

    async def create_monitored_items(
        self,
        params: ua.CreateMonitoredItemsParameters,
        session_id: ua.NodeId,
        read_denial: ReadDenial | None = None,
    ) -> list[ua.MonitoredItemCreateResult]:
        self.logger.info("create monitored items")
        sub = self._get_owned_subscription(params.SubscriptionId, session_id)
        return await sub.monitored_item_srv.create_monitored_items(params, read_denial)

    def modify_monitored_items(
        self, params: ua.ModifyMonitoredItemsParameters, session_id: ua.NodeId
    ) -> list[ua.MonitoredItemModifyResult]:
        self.logger.info("modify monitored items")
        sub = self._get_owned_subscription(params.SubscriptionId, session_id)
        return sub.monitored_item_srv.modify_monitored_items(params)

    async def set_publishing_mode(
        self, params: ua.SetPublishingModeParameters, session_id: ua.NodeId
    ) -> list[ua.StatusCode]:
        self.logger.info("set publishing mode")
        results: list[ua.StatusCode] = []
        for sid in params.SubscriptionIds:
            sub = self._find_owned_subscription(sid, session_id)
            if sub is None:
                results.append(ua.StatusCode(ua.StatusCodes.BadSubscriptionIdInvalid))
            else:
                await sub.set_publishing_mode(params.PublishingEnabled)
                if params.PublishingEnabled:
                    sub.enable_count += 1
                else:
                    sub.disable_count += 1
                results.append(ua.StatusCode())
        return results

    async def set_monitoring_mode(
        self, params: ua.SetMonitoringModeParameters, session_id: ua.NodeId
    ) -> list[ua.StatusCode]:
        self.logger.info("set monitoring mode")
        sub = self._get_owned_subscription(params.SubscriptionId, session_id)
        return await sub.monitored_item_srv.set_monitoring_mode(params.MonitoringMode, params.MonitoredItemIds)

    def delete_monitored_items(
        self, params: ua.DeleteMonitoredItemsParameters, session_id: ua.NodeId
    ) -> list[ua.StatusCode]:
        self.logger.info("delete monitored items")
        sub = self._get_owned_subscription(params.SubscriptionId, session_id)
        return sub.monitored_item_srv.delete_monitored_items(params.MonitoredItemIds)

    def republish(self, params: ua.RepublishParameters, session_id: ua.NodeId) -> ua.NotificationMessage:
        sub = self._get_owned_subscription(params.SubscriptionId, session_id)
        return sub.republish(params.RetransmitSequenceNumber)

    def set_user_identity(self, session_id: ua.NodeId, user_identity: UserIdentity | None) -> None:
        for sub in self.subscriptions.values():
            if sub.session_id == session_id:
                sub.user_identity = user_identity

    def _get_session(self, session_id: ua.NodeId) -> InternalSession | None:
        if self.iserver is None:
            return None
        return self.iserver.diagnostics.get_session(session_id)

    async def transfer_subscriptions(
        self,
        params: ua.TransferSubscriptionsParameters,
        session_id: ua.NodeId,
        callback: Callable[..., Any],
        request_callback: Callable[..., Any] | None = None,
        user_identity: UserIdentity | None = None,
    ) -> list[ua.TransferResult]:
        self.logger.info("transfer_subscriptions: %s", params.SubscriptionIds)
        results: list[ua.TransferResult] = []
        for sub_id in params.SubscriptionIds:
            sub = self.subscriptions.get(int(sub_id))
            result = ua.TransferResult()
            if sub is None:
                result.StatusCode = ua.StatusCode(ua.StatusCodes.BadSubscriptionIdInvalid)
                results.append(result)
                continue
            if sub.session_id != session_id and (user_identity is None or sub.user_identity != user_identity):
                result.StatusCode = ua.StatusCode(ua.StatusCodes.BadUserAccessDenied)
                results.append(result)
                continue
            previous_session_id = sub.session_id
            sub.session_id = session_id
            sub.user_identity = user_identity
            sub.pub_result_callback = callback
            sub.pub_request_callback = request_callback
            sub.transfer_request_count += 1
            if previous_session_id != session_id:
                old_session = self._get_session(previous_session_id)
                new_session = self._get_session(session_id)
                if (
                    old_session is not None
                    and new_session is not None
                    and old_session.client_application_uri == new_session.client_application_uri
                ):
                    sub.transferred_to_same_client_count += 1
                else:
                    sub.transferred_to_alt_client_count += 1
            result.AvailableSequenceNumbers = sorted(sub._not_acknowledged_results.keys())
            results.append(result)
        return results

    async def trigger_event(self, event: Event, subscription_id: int | None = None) -> None:
        if hasattr(event, "Retain") and hasattr(event, "NodeId"):
            if event.Retain:
                self._conditions[event.NodeId] = event
            elif event.NodeId in self._conditions:
                del self._conditions[event.NodeId]
        if subscription_id is not None:
            if subscription_id in self.subscriptions:
                await self.subscriptions[subscription_id].monitored_item_srv.trigger_event(event)
        else:
            for sub in self.subscriptions.values():
                await sub.monitored_item_srv.trigger_event(event)

    @uamethod
    async def condition_refresh(
        self, parent: ua.NodeId, subscription_id: int, mid: int | None = None
    ) -> ua.StatusCode | None:
        if subscription_id not in self.subscriptions:
            return ua.StatusCode(ua.StatusCodes.BadSubscriptionIdInvalid)
        sub = self.subscriptions[subscription_id]
        if mid is not None and mid not in sub.monitored_item_srv._monitored_items:
            return ua.StatusCode(ua.StatusCodes.BadMonitoredItemIdInvalid)
        if ua.ObjectIds.RefreshStartEventType in self.standard_events:
            await self.standard_events[ua.ObjectIds.RefreshStartEventType].trigger(subscription_id=subscription_id)
        for event in self._conditions.values():
            await sub.monitored_item_srv.trigger_event(event, mid)
        if ua.ObjectIds.RefreshEndEventType in self.standard_events:
            await self.standard_events[ua.ObjectIds.RefreshEndEventType].trigger(subscription_id=subscription_id)
        return None  # FIXME: really not sure this is correct, but this is the original behaviour
