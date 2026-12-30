from __future__ import annotations

import asyncio
import dataclasses
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from asyncua import ua
from asyncua.common.events import get_filter_from_event_type
from asyncua.common.subscription import DataChangeNotif, Subscription, SubscriptionHandler
from asyncua.ua.ua_binary import Primitives, test_bit

from ..common.utils import Buffer

if TYPE_CHECKING:
    from asyncua.common.events import Event
    from asyncua.common.node import Node

    from .internal_server import InternalServer

_logger = logging.getLogger(__name__)


def with_source_timestamp(datavalue: ua.DataValue) -> ua.DataValue:
    """
    History is indexed by SourceTimestamp, but clients may write values without one.
    Fall back to ServerTimestamp, then to now. Returns a copy, the original is untouched.
    """
    if datavalue.SourceTimestamp is not None:
        return datavalue
    return dataclasses.replace(datavalue, SourceTimestamp=datavalue.ServerTimestamp or datetime.now(UTC))


def _source_timestamp(datavalue: ua.DataValue) -> datetime:
    if datavalue.SourceTimestamp is None:
        raise ValueError("Historized DataValue has no SourceTimestamp")
    return datavalue.SourceTimestamp


class UaNodeAlreadyHistorizedError(ua.UaError):
    pass


class HistoryStorageInterface:
    """
    Interface of a history backend.
    Must be implemented by backends
    """

    def __init__(self, max_history_data_response_size: int = 10000) -> None:
        self.max_history_data_response_size = max_history_data_response_size

    async def init(self) -> None:
        """
        Async. initialization.
        Has to be called once after creation.
        """
        raise NotImplementedError

    async def new_historized_node(self, node_id: ua.NodeId, period: timedelta | None, count: int = 0) -> None:
        """
        Called when a new node is to be historized
        Returns None
        """
        raise NotImplementedError

    async def save_node_value(self, node_id: ua.NodeId, datavalue: ua.DataValue) -> None:
        """
        Called when the value of a historized node has changed and should be saved in history
        Returns None
        """
        raise NotImplementedError

    async def read_node_history(
        self,
        node_id: ua.NodeId,
        start: datetime | None,
        end: datetime | None,
        nb_values: int,
    ) -> tuple[list[ua.DataValue], datetime | None]:
        """
        Called when a client make a history read request for a node
        if start or end is missing then nb_values is used to limit query
        nb_values is the max number of values to read. Ignored if 0
        Start time and end time are inclusive
        Returns a list of DataValues and a continuation point which
        is None if all nodes are read or the SourceTimeStamp of the last rejected DataValue
        """
        raise NotImplementedError

    async def new_historized_event(
        self,
        source_id: ua.NodeId,
        evtypes: list[Node],
        period: timedelta | None,
        count: int = 0,
    ) -> None:
        """
        Called when historization of events is enabled on server side
        Returns None
        """
        raise NotImplementedError

    async def save_event(self, event: Event) -> None:
        """
        Called when a new event has been generated ans should be saved in history
        Returns None
        """
        raise NotImplementedError

    async def read_event_history(
        self,
        source_id: ua.NodeId,
        start: datetime | None,
        end: datetime | None,
        nb_values: int,
        evfilter: ua.EventFilter,
    ) -> tuple[list[Event], datetime | None]:
        """
        Called when a client make a history read request for events
        Start time and end time are inclusive
        Returns a list of Events and a continuation point which
        is None if all events are read or the SourceTimeStamp of the last rejected event
        """
        raise NotImplementedError

    async def stop(self) -> None:
        """
        Called when the server shuts down
        Can be used to close database connections etc.
        """
        raise NotImplementedError


class HistoryDict(HistoryStorageInterface):
    """
    Very minimal history backend storing data in memory using a Python dictionary
    """

    def __init__(self, max_history_data_response_size: int = 10000) -> None:
        self.max_history_data_response_size = max_history_data_response_size
        self._datachanges: dict[ua.NodeId, list[ua.DataValue]] = {}
        self._datachanges_period: dict[ua.NodeId, tuple[timedelta | None, int]] = {}
        self._events: dict[ua.NodeId, list[Event]] = {}
        self._events_periods: dict[ua.NodeId, tuple[timedelta | None, int]] = {}

    async def init(self) -> None:
        pass

    async def new_historized_node(self, node_id: ua.NodeId, period: timedelta | None, count: int = 0) -> None:
        if node_id in self._datachanges:
            raise UaNodeAlreadyHistorizedError(node_id)
        self._datachanges[node_id] = []
        self._datachanges_period[node_id] = period, count

    async def save_node_value(self, node_id: ua.NodeId, datavalue: ua.DataValue) -> None:
        data = self._datachanges[node_id]
        period, count = self._datachanges_period[node_id]
        data.append(with_source_timestamp(datavalue))
        now = datetime.now(UTC)
        if period:
            while len(data) and now - _source_timestamp(data[0]) > period:
                data.pop(0)
        if count and len(data) > count:
            data.pop(0)

    async def read_node_history(
        self,
        node_id: ua.NodeId,
        start: datetime | None,
        end: datetime | None,
        nb_values: int,
    ) -> tuple[list[ua.DataValue], datetime | None]:
        cont = None
        if node_id not in self._datachanges:
            _logger.warning("Error attempt to read history for a node which is not historized")
            return [], cont
        if start is None:
            start = ua.get_win_epoch()
        if end is None:
            end = ua.get_win_epoch()
        if start == ua.get_win_epoch():
            results = [
                dv
                for dv in reversed(self._datachanges[node_id])
                if end == ua.get_win_epoch() or _source_timestamp(dv) <= end
            ]
        elif end == ua.get_win_epoch():
            results = [dv for dv in self._datachanges[node_id] if start <= _source_timestamp(dv)]
        elif start > end:
            results = [dv for dv in reversed(self._datachanges[node_id]) if end <= _source_timestamp(dv) <= start]

        else:
            results = [dv for dv in self._datachanges[node_id] if start <= _source_timestamp(dv) <= end]

        if nb_values and len(results) > nb_values:
            results = results[:nb_values]

        if len(results) > self.max_history_data_response_size:
            cont = results[self.max_history_data_response_size].SourceTimestamp
            results = results[: self.max_history_data_response_size]
        return results, cont

    async def new_historized_event(
        self, source_id: ua.NodeId, evtypes: list[Node], period: timedelta | None, count: int = 0
    ) -> None:
        self._events.setdefault(source_id, [])
        self._events_periods[source_id] = period, count

    async def save_event(self, event: Event) -> None:
        if event.emitting_node not in self._events:
            self._events[event.emitting_node] = []
        evts = self._events[event.emitting_node]
        evts = self._events[event.emitting_node]
        evts.append(event)
        period, count = self._events_periods[event.emitting_node]
        now = datetime.now(UTC)
        if period:
            while len(evts) and now - evts[0].Time > period:
                evts.pop(0)
        if count and len(evts) > count:
            evts.pop(0)

    async def read_event_history(
        self,
        source_id: ua.NodeId,
        start: datetime | None,
        end: datetime | None,
        nb_values: int,
        evfilter: ua.EventFilter,
    ) -> tuple[list[Event], datetime | None]:
        cont = None
        if source_id not in self._events:
            _logger.warning(
                "Error attempt to read event history for node %s which does not historize events",
                source_id,
            )
            return [], cont
        if start is None:
            start = ua.get_win_epoch()
        if end is None:
            end = ua.get_win_epoch()
        if start == ua.get_win_epoch():
            results = [ev for ev in reversed(self._events[source_id]) if end == ua.get_win_epoch() or ev.Time <= end]
        elif end == ua.get_win_epoch():
            results = [ev for ev in self._events[source_id] if start <= ev.Time]
        elif start > end:
            results = [ev for ev in reversed(self._events[source_id]) if end <= ev.Time <= start]

        else:
            results = [ev for ev in self._events[source_id] if start <= ev.Time <= end]

        if nb_values and len(results) > nb_values:
            results = results[:nb_values]

        if len(results) > self.max_history_data_response_size:
            cont = results[self.max_history_data_response_size].Time
            results = results[: self.max_history_data_response_size]
        return results, cont

    async def stop(self) -> None:
        pass


class SubHandler:
    def __init__(self, storage: HistoryStorageInterface, event_sources: dict[int, ua.NodeId] | None = None) -> None:
        self.storage = storage
        self.event_sources = {} if event_sources is None else event_sources
        self.datachange_task: asyncio.Task[None] | None = None
        self.event_task: asyncio.Task[None] | None = None

    def datachange_notification(self, node: Node, val: Any, data: DataChangeNotif) -> None:
        self.datachange_task = asyncio.create_task(self.storage.save_node_value(node.nodeid, data.monitored_item.Value))

    def event_notification(self, event: Event) -> None:
        source = None if event.server_handle is None else self.event_sources.get(event.server_handle)
        if source is not None:
            event.emitting_node = source
        self.event_task = asyncio.create_task(self.storage.save_event(event))


class HistoryManager:
    def __init__(self, iserver: InternalServer) -> None:
        self.iserver = iserver
        self.storage: HistoryStorageInterface = HistoryDict()
        self._sub: Subscription | None = None
        self._handlers: dict[Node, Any] = {}
        self._event_sources: dict[int, ua.NodeId] = {}

    async def init(self) -> None:
        await self.storage.init()

    def set_storage(self, storage: HistoryStorageInterface) -> None:
        """
        set the desired HistoryStorageInterface which History Manager will use for historizing
        """
        self.storage = storage

    async def _create_subscription(self, handler: SubscriptionHandler) -> Subscription:
        params = ua.CreateSubscriptionParameters()
        params.RequestedPublishingInterval = 10
        params.RequestedLifetimeCount = 3000
        params.RequestedMaxKeepAliveCount = 10000
        params.MaxNotificationsPerPublish = 0
        params.PublishingEnabled = True
        params.Priority = 0
        subscription = Subscription(self.iserver.isession, params, handler)
        await subscription.init()
        return subscription

    async def historize_data_change(
        self, node: Node, period: timedelta | None = timedelta(days=7), count: int = 0
    ) -> None:
        """
        Subscribe to the nodes' data changes and store the data in the active storage.
        """
        if not self._sub:
            self._sub = await self._create_subscription(SubHandler(self.storage, self._event_sources))
        if node in self._handlers:
            raise ua.UaError(f"Node {node} is already historized")
        await self.storage.new_historized_node(node.nodeid, period, count)
        handler = await self._sub.subscribe_data_change(node)
        self._handlers[node] = handler

    async def historize_event(self, source: Node, period: timedelta | None = timedelta(days=7), count: int = 0) -> None:
        """
        Subscribe to the source nodes' events and store the data in the active storage.

        SQL Implementation
        The default is to historize every event type the source generates,
        custom event properties are included. At
        this time there is no way to historize a specific event type. The user software can filter
        out events which are not desired when reading.
        """
        if not self._sub:
            self._sub = await self._create_subscription(SubHandler(self.storage, self._event_sources))
        if source in self._handlers:
            raise ua.UaError(f"Events from {source} are already historized")

        # get list of all event types that the source node generates;
        # change this to only historize specific events
        event_types = await source.get_referenced_nodes(ua.NodeIds.GeneratesEvent)

        await self.storage.new_historized_event(source.nodeid, event_types, period, count)

        evfilter = await get_filter_from_event_type(event_types)
        handler = await self._sub.subscribe_events_with_filter(source.nodeid, evfilter)
        self._handlers[source] = handler
        self._event_sources[handler] = source.nodeid

    async def dehistorize(self, node: Node) -> None:
        """
        Remove subscription to the node/source which is being historized

        SQL Implementation
        Only the subscriptions is removed. The historical data remains.
        """
        if node in self._handlers and self._sub is not None:
            await self._sub.unsubscribe(self._handlers[node])
            self._event_sources.pop(self._handlers[node], None)
            del self._handlers[node]
        else:
            _logger.error("History Manager isn't subscribed to %s", node)

    async def read_history(self, params: ua.HistoryReadParameters) -> list[ua.HistoryReadResult]:
        """
        Read history for a node
        This is the part AttributeService, but implemented as its own service
        since it requires more logic than other attribute service methods
        """
        results = []

        for rv in params.NodesToRead:
            res = await self._read_history(params.HistoryReadDetails, rv)
            results.append(res)
        return results

    async def _read_history(
        self, details: ua.ExtensionObjectField[ua.HistoryReadDetails], rv: ua.HistoryReadValueId
    ) -> ua.HistoryReadResult:
        """
        determine if the history read is for a data changes or events;
        then read the history for that node
        """
        result = ua.HistoryReadResult()
        if isinstance(details, ua.ReadRawModifiedDetails):
            if not self._is_historized(rv.NodeId):
                result.StatusCode = ua.StatusCode(ua.StatusCodes.BadHistoryOperationUnsupported)
                return result
            if details.IsReadModified:
                result.HistoryData = ua.HistoryModifiedData()
                # we do not support modified history by design so we return what we have
            else:
                result.HistoryData = ua.HistoryData()
            dv, cont = await self._read_datavalue_history(rv, details)
            result.HistoryData.DataValues = dv
            result.ContinuationPoint = cont

        elif isinstance(details, ua.ReadEventDetails):
            result.HistoryData = ua.HistoryEvent()
            # FIXME: filter is a cumbersome type, maybe transform it something easier
            # to handle for storage
            ev, cont = await self._read_event_history(rv, details)
            result.HistoryData.Events = ev
            result.ContinuationPoint = cont

        else:
            # we do not currently support the other types, clients can process data themselves
            result.StatusCode = ua.StatusCode(ua.StatusCodes.BadNotImplemented)
        return result

    def _is_historized(self, nodeid: ua.NodeId) -> bool:
        return any(node.nodeid == nodeid for node in self._handlers) or self._is_marked_historizing(nodeid)

    def _is_marked_historizing(self, nodeid: ua.NodeId) -> bool:
        aspace = self.iserver.aspace
        historizing = aspace.read_attribute_value(nodeid, ua.AttributeIds.Historizing)
        if historizing.Value is not None and historizing.Value.Value is True:
            return True
        access_level = aspace.read_attribute_value(nodeid, ua.AttributeIds.AccessLevel)
        if access_level.Value is None or not isinstance(access_level.Value.Value, int):
            return False
        return bool(test_bit(access_level.Value.Value, ua.AccessLevel.HistoryRead))

    @staticmethod
    def _get_time_range(
        rv: ua.HistoryReadValueId, details: ua.ReadRawModifiedDetails | ua.ReadEventDetails
    ) -> tuple[datetime | None, datetime | None]:
        """
        Without a start time history is read backwards from the end time,
        so the next page then ends at the continuation point instead of starting there
        """
        starttime, endtime = details.StartTime, details.EndTime
        if rv.ContinuationPoint:
            # Spec says we should ignore details if cont point is present
            # but they also say we can use cont point as timestamp to enable stateless
            # implementation. This is contradictory, so we assume details is
            # send correctly with continuation point
            cont_time = Primitives.DateTime.unpack(Buffer(rv.ContinuationPoint))
            if starttime is None or starttime == ua.get_win_epoch():
                endtime = cont_time
            else:
                starttime = cont_time
        return starttime, endtime

    async def _read_datavalue_history(
        self, rv: ua.HistoryReadValueId, details: ua.ReadRawModifiedDetails
    ) -> tuple[list[ua.DataValue], bytes | None]:
        starttime, endtime = self._get_time_range(rv, details)

        dv, cont_time = await self.storage.read_node_history(rv.NodeId, starttime, endtime, details.NumValuesPerNode)
        cont = Primitives.DateTime.pack(cont_time) if cont_time else None
        # rv.IndexRange
        # rv.DataEncoding # xml or binary, seems spec say we can ignore that one
        return dv, cont

    async def _read_event_history(
        self, rv: ua.HistoryReadValueId, details: ua.ReadEventDetails
    ) -> tuple[list[ua.HistoryEventFieldList], bytes | None]:
        starttime, endtime = self._get_time_range(rv, details)

        evts, cont_time = await self.storage.read_event_history(
            rv.NodeId, starttime, endtime, details.NumValuesPerNode, details.Filter
        )
        results = []
        for ev in evts:
            field_list = ua.HistoryEventFieldList()
            field_list.EventFields = ev.to_event_fields(details.Filter.SelectClauses)
            results.append(field_list)
        cont = Primitives.DateTime.pack(cont_time) if cont_time else None
        return results, cont

    def update_history(self, params: ua.HistoryUpdateParameters) -> list[ua.HistoryUpdateResult]:
        """
        Update history for a node
        This is the part AttributeService, but implemented as its own service
        since it requires more logic than other attribute service methods
        """
        results: list[ua.HistoryUpdateResult] = []
        for _ in params.HistoryUpdateDetails:
            result = ua.HistoryUpdateResult()
            # we do not accept to rewrite history
            result.StatusCode = ua.StatusCode(ua.StatusCodes.BadNotWritable)
            results.append(result)
        return results

    async def stop(self) -> None:
        """
        call stop methods of active storage interface whenever the server is stopped
        """
        return await self.storage.stop()
