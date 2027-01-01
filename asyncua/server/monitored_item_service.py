"""
server side implementation of a subscription object
"""

from __future__ import annotations

import copy
import logging
import uuid
from collections.abc import Callable
from datetime import datetime
from logging import Logger
from typing import TYPE_CHECKING, Any

from asyncua import ua
from asyncua.server.index_range import IndexRangeError, parse_index_range, read_index_range
from asyncua.ua.ua_binary import test_bit

from .address_space import AddressSpace

if TYPE_CHECKING:
    from asyncua.common.events import Event

    from .internal_subscription import InternalSubscription


_HAS_PROPERTY = ua.NodeId(ua.ObjectIds.HasProperty)
_EU_RANGE = ua.QualifiedName("EURange", 0)
_IMMUTABLE_TYPES = frozenset({bool, int, float, str, bytes, datetime, uuid.UUID})


def _snapshot_datavalue(dv: ua.DataValue) -> ua.DataValue:
    """
    Return a copy of a DataValue that later changes to the original cannot reach.
    """
    variant = dv.Value
    if type(variant) is not ua.Variant or variant.Dimensions is not None:
        return copy.deepcopy(dv)
    value = variant.Value
    if type(value) is list and _IMMUTABLE_TYPES.issuperset(map(type, value)):
        value = value.copy()
    elif type(value) not in _IMMUTABLE_TYPES:
        return copy.deepcopy(dv)
    status = dv.StatusCode
    snapshot = ua.DataValue(
        ua.Variant(value, variant.VariantType, None, variant.is_array),
        None if status is None else ua.StatusCode(status.value),
        dv.SourceTimestamp,
        dv.ServerTimestamp,
        dv.SourcePicoseconds,
        dv.ServerPicoseconds,
    )
    snapshot.Encoding = dv.Encoding
    return snapshot


class MonitoredItemData:
    def __init__(self) -> None:
        self.client_handle: int = 0
        self.callback_handle: int | None = None
        self.monitored_item_id: int | None = None
        self.mode: ua.MonitoringMode | None = None
        self.read_value_id: ua.ReadValueId | None = None
        self.filter: Any = None
        self.mvalue = MonitoredItemValues()
        self.where_clause_evaluator: WhereClauseEvaluator | None = None
        self.queue_size: int = 0


class MonitoredItemValues:
    def __init__(self) -> None:
        self.current_dvalue: ua.DataValue | None = None
        self.old_dvalue: ua.DataValue | None = None

    def set_current_datavalue(self, cur_val: ua.DataValue) -> None:
        self.current_dvalue = _snapshot_datavalue(cur_val)

    def mark_current_as_reported(self) -> None:
        self.old_dvalue = self.current_dvalue

    def get_current_datavalue(self) -> ua.DataValue | None:
        return self.current_dvalue

    def get_old_datavalue(self) -> ua.DataValue | None:
        return self.old_dvalue


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _absolute_deadband_exceeded(old: Any, new: Any, deadband: float) -> bool:
    if isinstance(old, list) and isinstance(new, list):
        return len(old) != len(new) or any(_absolute_deadband_exceeded(o, n, deadband) for o, n in zip(old, new))
    if _is_number(old) and _is_number(new):
        return abs(new - old) > deadband
    return bool(old != new)


ReadDenial = Callable[[ua.ReadValueId], int | None]


class MonitoredItemService:
    """
    Implements monitored item service for one subscription
    """

    def __init__(self, isub: "InternalSubscription", aspace: AddressSpace) -> None:
        self.logger = logging.getLogger(f"{__name__}.{isub.data.SubscriptionId}")
        self.isub: "InternalSubscription" = isub
        self.aspace: AddressSpace = aspace
        self._monitored_items: dict[int, MonitoredItemData] = {}
        self._monitored_events: dict[ua.NodeId, list[int]] = {}
        self._monitored_datachange: dict[int, int] = {}
        self._monitored_item_counter = 111

    def __str__(self) -> str:
        return f"MonitoredItemService({self.isub.data.SubscriptionId})"

    def monitored_item_ids(self) -> list[int]:
        return list(self._monitored_items)

    async def create_monitored_items(
        self, params: ua.CreateMonitoredItemsParameters, read_denial: ReadDenial | None = None
    ) -> list[ua.MonitoredItemCreateResult]:
        results: list[ua.MonitoredItemCreateResult] = []
        for item in params.ItemsToCreate:
            if item.ItemToMonitor.AttributeId == ua.AttributeIds.EventNotifier:
                result = self._create_events_monitored_item(item)
            else:
                result = await self._create_data_change_monitored_item(item, read_denial)
            results.append(result)
        return results

    def modify_monitored_items(self, params: ua.ModifyMonitoredItemsParameters) -> list[ua.MonitoredItemModifyResult]:
        results: list[ua.MonitoredItemModifyResult] = []
        for item in params.ItemsToModify:
            results.append(self._modify_monitored_item(item))
        return results

    async def trigger_datachange(self, handle: int, nodeid: ua.NodeId, attr: int) -> None:
        self.logger.debug("triggering datachange for handle %s, nodeid %s, and attribute %s", handle, nodeid, attr)
        dv = self.aspace.read_attribute_value(nodeid, attr)
        await self.datachange_callback(handle, dv)

    def _modify_monitored_item(self, params: ua.MonitoredItemModifyRequest) -> ua.MonitoredItemModifyResult:
        result = ua.MonitoredItemModifyResult()
        mdata = self._monitored_items.get(params.MonitoredItemId)
        if mdata is None:
            result.StatusCode = ua.StatusCode(ua.StatusCodes.BadMonitoredItemIdInvalid)
            return result
        refusal = self._percent_deadband_refusal(params.RequestedParameters.Filter, mdata.read_value_id)
        if refusal is not None:
            result.StatusCode = ua.StatusCode(refusal)
            return result
        result.RevisedSamplingInterval = params.RequestedParameters.SamplingInterval
        result.RevisedQueueSize = self._revise_queue_size(params.RequestedParameters.QueueSize)
        if params.RequestedParameters.Filter is not None:
            mdata.filter = params.RequestedParameters.Filter
        mdata.queue_size = result.RevisedQueueSize
        return result

    def _commit_monitored_item(self, result: ua.MonitoredItemCreateResult, mdata: MonitoredItemData) -> None:
        if result.StatusCode.is_good():
            self._monitored_items[result.MonitoredItemId] = mdata

    def _make_monitored_item_common(
        self, params: ua.MonitoredItemCreateRequest
    ) -> tuple[ua.MonitoredItemCreateResult, MonitoredItemData]:
        result = ua.MonitoredItemCreateResult()
        result.RevisedSamplingInterval = self.isub.data.RevisedPublishingInterval
        result.RevisedQueueSize = self._revise_queue_size(params.RequestedParameters.QueueSize)
        self._monitored_item_counter += 1
        result.MonitoredItemId = self._monitored_item_counter
        self.logger.debug("Creating MonitoredItem with id %s", result.MonitoredItemId)
        mdata = MonitoredItemData()
        mdata.mode = params.MonitoringMode
        mdata.read_value_id = params.ItemToMonitor
        mdata.client_handle = params.RequestedParameters.ClientHandle
        mdata.monitored_item_id = result.MonitoredItemId
        mdata.queue_size = result.RevisedQueueSize
        mdata.filter = params.RequestedParameters.Filter
        return result, mdata

    def _revise_queue_size(self, requested: int) -> int:
        cap = self.isub.max_queue_size
        if requested == 0:
            return cap
        return min(int(requested), cap)

    def _create_events_monitored_item(self, params: ua.MonitoredItemCreateRequest) -> ua.MonitoredItemCreateResult:
        self.logger.info(
            "request to subscribe to events for node %s and attribute %s",
            params.ItemToMonitor.NodeId,
            params.ItemToMonitor.AttributeId,
        )

        result, mdata = self._make_monitored_item_common(params)
        if not isinstance(mdata.filter, ua.EventFilter):
            result.StatusCode = ua.StatusCode(ua.StatusCodes.BadFilterNotAllowed)
            return result
        node_id = params.ItemToMonitor.NodeId
        if node_id is None:
            result.StatusCode = ua.StatusCode(ua.StatusCodes.BadNodeIdInvalid)
            return result
        dv = self.aspace.read_attribute_value(node_id, ua.AttributeIds.EventNotifier)
        ev_notify_byte = dv.Value.Value if dv.Value is not None else None

        if ev_notify_byte is None or not test_bit(ev_notify_byte, ua.EventNotifier.SubscribeToEvents):
            result.StatusCode = ua.StatusCode(ua.StatusCodes.BadServiceUnsupported)
            return result
        mdata.where_clause_evaluator = WhereClauseEvaluator(self.logger, self.aspace, mdata.filter.WhereClause)
        self._commit_monitored_item(result, mdata)
        if params.ItemToMonitor.NodeId not in self._monitored_events:
            self._monitored_events[params.ItemToMonitor.NodeId] = []
        self._monitored_events[params.ItemToMonitor.NodeId].append(result.MonitoredItemId)
        return result

    async def _create_data_change_monitored_item(
        self, params: ua.MonitoredItemCreateRequest, read_denial: ReadDenial | None
    ) -> ua.MonitoredItemCreateResult:
        self.logger.info(
            "request to subscribe to datachange for node %s and attribute %s",
            params.ItemToMonitor.NodeId,
            params.ItemToMonitor.AttributeId,
        )

        result, mdata = self._make_monitored_item_common(params)
        if mdata.filter and not isinstance(mdata.filter, ua.uaprotocol_auto.DataChangeFilter):
            result.StatusCode = ua.StatusCode(ua.StatusCodes.BadFilterNotAllowed)
            return result
        denial = read_denial(params.ItemToMonitor) if read_denial is not None else None
        if denial is None and params.ItemToMonitor.NodeId in self.aspace:
            denial = self._percent_deadband_refusal(mdata.filter, params.ItemToMonitor)
        if denial is not None:
            result.StatusCode = ua.StatusCode(denial)
            return result
        if params.ItemToMonitor.IndexRange:
            try:
                parse_index_range(params.ItemToMonitor.IndexRange)
            except IndexRangeError as error:
                result.StatusCode = ua.StatusCode(error.code)
                return result
        result.StatusCode, handle = self.aspace.add_datachange_callback(
            params.ItemToMonitor.NodeId, params.ItemToMonitor.AttributeId, self.datachange_callback
        )

        self.logger.debug("adding callback return status %s and handle %s", result.StatusCode, handle)
        mdata.callback_handle = handle
        self._commit_monitored_item(result, mdata)
        if result.StatusCode.is_good():
            self._monitored_datachange[handle] = result.MonitoredItemId
            if mdata.mode == ua.MonitoringMode.Reporting:
                await self.trigger_datachange(handle, params.ItemToMonitor.NodeId, params.ItemToMonitor.AttributeId)
        return result

    async def set_monitoring_mode(self, mode: ua.MonitoringMode, ids: list[int]) -> list[ua.StatusCode]:
        self.logger.info("set monitoring mode to %s for items %s", mode, ids)
        results: list[ua.StatusCode] = []
        for mid in ids:
            results.append(await self._set_monitoring_mode(mode, mid))
        return results

    async def _set_monitoring_mode(self, mode: ua.MonitoringMode, mid: int) -> ua.StatusCode:
        mdata = self._monitored_items.get(mid)
        if mdata is None:
            return ua.StatusCode(ua.StatusCodes.BadMonitoredItemIdInvalid)
        previous_mode = mdata.mode
        mdata.mode = mode
        if (
            previous_mode != ua.MonitoringMode.Reporting
            and mode == ua.MonitoringMode.Reporting
            and mdata.callback_handle is not None
            and mdata.read_value_id is not None
        ):
            await self.trigger_datachange(
                mdata.callback_handle, mdata.read_value_id.NodeId, mdata.read_value_id.AttributeId
            )
        return ua.StatusCode()

    def delete_monitored_items(self, ids: list[int]) -> list[ua.StatusCode]:
        self.logger.debug("delete monitored items %s", ids)
        results: list[ua.StatusCode] = []
        for mid in ids:
            results.append(self._delete_monitored_items(mid))
        return results

    def _delete_monitored_items(self, mid: int) -> ua.StatusCode:
        mdata = self._monitored_items.get(mid)
        if mdata is None:
            return ua.StatusCode(ua.StatusCodes.BadMonitoredItemIdInvalid)
        self._forget_monitored_event(mid, mdata)
        handle = mdata.callback_handle
        if handle is not None and self._monitored_datachange.get(handle) == mid:
            self.aspace.delete_datachange_callback(handle)
            self._monitored_datachange.pop(handle)
        self._monitored_items.pop(mid)
        return ua.StatusCode()

    def _forget_monitored_event(self, mid: int, mdata: MonitoredItemData) -> None:
        if mdata.read_value_id is None:
            return
        node_key = mdata.read_value_id.NodeId
        mid_list = self._monitored_events.get(node_key)
        if mid_list is not None and mid in mid_list:
            mid_list.remove(mid)
            if not mid_list:
                self._monitored_events.pop(node_key)

    @staticmethod
    def _is_data_changed(values: MonitoredItemValues, trg: ua.DataChangeTrigger) -> bool:
        old = values.get_old_datavalue()
        current = values.get_current_datavalue()
        if old is None and current is None:
            return False
        if (old is None) != (current is None):
            return True
        if old is None or current is None:
            # This should never happen with the above logic, adding this check for mypy
            raise ValueError("This is an implementation error")

        if old.StatusCode != current.StatusCode:
            return True

        if (
            trg in [ua.DataChangeTrigger.StatusValue, ua.DataChangeTrigger.StatusValueTimestamp]
            and old.Value != current.Value
        ):
            return True

        if trg == ua.DataChangeTrigger.StatusValueTimestamp and (
            old.SourceTimestamp != current.SourceTimestamp or old.SourcePicoseconds != current.SourcePicoseconds
        ):
            return True

        return False

    async def datachange_callback(self, handle: int, value: ua.DataValue, error: ua.StatusCode | None = None) -> None:
        if error:
            self.logger.info(
                "subscription %s: datachange callback called with handle '%s' and error '%s'", self, handle, error
            )
            mid = self._monitored_datachange[handle]
            mdata = self._monitored_items[mid]
            event = ua.MonitoredItemNotification(ClientHandle=mdata.client_handle, Value=ua.DataValue(StatusCode=error))
            await self.isub.enqueue_datachange_event(mid, event, mdata.queue_size)
        else:
            mid = self._monitored_datachange[handle]
            mdata = self._monitored_items[mid]
            if mdata.mode != ua.MonitoringMode.Reporting:
                return
            if mdata.read_value_id is not None and mdata.read_value_id.IndexRange:
                value = read_index_range(value, mdata.read_value_id.IndexRange)
            mdata.mvalue.set_current_datavalue(value)
            if mdata.filter:
                deadband_flag_pass = self._is_data_changed(
                    mdata.mvalue, mdata.filter.Trigger
                ) and self._is_deadband_exceeded(mdata)
            else:
                deadband_flag_pass = self._is_data_changed(mdata.mvalue, ua.DataChangeTrigger.StatusValue)

            if deadband_flag_pass:
                event = ua.MonitoredItemNotification()
                event.ClientHandle = mdata.client_handle
                event.Value = value
                await self.isub.enqueue_datachange_event(mid, event, mdata.queue_size)
                mdata.mvalue.mark_current_as_reported()

    def _is_deadband_exceeded(self, mdata: MonitoredItemData) -> bool:
        flt: ua.DataChangeFilter = mdata.filter
        cur = mdata.mvalue.get_current_datavalue()
        old = mdata.mvalue.get_old_datavalue()
        if flt.DeadbandType == ua.DeadbandType.None_ or old is None:
            return True
        if cur is None or cur.Value is None or old.Value is None or cur.StatusCode != old.StatusCode:
            return True
        if flt.DeadbandType == ua.DeadbandType.Absolute:
            return _absolute_deadband_exceeded(old.Value.Value, cur.Value.Value, flt.DeadbandValue)
        if flt.DeadbandType == ua.DeadbandType.Percent:
            eu_range = self._read_eu_range(mdata.read_value_id)
            if eu_range is None:
                # The range was there when the item was made
                return True
            deadband = flt.DeadbandValue / 100.0 * (eu_range.High - eu_range.Low)
            return _absolute_deadband_exceeded(old.Value.Value, cur.Value.Value, deadband)
        return False

    def _percent_deadband_refusal(self, mfilter: Any, read_value_id: ua.ReadValueId | None) -> int | None:
        if getattr(mfilter, "DeadbandType", None) != ua.DeadbandType.Percent:
            return None
        if not 0.0 <= mfilter.DeadbandValue <= 100.0:
            return ua.StatusCodes.BadDeadbandFilterInvalid
        if self._read_eu_range(read_value_id) is None:
            return ua.StatusCodes.BadMonitoredItemFilterUnsupported
        return None

    def _read_eu_range(self, read_value_id: ua.ReadValueId | None) -> ua.Range | None:
        node = self.aspace.get(read_value_id.NodeId) if read_value_id is not None else None
        if node is None:
            return None
        for ref in node.references:
            if ref.IsForward and ref.ReferenceTypeId == _HAS_PROPERTY and ref.BrowseName == _EU_RANGE:
                dv = self.aspace.read_attribute_value(ref.NodeId, ua.AttributeIds.Value)
                if dv.Value is not None and isinstance(dv.Value.Value, ua.Range):
                    return dv.Value.Value
        return None

    async def trigger_event(self, event: Event, mid: int | None = None) -> bool:
        if event.emitting_node not in self._monitored_events:
            self.logger.debug("%s has NO subscription for events %s from node: %s", self, event, event.emitting_node)
            return False

        self.logger.debug("%s has subscription for events %s from node: %s", self, event, event.emitting_node)
        if mid is not None:
            await self._trigger_event(event, mid)
        else:
            mids = self._monitored_events[event.emitting_node]
            for mid in mids:
                await self._trigger_event(event, mid)
        return True

    async def _trigger_event(self, event: Event, mid: int) -> None:
        if mid not in self._monitored_items:
            self.logger.debug(
                "Could not find monitored items for id %s for event %s in subscription %s", mid, event, self
            )
            return
        mdata = self._monitored_items[mid]
        if mdata.where_clause_evaluator is None or not mdata.where_clause_evaluator.eval(event):
            self.logger.info("%s, %s, Event %s does not fit WhereClause, not generating event", self, mid, event)
            return
        fieldlist = ua.EventFieldList()
        fieldlist.ClientHandle = mdata.client_handle
        fieldlist.EventFields = event.to_event_fields(mdata.filter.SelectClauses)
        await self.isub.enqueue_event(mid, fieldlist, mdata.queue_size)

    async def trigger_statuschange(self, code: ua.StatusCode) -> None:
        await self.isub.enqueue_statuschange(code)


class WhereClauseEvaluator:
    def __init__(self, logger: Logger, aspace: AddressSpace, whereclause: ua.ContentFilter) -> None:
        self.logger = logger
        self.elements = whereclause.Elements
        self._aspace = aspace
        self._element_results: dict[int, Any] = {}

    def eval(self, event: Event) -> bool:
        if not self.elements:
            return True
        self._element_results = {}
        try:
            res = self._eval_el(0, event)
        except Exception as ex:
            self.logger.exception(
                "Exception while evaluating WhereClause %s for event %s: %s", self.elements, event, ex
            )
            return False
        return bool(res)

    def _eval_el(self, index: int, event: Event) -> Any:
        if index not in self._element_results:
            self._element_results[index] = self._compute_el(index, event)
        return self._element_results[index]

    def _compute_el(self, index: int, event: Event) -> Any:
        el = self.elements[index]
        ops = el.FilterOperands
        if el.FilterOperator == ua.FilterOperator.Equals:
            return self._eval_op(ops[0], event) == self._eval_op(ops[1], event)
        if el.FilterOperator == ua.FilterOperator.IsNull:
            return self._eval_op(ops[0], event) is None
        if el.FilterOperator == ua.FilterOperator.GreaterThan:
            return self._eval_op(ops[0], event) > self._eval_op(ops[1], event)
        if el.FilterOperator == ua.FilterOperator.LessThan:
            return self._eval_op(ops[0], event) < self._eval_op(ops[1], event)
        if el.FilterOperator == ua.FilterOperator.GreaterThanOrEqual:
            return self._eval_op(ops[0], event) >= self._eval_op(ops[1], event)
        if el.FilterOperator == ua.FilterOperator.LessThanOrEqual:
            return self._eval_op(ops[0], event) <= self._eval_op(ops[1], event)
        if el.FilterOperator == ua.FilterOperator.Like:
            return self._like_operator(self._eval_op(ops[0], event), self._eval_op(ops[1], event))
        if el.FilterOperator == ua.FilterOperator.Not:
            return not self._eval_op(ops[0], event)
        if el.FilterOperator == ua.FilterOperator.Between:
            return self._eval_op(ops[2], event) >= self._eval_op(ops[0], event) >= self._eval_op(ops[1], event)
        if el.FilterOperator == ua.FilterOperator.InList:
            return self._eval_op(ops[0], event) in [self._eval_op(op, event) for op in ops[1:]]
        if el.FilterOperator == ua.FilterOperator.And:
            return self._eval_op(ops[0], event) and self._eval_op(ops[1], event)
        if el.FilterOperator == ua.FilterOperator.Or:
            return self._eval_op(ops[0], event) or self._eval_op(ops[1], event)
        if el.FilterOperator == ua.FilterOperator.Cast:
            self.logger.warning("Cast operand not implemented, assuming True")
            return True
        if el.FilterOperator == ua.FilterOperator.OfType:
            return self._is_of_type(event.EventType, self._eval_op(ops[0], event))
        self.logger.warning("WhereClause not implemented for element: %s", el)
        raise NotImplementedError

    def _is_of_type(self, event_type: ua.NodeId, type_id: Any) -> bool:
        if event_type == type_id:
            return True
        return isinstance(type_id, ua.NodeId) and event_type in self._aspace._reference_subtypes_of(type_id)

    def _like_operator(self, string: str, pattern: str) -> bool:
        raise NotImplementedError

    def _eval_op(self, op: ua.ExtensionObjectField[ua.FilterOperand], event: Event) -> Any:
        if isinstance(op, ua.ElementOperand):
            return self._eval_el(op.Index, event)
        if isinstance(op, ua.AttributeOperand):
            if op.BrowsePath:
                names = [element.TargetName for element in op.BrowsePath.Elements]
                return getattr(event, event.browse_path_to_attribute_name(names))
            return self._read_attribute_value(event.EventType, op.AttributeId)
        if isinstance(op, ua.SimpleAttributeOperand):
            if op.BrowsePath:
                return getattr(event, event.browse_path_to_attribute_name(op.BrowsePath))
            return self._read_attribute_value(event.EventType, op.AttributeId)
        if isinstance(op, ua.LiteralOperand):
            return op.Value.Value if op.Value is not None else None
        self.logger.warning("Where clause element % is not of a known type", op)
        raise NotImplementedError

    def _read_attribute_value(self, node_id: ua.NodeId, attr_id: int) -> Any:
        dv = self._aspace.read_attribute_value(node_id, attr_id)
        if dv.Value is None:
            return None
        return dv.Value.Value
