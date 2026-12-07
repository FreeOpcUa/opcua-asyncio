"""
Static checks of the public API types. mypy checks this file with no error code disabled.
"""

from datetime import datetime
from typing import Any, assert_type

from asyncua import Node, Subscription, ua, uamethod
from asyncua.common import events
from asyncua.common.event_objects import AlarmCondition, BaseEvent
from asyncua.common.events import Event


def check_ua_constructors() -> None:
    assert_type(ua.NodeId.from_string("i=1"), ua.NodeId)
    assert_type(ua.ExpandedNodeId.from_string("i=1;srv=2"), ua.ExpandedNodeId)
    assert_type(ua.Variant.from_python(1), ua.Variant)
    assert_type(ua.Variant.array(ua.VariantType.Double, [1.0]), ua.Variant)
    assert_type(ua.DataValue.from_python(1), ua.DataValue)
    assert_type(ua.Argument.scalar(ua.NodeIds.Int32), ua.Argument)
    assert_type(ua.Argument.array(ua.NodeIds.Int32, "values"), ua.Argument)


async def check_node_signatures(node: Node) -> None:
    nodeid = ua.NodeId.numeric(1, 2)
    qname = ua.QualifiedName("Name", 2)
    assert_type(await node.add_folder(2, "Folder"), Node)
    assert_type(await node.add_folder_with_id(nodeid, qname), Node)
    assert_type(await node.add_object(2, "Object", ua.NodeIds.BaseObjectType), Node)
    assert_type(await node.add_object_with_id(nodeid, qname), Node)
    assert_type(await node.add_variable(2, "Variable", 1.0, ua.VariantType.Double, ua.NodeIds.Double), Node)
    assert_type(await node.add_variable_with_id(nodeid, qname, ua.Variant.double(1.0)), Node)
    assert_type(await node.add_property(2, "Property", "text"), Node)
    assert_type(await node.add_property_with_id(nodeid, qname, ua.Variant.string("text")), Node)
    assert_type(await node.add_method(2, "Method", _double, [ua.Argument.scalar(ua.NodeIds.Int64)]), Node)
    assert_type(await node.add_method_with_id(nodeid, qname, _double), Node)
    assert_type(await node.add_object_type(2, "ObjectType"), Node)
    assert_type(await node.add_object_type_with_id(nodeid, qname), Node)
    assert_type(await node.add_variable_type(2, "VariableType", ua.NodeIds.Double), Node)
    assert_type(await node.add_variable_type_with_id(nodeid, qname, ua.NodeIds.Double), Node)
    assert_type(await node.add_data_type(2, "DataType"), Node)
    assert_type(await node.add_data_type_with_id(nodeid, qname), Node)
    assert_type(await node.add_reference_type(2, "ReferenceType"), Node)
    assert_type(await node.add_reference_type_with_id(nodeid, qname), Node)
    assert_type(await node.read_value(), Any)
    assert_type(await node.read_value_as(float), float)
    assert_type(await node.write_value(1.0, ua.VariantType.Double), None)
    assert_type(await node.write_data_value(ua.DataValue.from_python(1.0)), None)
    assert_type(await node.call_method(nodeid, 1, "a"), list[Any])
    assert_type(await node.call_method_with_variants(nodeid, [ua.Variant.int64(1)]), list[ua.Variant])
    assert_type(await node.get_child(qname), Node)
    assert_type(await node.get_descendant([qname, qname]), Node)
    assert_type(await node.translate_path(ua.RelativePath.from_string("/2:Name")), list[Node])
    assert_type(await node.get_children_by_path([[qname]]), list[list[Node] | None])
    assert_type(await node.get_path(), list[Node])
    assert_type(await node.get_children(ua.NodeIds.HasComponent), list[Node])
    assert_type(await node.get_references(ua.NodeIds.HasComponent), list[ua.ReferenceDescription])
    assert_type(await node.read_array_dimensions(), list[int])
    assert_type(await node.read_value_rank(), int)
    assert_type(await node.read_event_history(evtypes=[ua.NodeIds.BaseEventType]), list[Event])
    assert_type(await node.set_modelling_rule(True), None)
    assert_type(await node.remove_modelling_rule(), None)
    assert_type(await node.add_reference(nodeid, ua.NodeIds.Organizes), None)
    assert_type(await node.delete_reference(nodeid, ua.NodeIds.Organizes), None)


async def check_subscription_signatures(sub: Subscription, node: Node) -> None:
    evfilter = ua.EventFilter()
    assert_type(await sub.subscribe_data_change(node), int)
    assert_type(await sub.subscribe_data_change_many([node, node]), list[int | ua.UaStatusCodeError])
    assert_type(await sub.deadband_monitor(node, 1.0), int)
    assert_type(await sub.deadband_monitor_many([node], 1.0), list[int | ua.UaStatusCodeError])
    assert_type(await sub.unsubscribe(1), None)
    assert_type(await sub.unsubscribe_many([1, 2]), list[ua.StatusCode])
    assert_type(await sub.modify_monitored_item(1, 100.0), ua.MonitoredItemModifyResult)
    assert_type(await sub.subscribe_events(ua.NodeIds.Server, [ua.NodeIds.BaseEventType]), int)
    assert_type(await sub.subscribe_events_with_filter(ua.NodeIds.Server, evfilter), int)
    assert_type(await sub.subscribe_alarms_and_conditions(ua.NodeIds.Server, [ua.NodeIds.AlarmConditionType]), int)
    assert_type(await sub.subscribe_alarms_and_conditions_with_filter(ua.NodeIds.Server, evfilter), int)
    assert_type(await events.get_filter_from_event_type([node]), ua.EventFilter)
    assert_type(await events.get_default_filter_from_event_type([node]), ua.EventFilter)


def check_event_fields(event: BaseEvent, alarm: AlarmCondition) -> None:
    assert_type(event.Severity, int | None)
    assert_type(event.Message, ua.LocalizedText | None)
    assert_type(event.Time, datetime | None)
    assert_type(event.EventType, ua.NodeId | None)
    assert_type(event.ConditionSubClassId, list[ua.NodeId] | None)
    assert_type(alarm.ActiveState, ua.LocalizedText | None)
    assert_type(alarm.Retain, bool | None)
    assert_type(alarm.server_handle, int | None)


@uamethod
def _double(parent: ua.NodeId, value: int) -> int:
    return value * 2


def check_uamethod_keeps_types() -> None:
    assert_type(_double(ua.NodeIds.Server, 2), int)


def test_typing_checks_are_importable() -> None:
    check_ua_constructors()
