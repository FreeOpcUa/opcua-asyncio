"""
server side implementation of a subscription object
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING, Any, TypeVar

from asyncua import ua

from .address_space import AddressSpace
from .monitored_item_service import MonitoredItemService

NotificationT = TypeVar("NotificationT")

if TYPE_CHECKING:
    from asyncua.server.uaprocessor import PublishRequestData

    PublishResultCallback = Callable[..., Awaitable[None]]
    PublishRequestCallback = Callable[[int], PublishRequestData | None]
    DeleteCallback = Callable[[], Any]
    ItemsDeletedCallback = Callable[[ua.DeleteMonitoredItemsParameters, list[ua.StatusCode]], Awaitable[None]]

UserIdentity = tuple[str, str | bytes]


class InternalSubscription:
    """
    Server internal subscription.
    Runs the publication loop and stores the Publication Results until they are acknowledged.
    """

    def __init__(
        self,
        data: ua.CreateSubscriptionResult,
        aspace: AddressSpace,
        callback: PublishResultCallback,
        session_id: ua.NodeId,
        request_callback: PublishRequestCallback | None = None,
        delete_callback: DeleteCallback | None = None,
        no_acks_limit: int = 500,
        max_queue_size: int = 10_000,
        publishing_enabled: bool = True,
        max_notifications_per_publish: int = 0,
        user_identity: UserIdentity | None = None,
        items_deleted_callback: ItemsDeletedCallback | None = None,
        priority: int = 0,
    ) -> None:
        """
        :param loop: Event loop instance
        :param data: Create Subscription Result
        :param aspace: Server Address Space
        :param callback: Callback for publishing
        :param session_id: Id of the session that owns this subscription.
        :param request_callback: Callback for getting queued publish requests.
            If None, publishing will be done without waiting for a token and no
            acknowledging will be expected (for server internal subscriptions)
        :param user_identity: Identity of the user of the owning session, None when it cannot be told apart
            from other users.
        :param delete_callback: Optional callback to call when the subscription
            is stopped due to the publish count exceeding the
            RevisedLifetimeCount.
        :param items_deleted_callback: Optional callback to call with the monitored items
            that are deleted together with the subscription.
        """
        self.logger = logging.getLogger(__name__)
        self.data: ua.CreateSubscriptionResult = data
        self.pub_result_callback: PublishResultCallback = callback
        self.pub_request_callback: PublishRequestCallback | None = request_callback
        self.monitored_item_srv = MonitoredItemService(self, aspace)
        self.delete_callback: DeleteCallback | None = delete_callback
        self.items_deleted_callback: ItemsDeletedCallback | None = items_deleted_callback
        self.session_id: ua.NodeId = session_id
        self.user_identity: UserIdentity | None = user_identity
        self._triggered_datachanges: dict[int, deque[ua.MonitoredItemNotification]] = {}
        self._triggered_events: dict[int, deque[ua.EventFieldList]] = {}
        self._triggered_statuschanges: list[ua.StatusCode] = []
        self._notification_seq = 1
        self._no_acks_limit = no_acks_limit
        self.max_queue_size = max_queue_size
        self._not_acknowledged_results: dict[int, ua.PublishResult] = {}
        self._startup = True
        self._publishing_enabled = publishing_enabled
        self.max_notifications_per_publish = max_notifications_per_publish
        self._keep_alive_count = 0
        self._publish_cycles_count = 0
        self._task: asyncio.Task[None] | None = None
        self._closing = False
        self._in_late_state = False
        self.priority = priority
        self.diagnostics = ua.SubscriptionDiagnosticsDataType()

    @property
    def modify_count(self) -> int:
        return self.diagnostics.ModifyCount

    @modify_count.setter
    def modify_count(self, value: int) -> None:
        self.diagnostics.ModifyCount = value

    @property
    def enable_count(self) -> int:
        return self.diagnostics.EnableCount

    @enable_count.setter
    def enable_count(self, value: int) -> None:
        self.diagnostics.EnableCount = value

    @property
    def disable_count(self) -> int:
        return self.diagnostics.DisableCount

    @disable_count.setter
    def disable_count(self, value: int) -> None:
        self.diagnostics.DisableCount = value

    @property
    def republish_request_count(self) -> int:
        return self.diagnostics.RepublishRequestCount

    @republish_request_count.setter
    def republish_request_count(self, value: int) -> None:
        self.diagnostics.RepublishRequestCount = value

    @property
    def republish_message_count(self) -> int:
        return self.diagnostics.RepublishMessageRequestCount

    @republish_message_count.setter
    def republish_message_count(self, value: int) -> None:
        self.diagnostics.RepublishMessageRequestCount = value

    @property
    def republished_message_count(self) -> int:
        return self.diagnostics.RepublishMessageCount

    @republished_message_count.setter
    def republished_message_count(self, value: int) -> None:
        self.diagnostics.RepublishMessageCount = value

    @property
    def transfer_request_count(self) -> int:
        return self.diagnostics.TransferRequestCount

    @transfer_request_count.setter
    def transfer_request_count(self, value: int) -> None:
        self.diagnostics.TransferRequestCount = value

    @property
    def transferred_to_alt_client_count(self) -> int:
        return self.diagnostics.TransferredToAltClientCount

    @transferred_to_alt_client_count.setter
    def transferred_to_alt_client_count(self, value: int) -> None:
        self.diagnostics.TransferredToAltClientCount = value

    @property
    def transferred_to_same_client_count(self) -> int:
        return self.diagnostics.TransferredToSameClientCount

    @transferred_to_same_client_count.setter
    def transferred_to_same_client_count(self, value: int) -> None:
        self.diagnostics.TransferredToSameClientCount = value

    @property
    def publish_request_count(self) -> int:
        return self.diagnostics.PublishRequestCount

    @publish_request_count.setter
    def publish_request_count(self, value: int) -> None:
        self.diagnostics.PublishRequestCount = value

    @property
    def datachange_notifications_count(self) -> int:
        return self.diagnostics.DataChangeNotificationsCount

    @datachange_notifications_count.setter
    def datachange_notifications_count(self, value: int) -> None:
        self.diagnostics.DataChangeNotificationsCount = value

    @property
    def event_notifications_count(self) -> int:
        return self.diagnostics.EventNotificationsCount

    @event_notifications_count.setter
    def event_notifications_count(self, value: int) -> None:
        self.diagnostics.EventNotificationsCount = value

    @property
    def late_publish_request_count(self) -> int:
        return self.diagnostics.LatePublishRequestCount

    @late_publish_request_count.setter
    def late_publish_request_count(self, value: int) -> None:
        self.diagnostics.LatePublishRequestCount = value

    @property
    def discarded_message_count(self) -> int:
        return self.diagnostics.DiscardedMessageCount

    @discarded_message_count.setter
    def discarded_message_count(self, value: int) -> None:
        self.diagnostics.DiscardedMessageCount = value

    @property
    def monitoring_queue_overflow_count(self) -> int:
        return self.diagnostics.MonitoringQueueOverflowCount

    @monitoring_queue_overflow_count.setter
    def monitoring_queue_overflow_count(self, value: int) -> None:
        self.diagnostics.MonitoringQueueOverflowCount = value

    def __str__(self) -> str:
        return f"Subscription(id:{self.data.SubscriptionId})"

    async def start(self) -> None:
        self.logger.debug("starting subscription %s", self.data.SubscriptionId)
        if self.data.RevisedPublishingInterval > 0.0:
            self._closing = False
            self._task = asyncio.create_task(self._subscription_loop())

    async def stop(self) -> None:
        if self._task:
            self.logger.info("stopping internal subscription %s", self.data.SubscriptionId)
            self._closing = True
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await self._delete_all_monitored_items()

    async def _delete_all_monitored_items(self) -> None:
        params = ua.DeleteMonitoredItemsParameters(
            SubscriptionId=self.data.SubscriptionId,
            MonitoredItemIds=self.monitored_item_srv.monitored_item_ids(),
        )
        if not params.MonitoredItemIds:
            return
        results = self.monitored_item_srv.delete_monitored_items(params.MonitoredItemIds)
        if self.items_deleted_callback:
            await self.items_deleted_callback(params, results)

    async def _trigger_publish(self) -> None:
        """
        Trigger immediate publication (if requested by the PublishingInterval).
        """
        if not self._closing and not self._task and self.data.RevisedPublishingInterval <= 0.0:
            # Publish immediately (as fast as possible)
            await self.publish_results()

    async def _subscription_loop(self) -> None:
        """
        Start the publication loop running at the RevisedPublishingInterval.
        """
        ts = time.monotonic()
        try:
            await self.publish_results()
            while not self._closing:
                next_ts = ts + self.data.RevisedPublishingInterval / 1000.0
                sleep_time = next_ts - time.monotonic()
                ts = next_ts
                await asyncio.sleep(max(sleep_time, 0))
                await self.publish_results()
        except asyncio.CancelledError:
            self.logger.info("exiting _subscription_loop for %s", self.data.SubscriptionId)
            raise
        except Exception:
            # seems this except is necessary to log errors
            self.logger.exception("Exception in subscription loop")
            raise

    async def set_publishing_mode(self, enabled: bool) -> None:
        self.logger.info("set publishing mode to %s for subscription %s", enabled, self.data.SubscriptionId)
        self._publishing_enabled = enabled
        if enabled:
            await self._trigger_publish()

    def has_published_results(self) -> bool:
        if (
            self._startup
            or self._triggered_statuschanges
            or (self._publishing_enabled and (self._triggered_datachanges or self._triggered_events))
        ):
            return True
        self._keep_alive_count += 1
        if self._keep_alive_count >= self.data.RevisedMaxKeepAliveCount:
            self.logger.debug(
                "keep alive count %s reached max keep alive count %s, sending publish event",
                self._keep_alive_count,
                self.data.RevisedMaxKeepAliveCount,
            )
            return True
        return False

    async def publish_results(self, requestdata: PublishRequestData | None = None) -> bool:
        """
        Publish all enqueued data changes, events and status changes though the callback.
        This method gets first called without publish request from subscription loop.
        It tries to get a publish request itself (if needed). If it doesn't succeed, method gets
        queued to be called back with publish request when one is available.
        """
        if self._publish_cycles_count > self.data.RevisedLifetimeCount:
            if self._closing:
                return False
            self.logger.warning(
                "Subscription %s has expired, publish cycle count(%s) > lifetime count (%s)",
                self,
                self._publish_cycles_count,
                self.data.RevisedLifetimeCount,
            )
            self._closing = True
            self._task = None
            # FIXME this will never be send since we do not have publish request anyway
            await self.monitored_item_srv.trigger_statuschange(ua.StatusCode(ua.StatusCodes.BadTimeout))
            if self.delete_callback:
                self.delete_callback()
            await self._delete_all_monitored_items()
            return False
        if not self.has_published_results():
            return False
        # called from loop and external request
        if requestdata is None and self.pub_request_callback:
            # get publish request or queue us to be called back
            requestdata = self.pub_request_callback(self.data.SubscriptionId)
            if requestdata is None:
                self._publish_cycles_count += 1
                if not self._startup and not self._in_late_state:
                    self._in_late_state = True
                    self.late_publish_request_count += 1
                return False
        self._in_late_state = False
        while True:
            result = self._pop_publish_result()
            if requestdata is None:
                await self.pub_result_callback(result)
            else:
                await self.pub_result_callback(result, requestdata)
            if not result.MoreNotifications:
                return True
            if self.pub_request_callback:
                requestdata = self.pub_request_callback(self.data.SubscriptionId)
                if requestdata is None:
                    return True

    def _pop_publish_result(self) -> ua.PublishResult:
        """
        Return a `PublishResult` while retaining notifications above the client limit.
        """
        result = ua.PublishResult()
        result.SubscriptionId = self.data.SubscriptionId
        if self._publishing_enabled:
            limit = self.max_notifications_per_publish or None
            count = self._pop_triggered_datachanges(result, limit)
            self._pop_triggered_events(result, None if limit is None else limit - count)
        self._pop_triggered_statuschanges(result)
        self._keep_alive_count = 0
        self._publish_cycles_count = 0
        self._startup = False
        result.NotificationMessage.SequenceNumber = self._notification_seq
        if result.NotificationMessage.NotificationData and self.pub_request_callback:
            # Acknowledgement is only expected when the Subscription is for a client.
            self._notification_seq += 1
            self._not_acknowledged_results[result.NotificationMessage.SequenceNumber] = result
            while len(self._not_acknowledged_results) > self._no_acks_limit:
                oldest = next(iter(self._not_acknowledged_results))
                self._not_acknowledged_results.pop(oldest)
                self.discarded_message_count += 1
        result.MoreNotifications = self._publishing_enabled and bool(
            self._triggered_datachanges or self._triggered_events
        )
        result.AvailableSequenceNumbers = list(self._not_acknowledged_results.keys())
        return result

    @staticmethod
    def _pop_notifications(queues: dict[int, deque[NotificationT]], limit: int | None) -> list[NotificationT]:
        items: list[NotificationT] = []
        while queues and (limit is None or len(items) < limit):
            mid = next(iter(queues))
            queue = queues[mid]
            count = len(queue) if limit is None else min(len(queue), limit - len(items))
            if count == len(queue):
                items.extend(queue)
                del queues[mid]
            else:
                items.extend(queue.popleft() for _ in range(count))
        return items

    def _pop_triggered_datachanges(self, result: ua.PublishResult, limit: int | None = None) -> int:
        items = self._pop_notifications(self._triggered_datachanges, limit)
        if items:
            notif = ua.DataChangeNotification()
            notif.MonitoredItems = items
            result.NotificationMessage.NotificationData.append(notif)
        self.datachange_notifications_count += len(items)
        return len(items)

    def _pop_triggered_events(self, result: ua.PublishResult, limit: int | None = None) -> None:
        items = self._pop_notifications(self._triggered_events, limit)
        if items:
            notif = ua.EventNotificationList()
            notif.Events = items
            result.NotificationMessage.NotificationData.append(notif)
        self.event_notifications_count += len(items)

    def _pop_triggered_statuschanges(self, result: ua.PublishResult) -> None:
        """Append all enqueued status changes to the given `PublishResult` and clear the queue."""
        if self._triggered_statuschanges:
            notif = ua.StatusChangeNotification()
            notif.Status = self._triggered_statuschanges.pop(0)
            result.NotificationMessage.NotificationData.append(notif)

    def publish(self, acks: Iterable[int]) -> None:
        """
        Reset publish cycle count, acknowledge PublishResults.
        :param acks: Sequence number of the PublishResults to acknowledge
        """
        # self.logger.info("publish request with acks %s", acks)
        for nb in acks:
            self._not_acknowledged_results.pop(nb, None)

    def republish(self, nb: int) -> ua.NotificationMessage:
        # self.logger.info("re-publish request for ack %s in subscription %s", nb, self)
        self.republish_request_count += 1
        self.republish_message_count += 1
        result = self._not_acknowledged_results.get(nb)
        if result:
            self.logger.info("re-publishing ack %s in subscription %s", nb, self)
            self.republished_message_count += 1
            return result.NotificationMessage
        self.logger.info("Error request to re-published non existing ack %s in subscription %s", nb, self)
        raise ua.UaStatusCodeError(ua.StatusCodes.BadMessageNotAvailable)

    def diagnostics_snapshot(self) -> ua.SubscriptionDiagnosticsDataType:
        entry = ua.SubscriptionDiagnosticsDataType()
        entry.SessionId = self.session_id
        entry.SubscriptionId = self.data.SubscriptionId
        entry.Priority = self.priority
        entry.PublishingInterval = self.data.RevisedPublishingInterval
        entry.MaxKeepAliveCount = self.data.RevisedMaxKeepAliveCount
        entry.MaxLifetimeCount = self.data.RevisedLifetimeCount
        entry.MaxNotificationsPerPublish = self.max_notifications_per_publish
        entry.PublishingEnabled = self._publishing_enabled
        entry.ModifyCount = self.diagnostics.ModifyCount
        entry.EnableCount = self.diagnostics.EnableCount
        entry.DisableCount = self.diagnostics.DisableCount
        entry.RepublishRequestCount = self.diagnostics.RepublishRequestCount
        entry.RepublishMessageRequestCount = self.diagnostics.RepublishMessageRequestCount
        entry.RepublishMessageCount = self.diagnostics.RepublishMessageCount
        entry.TransferRequestCount = self.diagnostics.TransferRequestCount
        entry.TransferredToAltClientCount = self.diagnostics.TransferredToAltClientCount
        entry.TransferredToSameClientCount = self.diagnostics.TransferredToSameClientCount
        entry.PublishRequestCount = self.diagnostics.PublishRequestCount
        entry.DataChangeNotificationsCount = self.diagnostics.DataChangeNotificationsCount
        entry.EventNotificationsCount = self.diagnostics.EventNotificationsCount
        entry.NotificationsCount = (
            self.diagnostics.DataChangeNotificationsCount + self.diagnostics.EventNotificationsCount
        )
        entry.LatePublishRequestCount = self.diagnostics.LatePublishRequestCount
        entry.CurrentKeepAliveCount = self._keep_alive_count
        entry.CurrentLifetimeCount = self._publish_cycles_count
        entry.UnacknowledgedMessageCount = len(self._not_acknowledged_results)
        entry.DiscardedMessageCount = self.diagnostics.DiscardedMessageCount
        entry.MonitoredItemCount = self.monitored_item_srv.monitored_items_count
        entry.DisabledMonitoredItemCount = self.monitored_item_srv.disabled_monitored_items_count
        entry.MonitoringQueueOverflowCount = self.diagnostics.MonitoringQueueOverflowCount
        entry.NextSequenceNumber = self._notification_seq
        return entry

    def reset_diagnostics_counters(self) -> None:
        self.diagnostics = ua.SubscriptionDiagnosticsDataType()

    async def enqueue_datachange_event(self, mid: int, eventdata: ua.MonitoredItemNotification, maxsize: int) -> None:
        """
        Enqueue a monitored item data change.
        :param mid: Monitored Item Id
        :param eventdata: Monitored Item Notification
        :param maxsize: Max queue size (0: No limit)
        """
        discarded = await self._enqueue_event(mid, eventdata, maxsize, self._triggered_datachanges)
        if discarded and maxsize > 1:
            self.monitoring_queue_overflow_count += 1

    async def enqueue_event(self, mid: int, eventdata: ua.EventFieldList, maxsize: int) -> None:
        """
        Enqueue a event.
        :param mid: Monitored Item Id
        :param eventdata: Event Field List
        :param maxsize: Max queue size (0: No limit)
        """
        await self._enqueue_event(mid, eventdata, maxsize, self._triggered_events)

    async def enqueue_statuschange(self, code: ua.StatusCode) -> None:
        """
        Enqueue a status change.
        :param code:
        """
        self._triggered_statuschanges.append(code)
        await self._trigger_publish()

    async def _enqueue_event(
        self,
        mid: int,
        eventdata: ua.MonitoredItemNotification | ua.EventFieldList,
        size: int,
        queue: dict[int, deque[Any]],
    ) -> bool:
        if mid not in queue:
            # New Monitored Item Id
            queue[mid] = deque([eventdata])
            await self._trigger_publish()
            return False
        discarded = False
        if size != 0:
            # Limit queue size
            if len(queue[mid]) >= size:
                queue[mid].popleft()
                discarded = True
        queue[mid].append(eventdata)
        return discarded
