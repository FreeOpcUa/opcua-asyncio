"""
Static checks of the public API types. mypy checks this file with no error code disabled.
"""

from datetime import datetime, timedelta
from typing import Any, assert_type
from uuid import UUID

from asyncua import Client, Node, Server, Subscription, sync, ua, uamethod
from asyncua.common import events
from asyncua.common.event_objects import AlarmCondition, BaseEvent
from asyncua.common.events import Event
from asyncua.crypto.permission_rules import User, UserRole
from asyncua.crypto.security_policies import SecurityPolicyBasic256Sha256
from asyncua.server.event_generator import EventGenerator
from asyncua.server.history import HistoryStorageInterface
from asyncua.server.internal_server import InternalServer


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
    assert_type(await node.get_child(ua.RelativePath.from_browse_names([qname, qname])), Node)
    assert_type(await node.get_child_from_string("2:Name/2:Other"), Node)
    assert_type(await node.translate_path(ua.RelativePath.from_string("/2:Name")), list[Node])
    assert_type(
        await node.get_children_by_path([ua.RelativePath.from_browse_names([qname])]),
        list[list[Node] | ua.UaStatusCodeError],
    )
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
    assert_type(await sub.unsubscribe_many(await sub.subscribe_data_change_many([node])), list[ua.StatusCode])
    assert_type(await sub.modify_monitored_item(1, 100.0), ua.MonitoredItemModifyResult)
    assert_type(await sub.subscribe_events(ua.NodeIds.Server, [ua.NodeIds.BaseEventType]), int)
    assert_type(await sub.subscribe_events_with_filter(ua.NodeIds.Server, evfilter), int)
    assert_type(await sub.subscribe_alarms_and_conditions(ua.NodeIds.Server, [ua.NodeIds.AlarmConditionType]), int)
    assert_type(await sub.subscribe_alarms_and_conditions(where_clause_generation=False), int)
    assert_type(await sub.subscribe_alarms_and_conditions_with_filter(ua.NodeIds.Server, evfilter), int)
    assert_type(await events.get_filter_from_event_type([node]), ua.EventFilter)
    assert_type(await events.get_default_filter_from_event_type([node]), ua.EventFilter)


class _Handler:
    def datachange_notification(self, node: Node, val: Any, data: Any) -> None:
        pass


async def check_client_signatures(client: Client, node: Node) -> None:
    params = ua.CreateSubscriptionParameters()
    assert_type(client.get_node(ua.NodeIds.Server), Node)
    assert_type(client.get_node_from_string("ns=2;i=3"), Node)
    assert_type(
        await client.translate_browsepaths(ua.NodeIds.Server, [ua.RelativePath.from_string("0:ServiceLevel")]),
        list[ua.BrowsePathResult],
    )
    assert_type(await client.import_xml("nodes.xml"), list[ua.NodeId])
    assert_type(await client.import_xml_string("<UANodeSet/>"), list[ua.NodeId])
    assert_type(await client.create_subscription(100.0, _Handler()), Subscription)
    assert_type(await client.create_subscription_with_params(params, _Handler()), Subscription)
    assert_type(await client.create_subscription_with_params(params), Subscription)
    assert_type(await client.read_values([node]), list[Any])
    assert_type(await client.write_values([node], [1.0]), None)
    assert_type(await client.try_write_values([node], [1.0]), list[ua.StatusCode])
    assert_type(await client.write_data_values([node], [ua.DataValue(ua.Variant.double(1.0))]), None)
    assert_type(await client.try_write_data_values([node], [ua.DataValue()]), list[ua.StatusCode])
    assert_type(await client.read_attributes([node]), list[ua.DataValue])
    assert_type(await client.register_nodes([node]), list[Node])
    assert_type(await client.browse_nodes([node]), list[tuple[Node, ua.BrowseResult]])
    assert_type(await client.delete_nodes([node]), tuple[list[Node], list[ua.StatusCode]])
    assert_type(await client.get_event_filter([ua.NodeIds.BaseEventType]), ua.EventFilter)
    assert_type(await client.get_default_event_filter([ua.NodeIds.BaseEventType], False), ua.EventFilter)


async def check_server_signatures(server: Server, node: Node, event: BaseEvent) -> None:
    params = ua.CreateSubscriptionParameters()
    datavalue = ua.DataValue.from_python(1.0)
    assert_type(server.get_node(ua.NodeIds.Server), Node)
    assert_type(server.get_node_from_string("ns=2;i=3"), Node)
    assert_type(await server.import_xml("nodes.xml"), list[ua.NodeId])
    assert_type(await server.import_xml_string("<UANodeSet/>"), list[ua.NodeId])
    assert_type(await server.create_subscription(100.0, _Handler()), Subscription)
    assert_type(await server.create_subscription_with_params(params), Subscription)
    assert_type(await server.get_event_generator(ua.NodeIds.BaseEventType, ua.NodeIds.Server), EventGenerator)
    assert_type(await server.get_event_generator_from_event(event, ua.NodeIds.Server), EventGenerator)
    assert_type(await server.write_attribute_value(ua.NodeIds.Server, datavalue), None)
    assert_type(await server.delete_nodes([node]), tuple[list[Node], list[ua.StatusCode]])
    assert_type(await server.get_event_filter([ua.NodeIds.BaseEventType]), ua.EventFilter)
    assert_type(await server.historize_node_data_change(node, period=None), None)
    assert_type(await server.dehistorize_node_event(node), None)
    assert_type(await server.get_default_event_filter([ua.NodeIds.BaseEventType]), ua.EventFilter)
    assert_type(await node.read_event_history_with_filter(ua.EventFilter()), list[Event])


class _SyncHandler:
    def datachange_notification(self, node: sync.SyncNode, val: Any, data: Any) -> None:
        pass


def check_sync_signatures(client: sync.Client, server: sync.Server, node: sync.SyncNode) -> None:
    qname = ua.QualifiedName("Name", 2)
    assert_type(client.get_node(ua.NodeIds.Server), sync.SyncNode)
    assert_type(client.get_node_from_string("ns=2;i=3"), sync.SyncNode)
    assert_type(client.read_values([node]), list[Any])
    assert_type(client.try_write_values([node], [1.0]), list[ua.StatusCode])
    assert_type(client.write_data_values([node], [ua.DataValue()]), None)
    assert_type(client.try_write_data_values([node], [ua.DataValue()]), list[ua.StatusCode])
    assert_type(client.browse_nodes([node]), list[tuple[sync.SyncNode, ua.BrowseResult]])
    assert_type(client.delete_nodes([node]), tuple[list[sync.SyncNode], list[ua.StatusCode]])
    assert_type(client.get_namespace_index("urn:test"), int)
    assert_type(client.get_event_filter([ua.NodeIds.BaseEventType]), ua.EventFilter)
    assert_type(server.get_default_event_filter([ua.NodeIds.BaseEventType]), ua.EventFilter)
    assert_type(server.get_node(ua.NodeIds.Server), sync.SyncNode)
    assert_type(server.get_event_generator(ua.NodeIds.BaseEventType), sync.EventGenerator)
    assert_type(server.create_custom_object_type(2, "Type"), sync.SyncNode)
    assert_type(server.delete_nodes([node]), tuple[list[sync.SyncNode], list[ua.StatusCode]])
    assert_type(node.add_variable(2, "Variable", 1.0), sync.SyncNode)
    assert_type(node.add_object(2, "Object", ua.NodeIds.BaseObjectType), sync.SyncNode)
    assert_type(node.add_folder_with_id(ua.NodeId.numeric(1, 2), qname), sync.SyncNode)
    assert_type(node.read_value(), Any)
    assert_type(node.read_value_as(int), int)
    assert_type(node.write_value(1.0, ua.VariantType.Double), None)
    assert_type(node.call_method(ua.NodeIds.Server, 1), list[Any])
    assert_type(node.get_child(ua.RelativePath.from_browse_names([qname])), sync.SyncNode)
    assert_type(node.get_child_from_string("2:Name"), sync.SyncNode)
    assert_type(node.get_children(), list[sync.SyncNode])
    assert_type(node.get_parent(), sync.SyncNode | None)
    assert_type(sync.new_struct(server, 2, "Struct", []), tuple[sync.SyncNode, list[sync.SyncNode]])
    assert_type(sync.instantiate(node, node), list[sync.SyncNode])


def check_sync_subscription_signatures(client: sync.Client, node: sync.SyncNode) -> None:
    sub = client.create_subscription(100.0, _SyncHandler())
    assert_type(sub, sync.Subscription)
    assert_type(sub.subscribe_data_change(node), int)
    assert_type(sub.subscribe_data_change_many([node]), list[int | ua.UaStatusCodeError])
    assert_type(sub.subscribe_events(ua.NodeIds.Server, [ua.NodeIds.BaseEventType]), int)
    assert_type(sub.modify_monitored_item(1, 100.0), ua.MonitoredItemModifyResult)
    assert_type(sub.unsubscribe(1), None)


class _UserManager:
    def get_user(
        self, iserver: InternalServer, username: str | None, password: str | None, certificate: bytes | None
    ) -> User | None:
        return User(role=UserRole.User) if username == "admin" else None


class _AsyncUserManager:
    async def get_user(
        self,
        iserver: InternalServer,
        username: str | None = None,
        password: str | None = None,
        certificate: bytes | None = None,
    ) -> User | None:
        return None


class _Ruleset:
    def check_validity(self, user: User, action_type_id: ua.NodeId, body: Any) -> bool:
        return user.role == UserRole.Admin


class _Policy(SecurityPolicyBasic256Sha256):
    URI = "http://example.org/UA/SecurityPolicy#Custom"


async def check_security_policy(client: Client) -> None:
    await client.set_security(_Policy, "cert.der", "key.pem")
    await client.set_security(SecurityPolicyBasic256Sha256, "cert.der", "key.pem")


class _ValueHistory(HistoryStorageInterface):
    async def init(self) -> None:
        pass

    async def new_historized_node(self, node_id: ua.NodeId, period: timedelta | None, count: int = 0) -> None:
        pass

    async def save_node_value(self, node_id: ua.NodeId, datavalue: ua.DataValue) -> None:
        pass

    async def read_node_history(
        self, node_id: ua.NodeId, start: datetime | None, end: datetime | None, nb_values: int
    ) -> tuple[list[ua.DataValue], datetime | None]:
        return [], None

    async def stop(self) -> None:
        pass


def check_plugin_implementations() -> None:
    Server().iserver.history_manager.set_storage(_ValueHistory())
    Server().set_security_policy([ua.SecurityPolicyType.NoSecurity], permission_ruleset=_Ruleset())
    sync.Server().set_security_policy([ua.SecurityPolicyType.NoSecurity], permission_ruleset=_Ruleset())
    Server(user_manager=_UserManager())
    Server(user_manager=_AsyncUserManager())
    sync.Server(user_manager=_UserManager())


def check_event_fields(event: BaseEvent, alarm: AlarmCondition) -> None:
    assert_type(event.Severity, int | None)
    assert_type(event.Message, ua.LocalizedText | None)
    assert_type(event.Time, datetime | None)
    assert_type(event.EventType, ua.NodeId | None)
    assert_type(event.ConditionSubClassId, list[ua.NodeId] | None)
    assert_type(Event().Severity, Any)
    assert_type(Event(ua.NodeIds.Server).emitting_node, ua.NodeId)
    event.Severity = "high"  # type: ignore[assignment]
    assert_type(alarm.ActiveState, ua.LocalizedText | None)
    assert_type(alarm.Retain, bool | None)
    assert_type(alarm.server_handle, int | None)


def _scaled(value: ua.Double, count: ua.UInt32, enabled: ua.Boolean, name: ua.String) -> float:
    return value * count if enabled and name else 0.0


def check_ua_scalars_accept_builtins() -> None:
    assert_type(_scaled(1.5, 3, True, "name"), float)
    assert_type(ua.Double(1.5), float)
    assert_type(ua.UInt32(3), int)
    assert_type(ua.NodeId(5, 2).Identifier, int | str | UUID | bytes)
    assert_type(ua.StatusCode(0).value, int)
    assert_type(ua.RelativePathElement(IsInverse=False).IsInverse, bool)
    assert_type(ua.DataValue(ua.Variant.double(1.0), SourcePicoseconds=5).SourcePicoseconds, int | None)


@uamethod
def _double(parent: ua.NodeId, value: int) -> int:
    return value * 2


def check_uamethod_keeps_types() -> None:
    assert_type(_double(ua.NodeIds.Server, 2), int)


def check_generated_structure_fields() -> None:
    assert_type(ua.ReadValueId().NodeId, ua.NodeId)
    assert_type(ua.ReadValueId().AttributeId, int)
    assert_type(ua.ReadValueId().IndexRange, str | None)
    assert_type(ua.ReferenceDescription().BrowseName, ua.QualifiedName)
    assert_type(ua.ReferenceDescription().NodeId, ua.NodeId)
    assert_type(ua.BrowseResult().References, list[ua.ReferenceDescription])
    assert_type(ua.EndpointDescription().ServerCertificate, bytes | None)
    assert_type(ua.MonitoringParameters().Filter, ua.MonitoringFilter | ua.ExtensionObject)
    assert_type(ua.NotificationMessage().NotificationData, list[ua.NotificationData | ua.ExtensionObject])
    assert_type(ua.HistoryReadResult().HistoryData, ua.HistoryData | ua.HistoryEvent | ua.ExtensionObject)
    assert_type(ua.DataTypeAttributes().DataTypeDefinition, ua.DataTypeDefinition | ua.ExtensionObject)
    assert_type(ua.WriterGroupDataType().TransportSettings, ua.WriterGroupTransportDataType)
    assert_type(ua.RequestHeader().AdditionalHeader, Any)


def check_generated_structure_assignments() -> None:
    reference = ua.ReferenceDescription()
    reference.NodeId = ua.NodeId(1, 2)
    reference.NodeId = ua.ExpandedNodeId(1, 2, NamespaceUri="urn:other")
    reference.TypeDefinition = ua.NodeIds.BaseObjectType
    reference.BrowseName = ua.QualifiedName("Name", 2)
    parameters = ua.MonitoringParameters()
    parameters.Filter = ua.DataChangeFilter()
    parameters.Filter = ua.EventFilter()
    parameters.Filter = ua.ExtensionObject()
    item = ua.AddNodesItem()
    item.NodeAttributes = ua.VariableAttributes()
    group = ua.WriterGroupDataType()
    group.MessageSettings = ua.UadpWriterGroupMessageDataType()
    read_value = ua.ReadValueId()
    read_value.IndexRange = None


def test_typing_checks_are_importable() -> None:
    check_ua_constructors()
    check_ua_scalars_accept_builtins()
