"""
high level interface to subscriptions
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from asyncua import ua
from asyncua.client.ua_session import UaSession
from asyncua.common.ua_utils import copy_dataclass_attr, require_type
from asyncua.common.utils import ServiceError
from asyncua.observer import SubscriptionEvent
from asyncua.ua.uaerrors import BadMessageNotAvailable

if TYPE_CHECKING:
    from asyncua.server.internal_session import InternalSession

from .events import Event, get_default_filter_from_event_type
from .node import Node


class SubscriptionItemData:
    """
    To store useful data from a monitored item.

    The index_range / queuesize / discard_oldest / monitoring_mode / sampling_interval fields
    are captured so the Subscription can be re-created on the server after a reconnect.
    """

    def __init__(self) -> None:
        self.node: Node | None = None
        self.client_handle: int = 0
        self.server_handle: int | None = None
        self.attribute: int | None = None
        self.index_range: str | None = None
        self.mfilter: ua.MonitoringFilter | ua.ExtensionObject | None = None
        self.queuesize: int = 0
        self.discard_oldest: bool = True
        self.monitoring_mode: ua.MonitoringMode = ua.MonitoringMode.Reporting
        self.sampling_interval: ua.Duration = 0.0


class DataChangeNotif:
    """
    To be send to clients for every datachange notification from server.
    """

    def __init__(self, subscription_data: SubscriptionItemData, monitored_item: ua.MonitoredItemNotification) -> None:
        self.monitored_item = monitored_item
        self.subscription_data = subscription_data

    def __str__(self) -> str:
        return f"DataChangeNotification({self.subscription_data}, {self.monitored_item})"

    __repr__ = __str__


class DataChangeNotificationHandler(Protocol):
    def datachange_notification(self, node: Node, val: Any, data: DataChangeNotif) -> None:
        """
        called for every datachange notification from server
        """
        ...


class EventNotificationHandler(Protocol):
    def event_notification(self, event: Event) -> None:
        """
        called for every event notification from server
        """
        ...


class StatusChangeNotificationHandler(Protocol):
    def status_change_notification(self, status: ua.StatusChangeNotification) -> None:
        """
        called for every status change notification from server
        """
        ...


class DataChangeNotificationHandlerAsync(Protocol):
    async def datachange_notification(self, node: Node, val: Any, data: DataChangeNotif) -> None:
        """
        called for every datachange notification from server
        """
        ...


class EventNotificationHandlerAsync(Protocol):
    async def event_notification(self, event: Event) -> None:
        """
        called for every event notification from server
        """
        ...


class StatusChangeNotificationHandlerAsync(Protocol):
    async def status_change_notification(self, status: ua.StatusChangeNotification) -> None:
        """
        called for every status change notification from server
        """
        ...


SubscriptionHandler = (
    DataChangeNotificationHandler
    | EventNotificationHandler
    | StatusChangeNotificationHandler
    | DataChangeNotificationHandlerAsync
    | EventNotificationHandlerAsync
    | StatusChangeNotificationHandlerAsync
)

"""
Protocol class representing subscription handlers to receive events from server.
"""


@dataclass(frozen=True)
class DataChangeEvent:
    """A single monitored-item data change, yielded by Subscription's async iterator.

    `replayed` is True when the event was retrieved via `Republish` after a reconnect:
    its `SourceTimestamp` may predate values the application learned through other
    channels during the disconnect window. Apps that cache values should compare
    timestamps before overwriting.
    """

    node: Node
    value: Any
    data: DataChangeNotif
    replayed: bool = False


@dataclass(frozen=True)
class OpcEvent:
    """An OPC UA event firing, yielded by Subscription's async iterator."""

    event: Event
    replayed: bool = False


@dataclass(frozen=True)
class StatusChangeEvent:
    """A server-side subscription status change, yielded by Subscription's async iterator.

    `notification.Status` is the `StatusCode`; `notification.DiagnosticInfo` carries the
    server's diagnostic data when available.
    """

    notification: ua.StatusChangeNotification
    replayed: bool = False


SubEvent = DataChangeEvent | OpcEvent | StatusChangeEvent


class Subscription:
    """
    Subscription object returned by Server or Client objects.
    The object represent a subscription to an opc-ua server.
    This is a high level class, especially `subscribe_data_change` and `subscribe_events methods`.
    If more control is necessary look at code and/or use `create_monitored_items method`.
    :param server: `InternalSession` or `UaSession`
    """

    def __init__(
        self,
        server: InternalSession | UaSession,
        params: ua.CreateSubscriptionParameters,
        handler: SubscriptionHandler | None = None,
        *,
        queue_maxsize: int = 1000,
    ) -> None:
        self.logger = logging.getLogger(__name__)
        self.server: InternalSession | UaSession = server
        self._client_handle = 200
        # Legacy callback path: events are dispatched to handler methods.
        # New iterator path: events are pushed into _event_queue and consumed
        # via `async for ev in sub`. Exactly one path is active at a time —
        # picking the handler arg vs leaving it None at construction.
        self._handler: SubscriptionHandler | None = handler
        # Queue is created eagerly in iterator mode so publish_callback can
        # start filling it before the consumer iterates.
        self._event_queue: asyncio.Queue[SubEvent | None] | None = (
            None if handler is not None else asyncio.Queue(maxsize=queue_maxsize)
        )
        self._queue_maxsize = queue_maxsize
        self.parameters: ua.CreateSubscriptionParameters = params  # move to data class
        self._monitored_items: dict[int, SubscriptionItemData] = {}
        self._recreate_count: int = 0
        self.subscription_id: int | None = None
        # Tracks whether the user explicitly deleted this subscription, so the
        # auto-reconnect supervisor can skip re-creating dead subscriptions.
        # Read externally via the is_deleted property.
        self._deleted: bool = False
        # Monotonic timestamp of the last publish response we received for this
        # subscription. Used by the stale-subscription watchdog to detect a
        # subscription that's gone dead on the server side without the transport
        # going down. `None` means no notification has arrived yet.
        self.last_publish_at: float | None = None
        self.last_sequence_number: int | None = None
        # Set while publish_callback is dispatching notifications retrieved via
        # Republish; consumed by _explode_* to tag events with replayed=True.
        self._replaying: bool = False

    @property
    def is_deleted(self) -> bool:
        """True once the user has called delete() (or it failed past a recoverable point)."""
        return self._deleted

    def _created_subscription_id(self) -> int:
        if self.subscription_id is None:
            raise ua.UaError("The subscription is not created on the server")
        return self.subscription_id

    def _observe(self, hook: Callable[[], None]) -> None:
        try:
            hook()
        except Exception:
            self.logger.exception("observer raised")

    async def init(self) -> ua.CreateSubscriptionResult:
        return await self._create(SubscriptionEvent.CREATED)

    async def _create(self, event: SubscriptionEvent) -> ua.CreateSubscriptionResult:
        response = await self.server.create_subscription(self.parameters, callback=self.publish_callback)
        self.subscription_id = response.SubscriptionId  # move to data class
        self.logger.info("Subscription created %s", self.subscription_id)
        self._observe(lambda: self.server.observer.on_subscription_event(self.subscription_id, event))
        return response

    async def update(self, params: ua.ModifySubscriptionParameters) -> ua.ModifySubscriptionResult:
        if not isinstance(self.server, UaSession):
            raise ua.uaerrors.UaError(f"update() is not supported in {self.server}.")
        response = await self.server.update_subscription(params)
        self.logger.info("Subscription updated %s", params.SubscriptionId)
        # update the self.parameters attr with the updated values
        copy_dataclass_attr(params, self.parameters)
        return response

    async def publish_callback(self, publish_result: ua.PublishResult) -> None:
        """
        Handle a `PublishResult` from the publish loop.
        """
        self.logger.debug("Publish callback called with result: %s", publish_result)
        self.last_publish_at = time.monotonic()
        if publish_result.NotificationMessage.NotificationData is None:
            return
        self.last_sequence_number = int(publish_result.NotificationMessage.SequenceNumber)
        produced = 0
        for event in self._explode_notifications(publish_result.NotificationMessage.NotificationData):
            await self._deliver(event)
            produced += 1
        self._observe(lambda: self.server.observer.on_notification(self.subscription_id, produced))

    def _explode_notifications(self, notification_data: Iterable[Any]) -> Iterable[SubEvent]:
        """Translate server `NotificationData` items into typed `SubEvent`s."""
        for notif in notification_data:
            if isinstance(notif, ua.DataChangeNotification):
                yield from self._explode_datachange(notif)
            elif isinstance(notif, ua.EventNotificationList):
                yield from self._explode_events(notif)
            elif isinstance(notif, ua.StatusChangeNotification):
                yield StatusChangeEvent(notification=notif, replayed=self._replaying)
            else:
                self.logger.warning("Notification type not supported yet for notification %s", notif)

    def _explode_datachange(self, datachange: ua.DataChangeNotification) -> Iterable[DataChangeEvent]:
        for item in datachange.MonitoredItems:
            data = self._monitored_items.get(item.ClientHandle)
            if data is None or data.node is None:
                self.logger.warning("Received a notification for unknown handle: %s", item.ClientHandle)
                continue
            event_data = DataChangeNotif(data, item)
            # Value can be None on some server responses; preserve the raw behavior of master.
            value: Any = None
            if item.Value is not None and item.Value.Value is not None:
                value = item.Value.Value.Value
            yield DataChangeEvent(node=data.node, value=value, data=event_data, replayed=self._replaying)

    def _explode_events(self, eventlist: ua.EventNotificationList) -> Iterable[OpcEvent]:
        for event in eventlist.Events:
            data = self._monitored_items.get(event.ClientHandle)
            if data is None:
                self.logger.warning("Received event for unknown handle: %s", event.ClientHandle)
                continue
            if not isinstance(data.mfilter, ua.EventFilter):
                self.logger.warning(
                    "Received event notification but monitored item has no event filter: %s", event.ClientHandle
                )
                continue
            result = Event.from_event_fields(data.mfilter.SelectClauses, event.EventFields)
            result.server_handle = data.server_handle
            yield OpcEvent(event=result, replayed=self._replaying)

    async def _deliver(self, event: SubEvent) -> None:
        """
        Deliver one event to either the iterator queue or the legacy handler.
        """
        if self._event_queue is not None:
            await self._event_queue.put(event)
        else:
            await self._dispatch_to_handler(event)

    async def _dispatch_to_handler(self, event: SubEvent) -> None:
        """Call the right legacy handler method for `event`, in its own task."""
        if self._handler is None:
            return
        try:
            if isinstance(event, DataChangeEvent):
                method = getattr(self._handler, "datachange_notification", None)
                if method is None:
                    self.logger.error(
                        "DataChange subscription created but handler has no datachange_notification method"
                    )
                    return
                if inspect.iscoroutinefunction(method):
                    await method(event.node, event.value, event.data)
                else:
                    method(event.node, event.value, event.data)
            elif isinstance(event, OpcEvent):
                method = getattr(self._handler, "event_notification", None)
                if method is None:
                    self.logger.error("Event subscription created but handler has no event_notification method")
                    return
                if inspect.iscoroutinefunction(method):
                    await method(event.event)
                else:
                    method(event.event)
            elif isinstance(event, StatusChangeEvent):
                method = getattr(self._handler, "status_change_notification", None)
                if method is None:
                    self.logger.error("DataChange subscription has no status_change_notification method")
                    return
                if inspect.iscoroutinefunction(method):
                    await method(event.notification)
                else:
                    method(event.notification)
        except Exception:
            self.logger.exception("Exception calling subscription handler")

    # --- async iterator / context-manager API ------------------------------

    async def __aenter__(self) -> Subscription:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object,
    ) -> None:
        await self.delete()

    def __aiter__(self) -> Subscription:
        if self._handler is not None:
            raise RuntimeError(
                "Subscription is in handler mode; create it without a handler to use the async iterator API"
            )
        if self._event_queue is None:
            self._event_queue = asyncio.Queue(maxsize=self._queue_maxsize)
        return self

    async def __anext__(self) -> SubEvent:
        if self._event_queue is None:
            self._event_queue = asyncio.Queue(maxsize=self._queue_maxsize)
        item = await self._event_queue.get()
        if item is None:
            raise StopAsyncIteration
        return item

    async def next_event(self, timeout: float | None = None) -> SubEvent | None:
        """Return the next event, or None on timeout. Counterpart to `__anext__`.

        Returns None if `timeout` elapses; raises `StopAsyncIteration` if the
        subscription has been closed and the queue is drained.
        """
        if self._event_queue is None:
            self._event_queue = asyncio.Queue(maxsize=self._queue_maxsize)
        try:
            if timeout is None:
                item = await self._event_queue.get()
            else:
                item = await asyncio.wait_for(self._event_queue.get(), timeout)
        except TimeoutError:
            return None
        if item is None:
            raise StopAsyncIteration
        return item

    async def delete(self) -> None:
        """
        Delete subscription on server. This is automatically done by Client and Server classes on exit.
        """
        if self.subscription_id is None:
            self._deleted = True
            self._close_iterator()
            return
        try:
            results = await self.server.delete_subscriptions([self.subscription_id])
            results[0].check()
        except (TimeoutError, ConnectionError, OSError):
            self.logger.info("delete_subscriptions: transport unavailable; local cleanup only")
        finally:
            self._deleted = True
            self._close_iterator()
            self._observe(
                lambda: self.server.observer.on_subscription_event(self.subscription_id, SubscriptionEvent.DELETED)
            )

    def _close_iterator(self) -> None:
        """Push the sentinel so any active `async for ev in sub` loop ends."""
        if self._event_queue is None:
            return
        try:
            self._event_queue.put_nowait(None)
        except asyncio.QueueFull:
            # Drop the front so the sentinel definitely lands. Any in-flight
            # events already in the queue are dropped — we're shutting down.
            try:
                self._event_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                self._event_queue.put_nowait(None)
            except asyncio.QueueFull:
                pass

    def is_stale(self, margin: float) -> bool:
        if self._deleted or self.subscription_id is None or self.last_publish_at is None:
            return False
        interval_s = self.parameters.RequestedPublishingInterval / 1000.0
        keepalive = max(int(self.parameters.RequestedMaxKeepAliveCount or 1), 1)
        stale_after = max(interval_s * keepalive * margin, 1.0)
        return (time.monotonic() - self.last_publish_at) >= stale_after

    async def restore(self) -> None:
        if self._deleted or self.subscription_id is None or not isinstance(self.server, UaSession):
            await self.recreate()
            return
        params = ua.TransferSubscriptionsParameters()
        params.SubscriptionIds = [self.subscription_id]
        params.SendInitialValues = False
        try:
            results = await self.server.transfer_subscriptions(params)
        except Exception:
            self.logger.info("transfer_subscriptions failed; falling back to recreate", exc_info=True)
            await self.recreate()
            return
        result = results[0] if results else None
        if result is None or not result.StatusCode.is_good():
            self.logger.info(
                "transfer_subscriptions returned %s; falling back to recreate",
                result.StatusCode if result else "no result",
            )
            await self.recreate()
            return
        self.server._subscription_callbacks[self.subscription_id] = self.publish_callback
        if not await self._republish_gaps(result.AvailableSequenceNumbers):
            self.logger.info("republish could not fill gap for sub %s; recreating", self.subscription_id)
            await self.recreate()
            return
        self.last_publish_at = time.monotonic()

    async def _republish_gaps(self, available: list[int]) -> bool:
        if not isinstance(self.server, UaSession) or self.subscription_id is None:
            return True
        target = max(available) if available else (self.last_sequence_number or 0)
        seq = (self.last_sequence_number or 0) + 1
        self._replaying = True
        try:
            while True:
                try:
                    msg = await self.server.republish(self.subscription_id, seq)
                except BadMessageNotAvailable:
                    break
                except Exception:
                    self.logger.warning("republish failed for sub %s seq %s", self.subscription_id, seq, exc_info=True)
                    return False
                await self.publish_callback(ua.PublishResult(self.subscription_id, NotificationMessage=msg))
                seq += 1
        finally:
            self._replaying = False
        return (self.last_sequence_number or 0) >= target

    async def recreate(self) -> None:
        """
        Re-create this subscription and its monitored items on the server.

        Used by the auto-reconnect supervisor (after the connection has been
        restored — the server-side subscription is gone) and by the
        stale-subscription watchdog (transport is still up but the server has
        dropped this subscription). Client handles are preserved so existing
        notification routing keeps working.
        """
        if self._deleted:
            return
        self._recreate_count += 1
        saved_monitored_items: list[SubscriptionItemData] = [
            item for item in self._monitored_items.values() if item.server_handle is not None
        ]
        old_subscription_id = self.subscription_id
        self._monitored_items.clear()
        self.subscription_id = None
        # Reset liveness clock so the watchdog doesn't immediately flag the
        # newly-recreated subscription before the first publish arrives.
        self.last_publish_at = time.monotonic()

        if old_subscription_id is not None and isinstance(self.server, UaSession):
            # Drop the dead callback registration. Server-side delete is best
            # effort and may fail (BadNoSubscription / BadSessionClosed) — we
            # don't care, the local cleanup is what matters here.
            self.server._subscription_callbacks.pop(old_subscription_id, None)
            try:
                await self.server.delete_subscriptions([old_subscription_id])
            except Exception:
                self.logger.debug("best-effort delete of old sub %s failed", old_subscription_id, exc_info=True)

        await self._create(SubscriptionEvent.RECREATED)

        if not saved_monitored_items:
            return

        mirs: list[ua.MonitoredItemCreateRequest] = []
        for item in saved_monitored_items:
            if item.node is None or item.attribute is None:
                self.logger.warning("Skipping monitored item with missing fields during recreate")
                continue
            rv = ua.ReadValueId()
            rv.NodeId = item.node.nodeid
            rv.AttributeId = item.attribute
            rv.IndexRange = item.index_range
            mparams = ua.MonitoringParameters()
            mparams.ClientHandle = item.client_handle
            mparams.SamplingInterval = item.sampling_interval
            mparams.QueueSize = item.queuesize
            mparams.DiscardOldest = item.discard_oldest
            if item.mfilter is not None:
                mparams.Filter = item.mfilter
            mir = ua.MonitoredItemCreateRequest()
            mir.ItemToMonitor = rv
            mir.MonitoringMode = item.monitoring_mode
            mir.RequestedParameters = mparams
            mirs.append(mir)
            # Restore the entry into _monitored_items so that any notifications
            # arriving between create_monitored_items and its server response are
            # still routed correctly.
            self._monitored_items[item.client_handle] = item

        if not mirs:
            return
        params = ua.CreateMonitoredItemsParameters()
        params.SubscriptionId = self._created_subscription_id()
        params.ItemsToCreate = mirs
        params.TimestampsToReturn = ua.TimestampsToReturn.Both
        try:
            results = await self.server.create_monitored_items(params)
        except ServiceError as e:
            raise ua.UaStatusCodeError(e.code)
        for idx, result in enumerate(results):
            mi = params.ItemsToCreate[idx]
            assert mi.RequestedParameters.ClientHandle is not None
            restored_item = self._monitored_items.get(mi.RequestedParameters.ClientHandle)
            if restored_item is None:
                continue
            if not result.StatusCode.is_good():
                self.logger.warning(
                    "Failed to re-create monitored item (client_handle=%s): %s",
                    mi.RequestedParameters.ClientHandle,
                    result.StatusCode,
                )
                del self._monitored_items[mi.RequestedParameters.ClientHandle]
                continue
            restored_item.server_handle = result.MonitoredItemId

    async def subscribe_data_change(
        self,
        node: Node,
        attr: ua.AttributeIds = ua.AttributeIds.Value,
        queuesize: int = 0,
        monitoring: ua.MonitoringMode = ua.MonitoringMode.Reporting,
        sampling_interval: float = 50.0,
    ) -> int:
        """
        Subscribe to data change events of a node, by default to its `Value` attribute.
        Return the handle to modify or cancel the monitored item; raise `UaStatusCodeError` if the server refuses it.

        :param queuesize: 0 or 1 for default queue size (shall be 1 - no queuing), n for FIFO queue
        """
        return await self._subscribe(node, attr, None, queuesize, monitoring, sampling_interval)

    async def subscribe_data_change_many(
        self,
        nodes: Sequence[Node],
        attr: ua.AttributeIds = ua.AttributeIds.Value,
        queuesize: int = 0,
        monitoring: ua.MonitoringMode = ua.MonitoringMode.Reporting,
        sampling_interval: float = 50.0,
    ) -> list[int | ua.UaStatusCodeError]:
        """
        Subscribe to data change events of several nodes in one request.
        Return one handle per node, or a `UaStatusCodeError` object for a node the server refused.
        """
        return await self._subscribe_many(nodes, attr, None, queuesize, monitoring, sampling_interval)

    async def subscribe_events(
        self,
        source: ua.NodeId = ua.NodeIds.Server,
        evtypes: Sequence[ua.NodeId] = (ua.NodeIds.BaseEventType,),
        queuesize: int = 0,
        where_clause_generation: bool = True,
    ) -> int:
        """
        Subscribe to the events of the given types that a node emits; most servers emit events only on the
        Server node. Return the handle to modify or cancel the monitored item.
        The events carry the fields `events.get_default_filter_from_event_type` selects; pass the filter of
        `events.get_filter_from_event_type` to `subscribe_events_with_filter` to get every field.

        :param queuesize: 0 for default queue size, 1 for minimum queue size, n for FIFO queue,
        MaxUInt32 for max queue size
        :param where_clause_generation: False to send no where clause; needed for TwinCAT and Codesys
        """
        if tuple(evtypes) == (ua.NodeIds.BaseEventType,):
            where_clause_generation = False
        nodes = [Node(self.server, evtype) for evtype in evtypes]
        evfilter = await get_default_filter_from_event_type(nodes, where_clause_generation)
        return await self.subscribe_events_with_filter(source, evfilter, queuesize)

    async def subscribe_events_with_filter(
        self, source: ua.NodeId, evfilter: ua.EventFilter, queuesize: int = 0
    ) -> int:
        """
        Subscribe to the events a node emits, selected and filtered by `evfilter`.
        Return the handle to modify or cancel the monitored item.
        """
        return await self._subscribe(Node(self.server, source), ua.AttributeIds.EventNotifier, evfilter, queuesize)

    async def subscribe_alarms_and_conditions(
        self,
        source: ua.NodeId = ua.NodeIds.Server,
        evtypes: Sequence[ua.NodeId] = (ua.NodeIds.ConditionType,),
        queuesize: int = 0,
        where_clause_generation: bool = True,
    ) -> int:
        """
        Subscribe to the alarm and condition events of the given types that a node emits.
        Return the handle to modify or cancel the monitored item.
        """
        return await self.subscribe_events(source, evtypes, queuesize, where_clause_generation)

    async def subscribe_alarms_and_conditions_with_filter(
        self, source: ua.NodeId, evfilter: ua.EventFilter, queuesize: int = 0
    ) -> int:
        """
        Subscribe to the alarm and condition events a node emits, selected and filtered by `evfilter`.
        Return the handle to modify or cancel the monitored item.
        """
        return await self.subscribe_events_with_filter(source, evfilter, queuesize)

    async def _subscribe(
        self,
        node: Node,
        attr: ua.AttributeIds = ua.AttributeIds.Value,
        mfilter: ua.MonitoringFilter | None = None,
        queuesize: int = 0,
        monitoring: ua.MonitoringMode = ua.MonitoringMode.Reporting,
        sampling_interval: float = 0.0,
    ) -> int:
        require_type(
            node, Node, "node", "pass one Node, or a list to subscribe_data_change_many or deadband_monitor_many"
        )
        result = (await self._subscribe_many([node], attr, mfilter, queuesize, monitoring, sampling_interval))[0]
        if isinstance(result, ua.UaStatusCodeError):
            raise result
        return result

    async def _subscribe_many(
        self,
        nodes: Sequence[Node],
        attr: ua.AttributeIds = ua.AttributeIds.Value,
        mfilter: ua.MonitoringFilter | None = None,
        queuesize: int = 0,
        monitoring: ua.MonitoringMode = ua.MonitoringMode.Reporting,
        sampling_interval: float = 0.0,
    ) -> list[int | ua.UaStatusCodeError]:
        mirs = [
            self._make_monitored_item_request(node, attr, mfilter, queuesize, monitoring, sampling_interval)
            for node in nodes
        ]
        return [
            ua.UaStatusCodeError(mid.value) if isinstance(mid, ua.StatusCode) else mid
            for mid in await self.create_monitored_items(mirs)
        ]

    def _make_monitored_item_request(
        self,
        node: Node,
        attr: ua.AttributeIds,
        mfilter: ua.MonitoringFilter | None,
        queuesize: int,
        monitoring: ua.MonitoringMode,
        sampling_interval: float,
    ) -> ua.MonitoredItemCreateRequest:
        rv = ua.ReadValueId()
        rv.NodeId = node.nodeid
        rv.AttributeId = attr
        # rv.IndexRange //We leave it null, then the entire array is returned
        mparams = ua.MonitoringParameters()
        self._client_handle += 1
        mparams.ClientHandle = self._client_handle
        mparams.SamplingInterval = sampling_interval
        mparams.QueueSize = queuesize
        mparams.DiscardOldest = True
        if mfilter:
            mparams.Filter = mfilter
        mir = ua.MonitoredItemCreateRequest()
        mir.ItemToMonitor = rv
        mir.MonitoringMode = monitoring
        mir.RequestedParameters = mparams
        return mir

    async def create_monitored_items(
        self, monitored_items: Iterable[ua.MonitoredItemCreateRequest]
    ) -> list[int | ua.StatusCode]:
        """
        low level method to have full control over subscription parameters.
        Client handle must be unique since it will be used as key for internal registration of data.
        """
        monitored_items = list(monitored_items)
        recreate_count = self._recreate_count
        params = ua.CreateMonitoredItemsParameters()
        params.SubscriptionId = self._created_subscription_id()
        params.ItemsToCreate = monitored_items
        params.TimestampsToReturn = ua.TimestampsToReturn.Both
        # insert monitored item into map to avoid notification arrive before result return
        # server_handle is left as None in purpose as we don't get it yet.
        for mi in monitored_items:
            data = SubscriptionItemData()
            data.client_handle = mi.RequestedParameters.ClientHandle
            data.node = Node(self.server, mi.ItemToMonitor.NodeId)
            data.attribute = mi.ItemToMonitor.AttributeId
            data.index_range = mi.ItemToMonitor.IndexRange
            # TODO: Either use the filter from request or from response.
            #  Here it uses from request, in modify it uses from response
            data.mfilter = mi.RequestedParameters.Filter
            data.queuesize = mi.RequestedParameters.QueueSize
            data.discard_oldest = mi.RequestedParameters.DiscardOldest
            data.monitoring_mode = mi.MonitoringMode
            data.sampling_interval = mi.RequestedParameters.SamplingInterval
            self._monitored_items[mi.RequestedParameters.ClientHandle] = data
        try:
            results = await self.server.create_monitored_items(params)
        except ServiceError as e:
            self._forget_monitored_items(params.ItemsToCreate, recreate_count)
            raise ua.UaStatusCodeError(e.code)
        except Exception:
            self._forget_monitored_items(params.ItemsToCreate, recreate_count)
            raise

        if recreate_count != self._recreate_count:
            self._forget_monitored_items(params.ItemsToCreate, recreate_count)
            raise ua.UaStatusCodeError(ua.StatusCodes.BadSubscriptionIdInvalid)
        mids: list[int | ua.StatusCode] = []
        # process result, add server_handle, or remove it if failed
        for idx, result in enumerate(results):
            mi = params.ItemsToCreate[idx]
            if not result.StatusCode.is_good():
                del self._monitored_items[mi.RequestedParameters.ClientHandle]
                mids.append(result.StatusCode)
                continue
            data = self._monitored_items[mi.RequestedParameters.ClientHandle]
            data.server_handle = result.MonitoredItemId
            mids.append(result.MonitoredItemId)
        return mids

    def _forget_monitored_items(self, requests: list[ua.MonitoredItemCreateRequest], recreate_count: int) -> None:
        if recreate_count != self._recreate_count:
            return
        for mi in requests:
            self._monitored_items.pop(mi.RequestedParameters.ClientHandle, None)

    async def unsubscribe(self, handle: int) -> None:
        """
        Delete the monitored item of a handle returned while subscribing; raise `UaStatusCodeError` on failure.
        Deleting the subscription deletes its monitored items too.
        """
        require_type(handle, int, "handle", "pass one handle, or a list to unsubscribe_many")
        (await self.unsubscribe_many([handle]))[0].check()

    async def unsubscribe_many(self, handles: Sequence[int | ua.UaStatusCodeError]) -> list[ua.StatusCode]:
        """
        Delete the monitored items of several handles in one request and return the status of each.
        Takes the result of a `_many` subscribe call as is: a `UaStatusCodeError` item is skipped
        and its own status code is returned at its position.
        """
        valid_handles = [handle for handle in handles if isinstance(handle, int)]
        deleted = iter(await self._delete_monitored_items(valid_handles))
        return [
            ua.StatusCode(handle.code) if isinstance(handle, ua.UaStatusCodeError) else next(deleted)
            for handle in handles
        ]

    async def _delete_monitored_items(self, handles: list[int]) -> list[ua.StatusCode]:
        if not handles:
            return []
        params = ua.DeleteMonitoredItemsParameters()
        params.SubscriptionId = self._created_subscription_id()
        params.MonitoredItemIds = handles
        try:
            results = await self.server.delete_monitored_items(params)
        except ServiceError as e:
            raise ua.UaStatusCodeError(e.code)
        handle_map = {v.server_handle: k for k, v in self._monitored_items.items()}
        for handle in handles:
            if handle in handle_map:
                del self._monitored_items[handle_map[handle]]
        return results

    async def modify_monitored_item(
        self, handle: int, new_samp_time: float, new_queuesize: int = 0, mod_filter_val: int = -1
    ) -> ua.MonitoredItemModifyResult:
        """
        Modify a monitored item; raise `UaStatusCodeError` if the server refuses the change.
        :param handle: Handle returned when originally subscribing
        :param new_samp_time: New wanted sample time
        :param new_queuesize: New wanted queuesize, default is 0
        :param mod_filter_val: New deadband filter value: a percentage if the item was subscribed with
            a percentage deadband, an absolute value otherwise
        """
        item_to_change = next((item for item in self._monitored_items.values() if item.server_handle == handle), None)
        if item_to_change is None:
            raise ValueError(f"The monitored item with handle {handle} was not found.")
        if mod_filter_val is None:
            mod_filter = None
        elif mod_filter_val < 0:
            mod_filter = item_to_change.mfilter
        elif getattr(item_to_change.mfilter, "DeadbandType", None) == ua.DeadbandType.Percent:
            mod_filter = _deadband_filter(mod_filter_val, ua.DeadbandType.Percent)
        else:
            mod_filter = _deadband_filter(mod_filter_val, ua.DeadbandType.Absolute)
        modif_item = ua.MonitoredItemModifyRequest()
        modif_item.MonitoredItemId = handle
        modif_item.RequestedParameters = self._modify_monitored_item_request(
            new_queuesize, new_samp_time, mod_filter, item_to_change.client_handle
        )
        params = ua.ModifyMonitoredItemsParameters()
        params.SubscriptionId = self._created_subscription_id()
        params.ItemsToModify.append(modif_item)
        try:
            results = await self.server.modify_monitored_items(params)
        except ServiceError as e:
            raise ua.UaStatusCodeError(e.code)
        result = results[0]
        result.StatusCode.check()
        item_to_change.mfilter = mod_filter
        item_to_change.queuesize = new_queuesize
        item_to_change.sampling_interval = new_samp_time
        return result

    def _modify_monitored_item_request(
        self,
        new_queuesize: int,
        new_samp_time: float,
        mod_filter: ua.MonitoringFilter | ua.ExtensionObject | None,
        client_handle: int,
    ) -> ua.MonitoringParameters:
        req_params = ua.MonitoringParameters()
        req_params.ClientHandle = client_handle
        req_params.QueueSize = new_queuesize
        req_params.Filter = ua.ExtensionObject() if mod_filter is None else mod_filter
        req_params.SamplingInterval = new_samp_time
        return req_params

    async def deadband_monitor(
        self,
        var: Node,
        deadband_val: float,
        deadbandtype: int = 1,
        queuesize: int = 0,
        attr: ua.AttributeIds = ua.AttributeIds.Value,
    ) -> int:
        """
        Subscribe to data changes of a variable that exceed a deadband.
        Return the handle to modify or cancel the monitored item; raise `UaStatusCodeError` if the server refuses it.

        :param deadband_val: absolute value, or 0 to 100 for a percentage deadband
        :param deadbandtype: 1 for an absolute deadband, 2 for a percentage deadband
        """
        return await self._subscribe(var, attr, _deadband_filter(deadband_val, deadbandtype), queuesize)

    async def deadband_monitor_many(
        self,
        variables: Sequence[Node],
        deadband_val: float,
        deadbandtype: int = 1,
        queuesize: int = 0,
        attr: ua.AttributeIds = ua.AttributeIds.Value,
    ) -> list[int | ua.UaStatusCodeError]:
        """
        Subscribe to data changes of several variables that exceed a deadband, in one request.
        Return one handle per variable, or a `UaStatusCodeError` object for a variable the server refused.
        """
        return await self._subscribe_many(variables, attr, _deadband_filter(deadband_val, deadbandtype), queuesize)

    async def set_monitoring_mode(self, monitoring: ua.MonitoringMode) -> list[ua.uatypes.StatusCode]:
        """
        The monitoring mode parameter is used
        to enable/disable the sampling of MonitoredItems
        (Samples don't queue on the server side)

        :param monitoring: The monitoring mode to apply
        :return: Return a Set Monitoring Mode Result
        """
        if not isinstance(self.server, UaSession):
            raise ua.uaerrors.UaError(f"set_monitoring_mode() is not supported in {self.server}.")
        items = [mi for mi in self._monitored_items.values() if mi.server_handle is not None]

        params = ua.SetMonitoringModeParameters()
        params.SubscriptionId = self._created_subscription_id()
        params.MonitoredItemIds = [mi.server_handle for mi in items if mi.server_handle is not None]
        params.MonitoringMode = monitoring
        results = await self.server.set_monitoring_mode(params)
        for item, result in zip(items, results):
            if result.is_good():
                item.monitoring_mode = monitoring
        return results

    async def set_publishing_mode(self, publishing: bool) -> list[ua.uatypes.StatusCode]:
        """
        Disable publishing of NotificationMessages for the subscription,
        but doesn't discontinue the sending of keep-alive Messages,
        nor change the monitoring mode.

        :param publishing: The publishing mode to apply
        :return: Return a Set Publishing Mode Result
        """
        self.logger.info("set_publishing_mode")
        if not isinstance(self.server, UaSession):
            raise ua.uaerrors.UaError(f"set_publishing_mode() is not supported in {self.server}.")
        if self.subscription_id is None:
            raise ua.uaerrors.UaError("set_publishing_mode() called before subscription was created on the server.")
        params = ua.SetPublishingModeParameters()
        params.SubscriptionIds = [self.subscription_id]
        params.PublishingEnabled = publishing
        result = await self.server.set_publishing_mode(params)
        if result[0].is_good():
            self.parameters.PublishingEnabled = publishing
        return result


def _deadband_filter(deadband_val: float, deadbandtype: int) -> ua.DataChangeFilter:
    return ua.DataChangeFilter(
        Trigger=ua.DataChangeTrigger.StatusValue, DeadbandType=deadbandtype, DeadbandValue=deadband_val
    )
