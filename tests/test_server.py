"""
Run common tests on server side
Tests that can only be run on server side must be defined here
"""

import asyncio
import dbm.dumb
import logging
import shelve
import subprocess
import sys
import threading
from datetime import datetime, timedelta
from enum import EnumMeta
from importlib.abc import MetaPathFinder
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlparse

import pytest

import asyncua
from asyncua import Client, Server, ua, uamethod
from asyncua.common import ua_utils
from asyncua.common.connection import TransportLimits
from asyncua.common.event_objects import (
    AuditChannelEvent,
    AuditEvent,
    AuditOpenSecureChannelEvent,
    AuditSecurityEvent,
    BaseEvent,
)
from asyncua.common.statemachine import FiniteStateMachine, State, StateMachine, Transition
from asyncua.common.utils import Buffer
from asyncua.server import standard_address_space
from asyncua.server.address_space import AddressSpace, NodeData
from asyncua.server.internal_server import InternalServer, SockName
from asyncua.server.uaprocessor import UaProcessor
from asyncua.ua.ua_binary import (
    nodeid_to_binary,
    struct_from_binary,
    struct_to_binary,
    uatcp_to_binary,
    variant_to_binary,
)

from .conftest import find_free_port

pytestmark = pytest.mark.asyncio
_logger = logging.getLogger(__name__)


async def test_discovery(server, discovery_server):
    client = Client(discovery_server.endpoint.geturl())
    async with client:
        servers = await client.find_servers()
        new_app_uri = "urn:freeopcua:python:server:test_discovery"
        await server.set_application_uri(new_app_uri)
        await server.register_to_discovery(discovery_server.endpoint.geturl(), 0)
        # let server register registration
        await asyncio.sleep(0.5)
        new_servers = await client.find_servers()
        assert len(new_servers) - len(servers) == 1
        assert new_app_uri not in [s.ApplicationUri for s in servers]
        assert new_app_uri in [s.ApplicationUri for s in new_servers]


async def test_unregister_discovery(server, discovery_server):
    client = Client(discovery_server.endpoint.geturl())
    async with client:
        new_app_uri = "urn:freeopcua:python:server:test_discovery2"
        await server.set_application_uri(new_app_uri)
        # register without automatic renewal
        await server.register_to_discovery(discovery_server.endpoint.geturl(), period=0)
        await asyncio.sleep(0.5)
        # unregister, no automatic renewal to stop
        await server.unregister_from_discovery(discovery_server.endpoint.geturl())
        await asyncio.sleep(0.5)
        # reregister with automatic renewal
        await server.register_to_discovery(discovery_server.endpoint.geturl(), period=60)
        await asyncio.sleep(0.5)
        # unregister, cancel scheduled renewal
        await server.unregister_from_discovery(discovery_server.endpoint.geturl())


async def test_register_to_discovery_twice_stops_the_previous_renewal(server, discovery_server):
    url = discovery_server.endpoint.geturl()
    await server.register_to_discovery(url, period=60)
    first_renewal = server._discovery_handle
    await server.register_to_discovery(url, period=60)
    await asyncio.sleep(0.5)
    try:
        assert first_renewal.cancelled()
    finally:
        first_renewal.cancel()
        await server.unregister_from_discovery(url)


async def test_find_servers2(server, discovery_server):
    client = Client(discovery_server.endpoint.geturl())
    async with client:
        servers = await client.find_servers()
        new_app_uri1 = "urn:freeopcua:python:server:test_discovery1"
        await server.set_application_uri(new_app_uri1)
        await server.register_to_discovery(discovery_server.endpoint.geturl(), period=0)
        new_app_uri2 = "urn:freeopcua:python:test_discovery2"
        await server.set_application_uri(new_app_uri2)
        await server.register_to_discovery(discovery_server.endpoint.geturl(), period=0)
        await asyncio.sleep(0.1)  # let server register registration
        new_servers = await client.find_servers()
        assert len(new_servers) - len(servers) == 2
        assert new_app_uri1 not in [s.ApplicationUri for s in servers]
        assert new_app_uri2 not in [s.ApplicationUri for s in servers]
        assert new_app_uri1 in [s.ApplicationUri for s in new_servers]
        assert new_app_uri2 in [s.ApplicationUri for s in new_servers]
        # now do a query with filer
        new_servers = await client.find_servers(["urn:freeopcua:python:server"])
        assert len(new_servers) - len(servers) == 0
        assert new_app_uri1 in [s.ApplicationUri for s in new_servers]
        assert new_app_uri2 not in [s.ApplicationUri for s in new_servers]
        # now do a query with filer
        new_servers = await client.find_servers(["urn:freeopcua:python"])
        assert len(new_servers) - len(servers) == 2
        assert new_app_uri1 in [s.ApplicationUri for s in new_servers]
        assert new_app_uri2 in [s.ApplicationUri for s in new_servers]


@pytest.mark.parametrize(
    ("sockname", "netloc"),
    [
        (("::1", 4840, 0, 0), "[::1]:4840"),
        (("fe80::1%eth0", 4840, 0, 1), "[fe80::1%eth0]:4840"),
        (("127.0.0.1", 4840), "127.0.0.1:4840"),
    ],
)
async def test_discovery_urls_from_sockname(server: Server, sockname: SockName, netloc: str) -> None:
    endpoints = await server.iserver.get_endpoints(sockname=sockname)
    servers = server.iserver.find_servers(ua.FindServersParameters(), sockname=sockname)
    urls = [endpoints[0].EndpointUrl, *endpoints[0].Server.DiscoveryUrls, *servers[0].DiscoveryUrls]
    for url in urls:
        parsed = urlparse(url)
        assert parsed.netloc == netloc
        assert parsed.port == 4840


async def test_find_servers_filter_skips_server_without_application_uri(server: Server) -> None:
    server.iserver.register_server(ua.RegisteredServer(ServerNames=[ua.LocalizedText("nouri")]))
    params = ua.FindServersParameters(ServerUris=["urn:freeopcua:python"])
    try:
        servers = server.iserver.find_servers(params)
    finally:
        del server.iserver._known_servers[None]
    assert all(s.ApplicationUri is not None for s in servers)


async def test_register_namespace(server):
    uri = "http://mycustom.Namespace.com"
    idx1 = await server.register_namespace(uri)
    idx2 = await server.get_namespace_index(uri)
    assert idx1 == idx2


async def test_register_existing_namespace(server):
    uri = "http://mycustom.Namespace.com"
    idx1 = await server.register_namespace(uri)
    idx2 = await server.register_namespace(uri)
    idx3 = await server.get_namespace_index(uri)
    assert idx1 == idx2
    assert idx1 == idx3


async def test_register_use_namespace(server):
    uri = "http://my_very_custom.Namespace.com"
    idx = await server.register_namespace(uri)
    root = server.nodes.root
    myvar = await root.add_variable(idx, "var_in_custom_namespace", [5])
    myid = myvar.nodeid
    assert idx == myid.NamespaceIndex


async def test_server_method(server):
    def func(parent, variant):
        return [ua.Variant(variant.Value * 2, variant.VariantType)]

    o = server.nodes.objects
    v = await o.add_method(
        3, "Method1", func, [ua.Argument.scalar(ua.NodeIds.Int64)], [ua.Argument.scalar(ua.NodeIds.Int64)]
    )
    result = await o.call_method_with_variants(v.nodeid, [ua.Variant.double(2.1)])
    assert result == [ua.Variant.double(4.2)]


async def test_method_raising_status_code_error_returns_that_status(server):
    @uamethod
    def callback(parent):
        raise ua.UaStatusCodeError(ua.StatusCodes.BadInvalidArgument)

    o = server.nodes.objects
    m = await o.add_method(3, "MethodRaisingStatus", callback)
    result = await server.iserver.isession.call([ua.CallMethodRequest(o.nodeid, m.nodeid, [])])
    assert result[0].StatusCode.value == ua.StatusCodes.BadInvalidArgument


@pytest.mark.parametrize("attribute", [ua.AttributeIds.Executable, ua.AttributeIds.UserExecutable])
async def test_method_that_is_not_executable_is_refused(server, attribute):
    called = []

    @uamethod
    def callback(parent):
        called.append(parent)

    o = server.nodes.objects
    m = await o.add_method(3, f"NotExecutable{attribute.name}", callback)
    request = ua.CallMethodRequest(o.nodeid, m.nodeid, [])
    assert (await server.iserver.isession.call([request]))[0].StatusCode.is_good()
    await m.write_attribute(attribute, ua.DataValue(ua.Variant(False, ua.VariantType.Boolean)))
    result = await server.iserver.isession.call([request])
    assert result[0].StatusCode.value == ua.StatusCodes.BadNotExecutable
    assert len(called) == 1


async def test_method_called_with_wrong_argument_type_is_refused(server):
    called = []

    @uamethod
    def callback(parent, text, anything, number):
        called.append(text)

    o = server.nodes.objects
    m = await o.add_method(
        3,
        "MethodWithTypedArguments",
        callback,
        [
            ua.Argument.scalar(ua.NodeIds.String),
            ua.Argument.scalar(ua.NodeIds.Null),
            ua.Argument.scalar(ua.NodeIds.Int64),
        ],
    )
    await (await m.get_child_from_string("0:InputArguments")).write_value(
        [
            ua.Argument(Name="text", DataType=ua.NodeId(ua.ObjectIds.String)),
            ua.Argument(Name="anything", DataType=ua.NodeId(ua.ObjectIds.BaseDataType)),
            ua.Argument(Name="number", DataType=ua.NodeId(ua.ObjectIds.Int64)),
        ]
    )

    async def call(*values):
        request = ua.CallMethodRequest(o.nodeid, m.nodeid, list(values))
        return (await server.iserver.isession.call([request]))[0]

    result = await call(
        ua.Variant(1.5, ua.VariantType.Double), ua.Variant.from_python("x"), ua.Variant.from_python("y")
    )
    assert result.StatusCode.value == ua.StatusCodes.BadInvalidArgument
    assert [code.value for code in result.InputArgumentResults] == [
        ua.StatusCodes.BadTypeMismatch,
        ua.StatusCodes.Good,
        ua.StatusCodes.BadTypeMismatch,
    ]
    assert called == []

    result = await call(ua.Variant.from_python("x"), ua.Variant(3, ua.VariantType.Int16), ua.Variant.from_python(2.5))
    assert result.StatusCode.is_good()
    assert called == ["x"]


async def test_uamethod_output_follows_declared_output_argument_type(server):
    @uamethod
    def callback(parent):
        return 5, 2.5, 3.0, 70000, 2.5, [1, 2], ua.Variant(7, ua.VariantType.Int32), "text", 1e300

    o = server.nodes.objects
    declared = [
        ua.VariantType.Int16,
        ua.VariantType.Float,
        ua.VariantType.UInt16,
        ua.VariantType.Int16,
        ua.VariantType.Int16,
        ua.VariantType.Int16,
        ua.VariantType.Int16,
        ua.VariantType.String,
        ua.VariantType.Float,
    ]
    outputs = [ua.Argument.scalar(ua.NodeId(vtype.value)) for vtype in declared]
    m = await o.add_method(3, "MethodWithTypedOutputs", callback, [], outputs)
    request = ua.CallMethodRequest(o.nodeid, m.nodeid, [])
    result = (await server.iserver.isession.call([request]))[0]
    assert result.StatusCode.is_good()
    assert [v.VariantType for v in result.OutputArguments] == [
        ua.VariantType.Int16,
        ua.VariantType.Float,
        ua.VariantType.UInt16,  # 3.0 is an exact integer
        ua.VariantType.Int64,  # 70000 does not fit an Int16
        ua.VariantType.Double,  # 2.5 is not an integer
        ua.VariantType.Int64,  # arrays are left alone
        ua.VariantType.Int32,  # explicit type other than Int64/Double is respected
        ua.VariantType.String,
        ua.VariantType.Double,  # 1e300 does not fit a Float
    ]
    assert result.OutputArguments[2].Value == 3
    assert isinstance(result.OutputArguments[2].Value, int)
    for v in result.OutputArguments:
        variant_to_binary(v)


@pytest.mark.parametrize(
    "method",
    [
        Server.historize_node_data_change,
        Server.dehistorize_node_data_change,
        Server.historize_node_event,
        Server.dehistorize_node_event,
    ],
)
async def test_historize_rejects_a_list_of_nodes(server, method):
    with pytest.raises(TypeError, match="loop over several nodes"):
        await method(server, [server.nodes.server])


@pytest.mark.parametrize("etype", ["event", "node", ua.ObjectIds.BaseEventType])
async def test_get_event_generator_rejects_a_2x_event_type(server, etype):
    if etype == "event":
        etype = BaseEvent()
    elif etype == "node":
        etype = server.get_node(ua.NodeIds.BaseEventType)
    with pytest.raises(TypeError, match="get_event_generator_from_event"):
        await server.get_event_generator(etype)


async def test_historize_variable(server):
    o = server.nodes.objects
    var = await o.add_variable(3, "test_hist", 1.0)
    await server.iserver.enable_history_data_change(var, timedelta(days=1))
    await asyncio.sleep(1)
    await var.write_value(2.0)
    await var.write_value(3.0)
    await server.iserver.disable_history_data_change(var)


async def test_multiple_clients_with_subscriptions(server):
    """
    Tests that multiple clients can subscribe, and when one client disconnects, the other
    still maintains it's subscription
    """

    class SubscriptionHandler:
        def datachange_notification(self, node, val, data):
            pass

    sub_handler = SubscriptionHandler()
    client1 = Client(server.endpoint.geturl())
    client2 = Client(server.endpoint.geturl())

    o = server.nodes.objects
    var = await o.add_variable(3, "some_variable", 1.0)
    async with client1:
        async with client2:
            sub1 = await client1.create_subscription(100, sub_handler)
            sub2 = await client2.create_subscription(100, sub_handler)
            await sub1.subscribe_data_change(var)
            await sub2.subscribe_data_change(var)
            assert sub1.subscription_id in server.iserver.subscription_service.subscriptions
            assert sub2.subscription_id in server.iserver.subscription_service.subscriptions
        # When client2 disconnects, client1 should still keep its subscription.
        assert sub1.subscription_id in server.iserver.subscription_service.subscriptions
        assert sub2.subscription_id not in server.iserver.subscription_service.subscriptions
    assert sub1.subscription_id not in server.iserver.subscription_service.subscriptions
    assert sub2.subscription_id not in server.iserver.subscription_service.subscriptions


async def test_historize_events(server):
    srv_node = server.get_node(ua.NodeIds.Server)
    assert await srv_node.read_event_notifier() == {ua.EventNotifier.SubscribeToEvents}
    srvevgen = await server.get_event_generator()
    await server.iserver.enable_history_event(srv_node, period=None)
    assert await srv_node.read_event_notifier() == {ua.EventNotifier.SubscribeToEvents, ua.EventNotifier.HistoryRead}
    await srvevgen.trigger(message="Message")
    await server.iserver.disable_history_event(srv_node)


async def test_references_for_added_nodes_method(server):
    objects = server.nodes.objects
    o = await objects.add_object(3, "MyObject")
    nodes = await objects.get_referenced_nodes(
        refs=ua.NodeIds.Organizes, direction=ua.BrowseDirection.Forward, includesubtypes=False
    )
    assert o in nodes
    nodes = await o.get_referenced_nodes(
        refs=ua.NodeIds.Organizes, direction=ua.BrowseDirection.Inverse, includesubtypes=False
    )
    assert objects in nodes
    assert await o.get_parent() == objects
    assert (await o.read_type_definition()).Identifier == ua.ObjectIds.BaseObjectType

    @uamethod
    def callback(parent):
        return

    m = await o.add_method(3, "MyMethod", callback)
    nodes = await o.get_referenced_nodes(
        refs=ua.NodeIds.HasComponent, direction=ua.BrowseDirection.Forward, includesubtypes=False
    )
    assert m in nodes
    nodes = await m.get_referenced_nodes(
        refs=ua.NodeIds.HasComponent, direction=ua.BrowseDirection.Inverse, includesubtypes=False
    )
    assert o in nodes
    assert await m.get_parent() == o
    await server.delete_nodes([o])


async def test_get_event_from_type_node_BaseEvent(server):
    """
    This should work for following BaseEvent tests to work
    (maybe to write it a bit differentlly since they are not independent)
    """
    ev = await asyncua.common.events.get_event_obj_from_type_node(
        asyncua.Node(server.iserver.isession, ua.NodeIds.BaseEventType)
    )
    check_base_event(ev)


async def test_get_event_from_type_node_Inhereted_AuditEvent(server):
    ev = await asyncua.common.events.get_event_obj_from_type_node(
        asyncua.Node(server.iserver.isession, ua.NodeIds.AuditEventType)
    )
    # we did not receive event
    assert ev is not None
    assert isinstance(ev, BaseEvent)
    assert isinstance(ev, AuditEvent)
    assert ev.EventType == ua.NodeIds.AuditEventType
    assert ev.Severity == 1
    assert ev.ActionTimeStamp is None
    assert ev.Status is False
    assert ev.ServerId is None
    assert ev.ClientAuditEntryId is None
    assert ev.ClientUserId is None


async def test_get_event_from_type_node_MultiInhereted_AuditOpenSecureChannelEvent(server):
    ev = await asyncua.common.events.get_event_obj_from_type_node(
        asyncua.Node(server.iserver.isession, ua.NodeIds.AuditOpenSecureChannelEventType)
    )
    assert ev is not None
    assert isinstance(ev, BaseEvent)
    assert isinstance(ev, AuditEvent)
    assert isinstance(ev, AuditSecurityEvent)
    assert isinstance(ev, AuditChannelEvent)
    assert isinstance(ev, AuditOpenSecureChannelEvent)
    assert ev.EventType == ua.NodeIds.AuditOpenSecureChannelEventType
    assert ev.Severity == 1
    assert ev.ClientCertificate is None
    assert ev.ClientCertificateThumbprint is None
    assert ev.RequestType is None
    assert ev.SecurityPolicyUri is None
    assert ev.SecurityMode is None
    assert ev.RequestedLifetime is None


async def test_eventgenerator_default(server):
    evgen = await server.get_event_generator()
    await check_eventgenerator_base_event(evgen, server)
    await check_eventgenerator_source_server(evgen, server)


async def test_eventgenerator_BaseEvent_object(server):
    evgen = await server.get_event_generator_from_event(BaseEvent())
    await check_eventgenerator_base_event(evgen, server)
    await check_eventgenerator_source_server(evgen, server)


async def test_eventgenerator_BaseEvent_NodeId(server):
    evgen = await server.get_event_generator(ua.NodeIds.BaseEventType)
    await check_eventgenerator_base_event(evgen, server)
    await check_eventgenerator_source_server(evgen, server)


async def test_eventgenerator_sourceServer_NodeId(server):
    evgen = await server.get_event_generator(emitting_node=ua.NodeIds.Server)
    await check_eventgenerator_base_event(evgen, server)
    await check_eventgenerator_source_server(evgen, server)


async def test_eventgenerator_sourceMyObject(server):
    objects = server.nodes.objects
    o = await objects.add_object(3, "MyObject")
    evgen = await server.get_event_generator(emitting_node=o.nodeid)
    await check_eventgenerator_base_event(evgen, server)
    await check_event_generator_object(evgen, o)
    await server.delete_nodes([o])


async def test_eventgenerator_source_collision(server):
    objects = server.nodes.objects
    o = await objects.add_object(3, "MyObject")
    event = BaseEvent(sourcenode=o.nodeid)
    evgen = await server.get_event_generator_from_event(event, ua.NodeIds.Server)
    await check_eventgenerator_base_event(evgen, server)
    await check_event_generator_object(evgen, o, emitting_node=asyncua.Node(server.iserver.isession, ua.NodeIds.Server))
    await server.delete_nodes([o])


@pytest.mark.parametrize(("tm_isdst", "expected"), [(1, True), (0, False), (-1, False)])
async def test_event_daylight_saving_in_offset(
    server: Server, monkeypatch: pytest.MonkeyPatch, tm_isdst: int, expected: bool
) -> None:
    evgen = await server.get_event_generator()
    localtime = Mock(tm_gmtoff=3600, tm_isdst=tm_isdst)
    monkeypatch.setattr("asyncua.server.event_generator.time", Mock(localtime=lambda _seconds: localtime))
    await evgen.trigger(message="Message")
    assert evgen.event.LocalTime == ua.TimeZoneDataType(Offset=60, DaylightSavingInOffset=expected)


async def test_eventgenerator_inherited_event(server):
    evgen = await server.get_event_generator(ua.NodeIds.AuditEventType)
    await check_eventgenerator_source_server(evgen, server)
    ev = evgen.event
    assert ev is not None  # we did not receive event
    assert isinstance(ev, BaseEvent)
    assert isinstance(ev, AuditEvent)
    assert ua.NodeIds.AuditEventType == ev.EventType
    assert 1 == ev.Severity
    assert ev.ActionTimeStamp is None
    assert False is ev.Status
    assert ev.ServerId is None
    assert ev.ClientAuditEntryId is None
    assert ev.ClientUserId is None


async def test_eventgenerator_multi_inherited_event(server):
    evgen = await server.get_event_generator(ua.NodeIds.AuditOpenSecureChannelEventType)
    await check_eventgenerator_source_server(evgen, server)
    ev = evgen.event
    assert ev is not None  # we did not receive event
    assert isinstance(ev, BaseEvent)
    assert isinstance(ev, AuditEvent)
    assert isinstance(ev, AuditSecurityEvent)
    assert isinstance(ev, AuditChannelEvent)
    assert isinstance(ev, AuditOpenSecureChannelEvent)
    assert ua.NodeIds.AuditOpenSecureChannelEventType == ev.EventType
    assert 1 == ev.Severity
    assert ev.ClientCertificate is None
    assert ev.ClientCertificateThumbprint is None
    assert ev.RequestType is None
    assert ev.SecurityPolicyUri is None
    assert ev.SecurityMode is None
    assert ev.RequestedLifetime is None


@pytest.mark.parametrize(
    "node_id",
    [
        ua.ObjectIds.GetEndpointsResponse,
        ua.ObjectIds.FilterOperand,
        ua.ObjectIds.RegisterServer2Response,
        ua.ObjectIds.BaseDataType,
    ],
)
async def test_data_type_definition_null_for_non_struct_enum(server, node_id):
    node = server.get_node(ua.NodeId(node_id, 0))
    dv = await node.read_attribute(ua.AttributeIds.DataTypeDefinition, raise_on_bad_status=False)
    assert dv.StatusCode is None or dv.StatusCode.is_good()
    assert dv.Value is not None
    assert dv.Value.VariantType == ua.VariantType.Null
    assert dv.Value.Value is None


async def test_create_custom_data_type_object_id(server):
    """
    For the custom events all posibilites are tested.
    For other custom types only one test case is done since they are using the same code
    """
    type = await server.create_custom_data_type(
        2,
        "MyDataType",
        ua.NodeIds.BaseDataType,
        [("PropertyNum", ua.VariantType.Int32), ("PropertyString", ua.VariantType.String)],
    )
    await check_custom_type(type, ua.ObjectIds.BaseDataType, server, ua.NodeClass.DataType)


async def test_create_custom_event_type_object_id(server):
    type = await server.create_custom_event_type(
        2,
        "MyEvent",
        ua.NodeIds.BaseEventType,
        [("PropertyNum", ua.VariantType.Int32), ("PropertyString", ua.VariantType.String)],
    )
    await check_custom_type(type, ua.ObjectIds.BaseEventType, server)
    await server.delete_nodes([type])


async def test_create_custom_object_type_object_id(server):
    def func(parent, variant):
        return [ua.Variant.boolean(True)]

    properties = [("PropertyNum", ua.VariantType.Int32), ("PropertyString", ua.VariantType.String)]
    variables = [
        ("VariableString", ua.VariantType.String),
        ("MyEnumVar", ua.VariantType.Int32, ua.NodeIds.ApplicationType),
    ]
    methods = [("MyMethod", func, [ua.Argument.scalar(ua.NodeIds.Int64)], [ua.Argument.scalar(ua.NodeIds.Boolean)])]
    node_type = await server.create_custom_object_type(
        2, "MyObjectType", ua.NodeIds.BaseObjectType, properties, variables, methods
    )
    await check_custom_type(node_type, ua.ObjectIds.BaseObjectType, server)
    variables = await node_type.get_variables()
    assert await node_type.get_child_from_string("2:VariableString") in variables
    assert (
        ua.VariantType.String
        == (await (await node_type.get_child_from_string("2:VariableString")).read_data_value()).Value.VariantType
    )
    assert await node_type.get_child_from_string("2:MyEnumVar") in variables
    assert (
        ua.VariantType.Int32
        == (await (await node_type.get_child_from_string("2:MyEnumVar")).read_data_value()).Value.VariantType
    )
    assert ua.NodeIds.ApplicationType == await (await node_type.get_child_from_string("2:MyEnumVar")).read_data_type()
    methods = await node_type.get_methods()
    assert await node_type.get_child_from_string("2:MyMethod") in methods


async def test_create_custom_variable_type_object_id(server):
    type = await server.create_custom_variable_type(
        2,
        "MyVariableType",
        ua.NodeIds.BaseVariableType,
        [("PropertyNum", ua.VariantType.Int32), ("PropertyString", ua.VariantType.String)],
    )
    await check_custom_type(type, ua.ObjectIds.BaseVariableType, server, ua.NodeClass.VariableType)


async def test_create_custom_event_type_node_id(server):
    etype = await server.create_custom_event_type(
        2,
        "MyEvent",
        ua.NodeIds.BaseEventType,
        [("PropertyNum", ua.VariantType.Int32), ("PropertyString", ua.VariantType.String)],
    )
    await check_custom_type(etype, ua.ObjectIds.BaseEventType, server)
    await server.delete_nodes([etype])


async def test_get_event_from_type_node_custom_event(server):
    etype = await server.create_custom_event_type(
        2,
        "MyEvent2",
        ua.NodeIds.BaseEventType,
        [("PropertyNum", ua.VariantType.Int32), ("PropertyString", ua.VariantType.String)],
    )
    ev = await asyncua.common.events.get_event_obj_from_type_node(etype)
    check_custom_event(ev, etype)
    assert 0 == ev.PropertyNum
    assert ev.PropertyString is None
    await server.delete_nodes([etype])


async def test_eventgenerator_custom_event(server):
    etype = await server.create_custom_event_type(
        2,
        "MyEvent3",
        ua.NodeIds.BaseEventType,
        [("PropertyNum", ua.VariantType.Int32), ("PropertyString", ua.VariantType.String)],
    )
    evgen = await server.get_event_generator(etype.nodeid, ua.NodeIds.Server)
    check_eventgenerator_custom_event(evgen, etype, server)
    await check_eventgenerator_source_server(evgen, server)
    assert 0 == evgen.event.PropertyNum
    assert evgen.event.PropertyString is None
    await server.delete_nodes([etype])


async def test_eventgenerator_custom_event_with_variables(server):
    # Here use generic create_custom_object_type
    # Variables are still missing in create_custom_event_type
    properties = [("PropertyNum", ua.VariantType.Int32), ("PropertyString", ua.VariantType.String)]
    variables = [
        ("VariableString", ua.VariantType.String),
        ("MyEnumVar", ua.VariantType.Int32, ua.NodeIds.ApplicationType),
    ]
    etype = await server.create_custom_object_type(2, "MyEvent33", ua.NodeIds.BaseEventType, properties, variables)
    evgen = await server.get_event_generator(etype.nodeid, ua.NodeIds.Server)
    check_eventgenerator_custom_event(evgen, etype, server)
    await check_eventgenerator_source_server(evgen, server)
    assert 0 == evgen.event.PropertyNum
    assert evgen.event.PropertyString is None
    await server.delete_nodes([etype])


async def test_eventgenerator_double_custom_event(server):
    event1 = await server.create_custom_event_type(
        3,
        "MyEvent4",
        ua.NodeIds.BaseEventType,
        [("PropertyNum", ua.VariantType.Int32), ("PropertyString", ua.VariantType.String)],
    )
    event2 = await server.create_custom_event_type(
        4, "MyEvent5", event1.nodeid, [("PropertyBool", ua.VariantType.Boolean), ("PropertyInt", ua.VariantType.Int32)]
    )
    evgen = await server.get_event_generator(event2.nodeid, ua.NodeIds.Server)
    check_eventgenerator_custom_event(evgen, event2, server)
    await check_eventgenerator_source_server(evgen, server)
    # Properties from MyEvent1
    assert 0 == evgen.event.PropertyNum
    assert evgen.event.PropertyString is None
    # Properties from MyEvent2
    assert not evgen.event.PropertyBool
    assert 0 == evgen.event.PropertyInt
    await server.delete_nodes([event1, event2])


async def test_eventgenerator_custom_event_my_object(server):
    objects = server.nodes.objects
    o = await objects.add_object(3, "MyObject")
    etype = await server.create_custom_event_type(
        2,
        "MyEvent6",
        ua.NodeIds.BaseEventType,
        [("PropertyNum", ua.VariantType.Int32), ("PropertyString", ua.VariantType.String)],
    )

    evgen = await server.get_event_generator(etype.nodeid, o.nodeid)
    check_eventgenerator_custom_event(evgen, etype, server)
    await check_event_generator_object(evgen, o)
    assert 0 == evgen.event.PropertyNum
    assert evgen.event.PropertyString is None
    await server.delete_nodes([o, etype])


async def test_context_manager():
    # Context manager calls start() and stop()
    state = [0]

    async def increment_state(self, *args, **kwargs):
        state[0] += 1

    # create server and replace instance methods with dummy methods
    server = Server()
    server.start = increment_state.__get__(server)
    server.stop = increment_state.__get__(server)
    assert state[0] == 0
    async with server:
        # test if server started
        assert 1 == state[0]
    # test if server stopped
    assert 2 == state[0]


async def test_get_node_by_ns(server):
    def get_ns_of_nodes(nodes):
        ns_list = set()
        for node in nodes:
            ns_list.add(node.nodeid.NamespaceIndex)
        return ns_list

    # incase other testss created nodes in unregistered namespace
    _idx_d = await server.register_namespace("dummy1")
    _idx_d = await server.register_namespace("dummy2")
    _idx_d = await server.register_namespace("dummy3")
    # create the test namespaces and vars
    idx_a = await server.register_namespace("a")
    idx_b = await server.register_namespace("b")
    idx_c = await server.register_namespace("c")
    o = server.nodes.objects
    _myvar2 = await o.add_variable(idx_a, "MyBoolVar2", True)
    _myvar3 = await o.add_variable(idx_b, "MyBoolVar3", True)
    _myvar4 = await o.add_variable(idx_c, "MyBoolVar4", True)
    # the tests
    nodes = await ua_utils.get_nodes_of_namespace(server, namespaces=[idx_a, idx_b, idx_c])
    assert 3 == len(nodes)
    assert {idx_a, idx_b, idx_c} == get_ns_of_nodes(nodes)

    nodes = await ua_utils.get_nodes_of_namespace(server, namespaces=[idx_a])
    assert 1 == len(nodes)
    assert {idx_a} == get_ns_of_nodes(nodes)

    nodes = await ua_utils.get_nodes_of_namespace(server, namespaces=[idx_b])
    assert 1 == len(nodes)
    assert {idx_b} == get_ns_of_nodes(nodes)

    nodes = await ua_utils.get_nodes_of_namespace(server, namespaces=["a"])
    assert 1 == len(nodes)
    assert {idx_a} == get_ns_of_nodes(nodes)

    nodes = await ua_utils.get_nodes_of_namespace(server, namespaces=["a", "c"])
    assert 2 == len(nodes)
    assert {idx_a, idx_c} == get_ns_of_nodes(nodes)

    nodes = await ua_utils.get_nodes_of_namespace(server, namespaces="b")
    assert 1 == len(nodes)
    assert {idx_b} == get_ns_of_nodes(nodes)

    nodes = await ua_utils.get_nodes_of_namespace(server, namespaces=idx_b)
    assert 1 == len(nodes)
    assert {idx_b} == get_ns_of_nodes(nodes)
    with pytest.raises(ValueError):
        await ua_utils.get_nodes_of_namespace(server, namespaces="non_existing_ns")


async def test_load_enum_strings(server):
    dt = await server.nodes.enum_data_type.add_data_type(0, "MyStringEnum")
    await dt.add_property(
        0,
        "EnumStrings",
        [ua.LocalizedText("e1"), ua.LocalizedText("e2"), ua.LocalizedText("e3"), ua.LocalizedText("e 4")],
    )
    await server.load_enums()
    e = getattr(ua, "MyStringEnum")
    assert isinstance(e, EnumMeta)
    assert hasattr(e, "e1")
    assert hasattr(e, "e4")
    assert 3 == getattr(e, "e4")


async def test_load_enum_values(server):
    dt = await server.nodes.enum_data_type.add_data_type(0, "MyValuesEnum")
    v1 = ua.EnumValueType(DisplayName=ua.LocalizedText("v1"), Value=2)
    v2 = ua.EnumValueType(DisplayName=ua.LocalizedText("v2"), Value=3)
    v3 = ua.EnumValueType(DisplayName=ua.LocalizedText("v 3 "), Value=4.0)
    await dt.add_property(0, "EnumValues", [v1, v2, v3])
    await server.load_enums()
    e = getattr(ua, "MyValuesEnum")
    assert isinstance(e, EnumMeta)
    assert hasattr(e, "v1")
    assert hasattr(e, "v3")
    assert 4 == getattr(e, "v3")


async def check_eventgenerator_source_server(evgen, server: Server):
    server_node = server.nodes.server
    assert evgen.event.SourceName == (await server_node.read_browse_name()).Name
    assert evgen.event.SourceNode == ua.NodeIds.Server
    assert await server_node.read_event_notifier() == {ua.EventNotifier.SubscribeToEvents}
    refs = await server_node.get_referenced_nodes(
        ua.NodeIds.GeneratesEvent, ua.BrowseDirection.Forward, ua.NodeClass.ObjectType, False
    )
    assert len(refs) >= 1


async def check_event_generator_object(evgen, obj, emitting_node=None):
    assert evgen.event.SourceName == (await obj.read_browse_name()).Name
    assert evgen.event.SourceNode == obj.nodeid

    if not emitting_node:
        assert await obj.read_event_notifier() == {ua.EventNotifier.SubscribeToEvents}
        refs = await obj.get_referenced_nodes(
            ua.NodeIds.GeneratesEvent, ua.BrowseDirection.Forward, ua.NodeClass.ObjectType, False
        )
    else:
        assert await emitting_node.read_event_notifier() == {ua.EventNotifier.SubscribeToEvents}
        refs = await emitting_node.get_referenced_nodes(
            ua.NodeIds.GeneratesEvent, ua.BrowseDirection.Forward, ua.NodeClass.ObjectType, False
        )

    assert evgen.event.EventType in [x.nodeid for x in refs]


async def check_eventgenerator_base_event(evgen, server: Server):
    # we did not receive event generator
    assert evgen is not None
    assert evgen.isession is server.iserver.isession
    check_base_event(evgen.event)


def check_base_event(ev):
    # we did not receive event
    assert ev is not None
    assert isinstance(ev, BaseEvent)
    assert ev.EventType == ua.NodeIds.BaseEventType
    assert ev.Severity == 1


def check_eventgenerator_custom_event(evgen, etype, server: Server):
    # we did not receive event generator
    assert evgen is not None
    assert evgen.isession is server.iserver.isession
    check_custom_event(evgen.event, etype)


def check_custom_event(ev, etype):
    # we did not receive event
    assert ev is not None
    assert isinstance(ev, BaseEvent)
    assert ev.EventType == etype.nodeid
    assert ev.Severity == 1


async def check_custom_type(ntype, base_type, server: Server, node_class=None):
    base = asyncua.Node(server.iserver.isession, ua.NodeId(base_type))
    assert ntype in await base.get_children()
    nodes = await ntype.get_referenced_nodes(
        refs=ua.NodeIds.HasSubtype, direction=ua.BrowseDirection.Inverse, includesubtypes=True
    )
    assert base == nodes[0]
    if node_class:
        assert node_class == await ntype.read_node_class()
    properties = await ntype.get_properties()
    assert properties is not None
    assert len(properties) == 2
    assert await ntype.get_child_from_string("2:PropertyNum") in properties
    assert (
        await (await ntype.get_child_from_string("2:PropertyNum")).read_data_value()
    ).Value.VariantType == ua.VariantType.Int32
    assert await ntype.get_child_from_string("2:PropertyString") in properties
    assert (
        await (await ntype.get_child_from_string("2:PropertyString")).read_data_value()
    ).Value.VariantType == ua.VariantType.String


async def test_server_read_write_attribute_value(server: Server):
    node = await server.get_objects_node().add_variable(0, "TestVar", 0, varianttype=ua.VariantType.Int64)
    dv = server.read_attribute_value(node.nodeid, attr=ua.AttributeIds.Value)
    assert dv.Value is not None
    assert dv.Value.Value == 0
    dv = ua.DataValue(Value=ua.Variant(Value=5, VariantType=ua.VariantType.Int64))
    await server.write_attribute_value(node.nodeid, dv, attr=ua.AttributeIds.Value)
    dv = server.read_attribute_value(node.nodeid, attr=ua.AttributeIds.Value)
    assert dv.Value is not None
    assert dv.Value.Value == 5
    await server.delete_nodes([node])


async def test_server_write_attribute_value_raises_on_unknown_node(server: Server):
    dv = ua.DataValue(Value=ua.Variant(Value=5, VariantType=ua.VariantType.Int64))
    with pytest.raises(ua.uaerrors.BadNodeIdUnknown):
        await server.write_attribute_value(ua.NodeId.string("does-not-exist", 3), dv)


async def test_server_read_set_attribute_value_callback(server: Server):
    node = await server.get_objects_node().add_variable(0, "TestVar", 0, varianttype=ua.VariantType.Int64)
    dv = server.read_attribute_value(node.nodeid, attr=ua.AttributeIds.Value)
    assert dv.Value is not None
    assert dv.Value.Value == 0

    def callback(nodeid, attr):
        return ua.DataValue(Value=ua.Variant(Value=5, VariantType=ua.VariantType.Int64))

    server.set_attribute_value_callback(node.nodeid, callback, attr=ua.AttributeIds.Value)
    dv = server.read_attribute_value(node.nodeid, attr=ua.AttributeIds.Value)
    assert dv.Value is not None
    assert dv.Value.Value == 5

    dv = ua.DataValue(Value=ua.Variant(Value=10, VariantType=ua.VariantType.Int64))
    await server.write_attribute_value(node.nodeid, dv, attr=ua.AttributeIds.Value)
    dv = server.read_attribute_value(node.nodeid, attr=ua.AttributeIds.Value)
    assert dv.Value is not None
    assert dv.Value.Value == 10

    await server.delete_nodes([node])


async def test_add_nodes_rejects_unknown_node_attributes(server: Server):
    item = ua.AddNodesItem(
        RequestedNewNodeId=ua.NodeId("UnknownAttributes", 2),
        BrowseName=ua.QualifiedName("UnknownAttributes", 2),
        ParentNodeId=ua.NodeId(ua.ObjectIds.ObjectsFolder),
        ReferenceTypeId=ua.NodeId(ua.ObjectIds.Organizes),
        NodeClass=ua.NodeClass.Object,
        NodeAttributes=ua.ExtensionObject(),
    )
    [result] = server.iserver.node_mgt_service.add_nodes([item])
    assert result.StatusCode == ua.StatusCode(ua.StatusCodes.BadNodeAttributesInvalid)
    assert ua.NodeId("UnknownAttributes", 2) not in server.iserver.aspace


async def test_attribute_callbacks_receive_attribute_ids_for_wire_reads_and_writes(server: Server):
    node = await server.get_objects_node().add_variable(0, "TestVar", 0, varianttype=ua.VariantType.Int64)
    received = []

    def callback(nodeid, attr):
        received.append(attr)
        return ua.DataValue(Value=ua.Variant(Value=5, VariantType=ua.VariantType.Int64))

    def setter(node_data, attr, value):
        received.append(attr)

    server.set_attribute_value_callback(node.nodeid, callback, attr=ua.AttributeIds.Value)
    server.set_attribute_value_setter(node.nodeid, setter, attr=ua.AttributeIds.Value)
    service = server.iserver.attribute_service
    service.read(ua.ReadParameters(NodesToRead=[ua.ReadValueId(NodeId=node.nodeid, AttributeId=13)]))
    dv = ua.DataValue(Value=ua.Variant(Value=10, VariantType=ua.VariantType.Int64))
    await service.write(ua.WriteParameters(NodesToWrite=[ua.WriteValue(NodeId=node.nodeid, AttributeId=13, Value=dv)]))
    assert [type(attr) for attr in received] == [ua.AttributeIds, ua.AttributeIds]

    await server.delete_nodes([node])


async def test_server_read_set_attribute_value_setter(server: Server):
    node = await server.get_objects_node().add_variable(0, "TestVar", 0, varianttype=ua.VariantType.Int64)
    dv = server.read_attribute_value(node.nodeid, attr=ua.AttributeIds.Value)
    assert dv.Value is not None
    assert dv.Value.Value == 0

    def setter(node_data, attr, value):
        if value.Value.Value > 100:
            raise ua.uaerrors.BadOutOfRange()
        node_data.attributes[attr].value = value

    server.set_attribute_value_setter(node.nodeid, setter, attr=ua.AttributeIds.Value)

    dv = ua.DataValue(Value=ua.Variant(Value=10, VariantType=ua.VariantType.Int64))
    await server.write_attribute_value(node.nodeid, dv, attr=ua.AttributeIds.Value)
    dv = server.read_attribute_value(node.nodeid, attr=ua.AttributeIds.Value)
    assert dv.Value is not None
    assert dv.Value.Value == 10

    dv = ua.DataValue(Value=ua.Variant(Value=101, VariantType=ua.VariantType.Int64))
    try:
        await server.write_attribute_value(node.nodeid, dv, attr=ua.AttributeIds.Value)
    except Exception as e:
        assert isinstance(e, ua.uaerrors.BadOutOfRange)
    dv = server.read_attribute_value(node.nodeid, attr=ua.AttributeIds.Value)
    assert dv.Value is not None
    assert dv.Value.Value == 10

    await server.delete_nodes([node])


@pytest.fixture(scope="function")
def restore_transport_limits_server(server: Server):
    # Restore limits after test
    assert server.bserver is not None
    max_recv = server.bserver.limits.max_recv_buffer
    max_chunk_count = server.bserver.limits.max_chunk_count
    yield server
    server.bserver.limits.max_recv_buffer = max_recv
    server.bserver.limits.max_chunk_count = max_chunk_count


async def test_message_limits_fail_write(restore_transport_limits_server: Server):
    server = restore_transport_limits_server
    assert server.bserver is not None
    server.bserver.limits.max_recv_buffer = 1024
    server.bserver.limits.max_send_buffer = 10240000
    server.bserver.limits.max_chunk_count = 10
    test_string = b"a" * 100 * 1024
    n = await server.nodes.objects.add_variable(1, "MyLimitVariable", test_string)
    await n.set_writable(True)
    client = Client(server.endpoint.geturl())
    # This should trigger a UA error because the message is too large
    async with client:
        n = client.get_node(n.nodeid)
        await n.read_value()
        with pytest.raises(ua.uaerrors.BadRequestTooLarge):
            await n.write_value(test_string, ua.VariantType.ByteString)


async def test_message_limits_fail_read(restore_transport_limits_server: Server):
    server = restore_transport_limits_server
    assert server.bserver is not None
    server.bserver.limits.max_recv_buffer = 10240000
    server.bserver.limits.max_send_buffer = 1024
    server.bserver.limits.max_chunk_count = 10
    test_string = b"a" * 100 * 1024
    n = await server.nodes.objects.add_variable(1, "MyLimitVariable", test_string)
    await n.set_writable(True)
    client = Client(server.endpoint.geturl())
    # This should trigger a UA error because the message is too large
    async with client:
        n = client.get_node(n.nodeid)
        await n.write_value(test_string, ua.VariantType.ByteString)
        with pytest.raises(ua.uaerrors.BadRequestTooLarge):
            await n.read_value()


async def test_message_limits_works(restore_transport_limits_server: Server):
    server = restore_transport_limits_server
    # server.bserver.limits.max_recv_buffer = 1024
    assert server.bserver is not None
    server.bserver.limits.max_send_buffer = 1024
    server.bserver.limits.max_chunk_count = 10
    n = await server.nodes.objects.add_variable(1, "MyLimitVariable2", "t")
    await n.set_writable(True)
    client = Client(server.endpoint.geturl())
    # Test that chunks are working correct
    async with client:
        n = client.get_node(n.nodeid)
        test_string = "a" * (1024 * 5)
        await n.write_value(test_string, ua.VariantType.String)
        await n.read_value()


@pytest.mark.skip(reason="broken with older python version in CI")
async def test_loading_shelf(tmp_path: Path):
    demo_shelf_file: Path = tmp_path / "some_shelf"

    # create cache file
    server = Server()
    await server.init(shelf_file=demo_shelf_file)
    del server

    # modify cache content
    id = ua.NodeIds.Server_ServerStatus_SecondsTillShutdown
    sh = shelve.open(str(demo_shelf_file), "w", writeback=True)
    obj = sh[id.to_string()]
    obj.attributes[ua.AttributeIds.Value].value = ua.DataValue.from_python(123)
    sh[id.to_string()] = obj  # reassign to ensure re-pickling
    nod = obj.attributes[ua.AttributeIds.Value]
    sh.close()

    # ensure that we are actually loading from the cache
    server = Server()
    await server.init(shelf_file=demo_shelf_file)
    sh2 = shelve.open(str(demo_shelf_file), "w", writeback=False)
    nod2 = sh2[id.to_string()].attributes[ua.AttributeIds.Value]
    assert nod.value == nod2.value
    assert await server.get_node(id).read_value() == 123


@pytest.mark.parametrize("name", ["some_shelf", "some.shelf"])
async def test_existing_shelf_is_loaded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    make_shelf = Mock()
    monkeypatch.setattr(AddressSpace, "make_aspace_shelf", make_shelf)
    shelf_file = tmp_path / name
    nodeid = ua.NodeId(ua.ObjectIds.RootFolder)
    shelf: shelve.Shelf[NodeData] = shelve.Shelf(dbm.dumb.open(str(shelf_file), "n"))
    with shelf:
        shelf[nodeid.to_string()] = NodeData(nodeid)

    iserver = InternalServer()
    await iserver.load_standard_address_space(shelf_file)

    make_shelf.assert_not_called()
    assert iserver.aspace[nodeid].nodeid == nodeid
    assert list(iserver.aspace.keys()) == [nodeid]


async def test_standard_address_space_is_imported_in_a_worker_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    module_name = f"{standard_address_space.__name__}.standard_address_space"
    importing_threads: list[int] = []

    class RecordingFinder(MetaPathFinder):
        def find_spec(self, fullname: str, path: object, target: object = None) -> None:
            if fullname == module_name:
                importing_threads.append(threading.get_ident())

    monkeypatch.setattr(sys, "meta_path", [RecordingFinder(), *sys.meta_path])
    monkeypatch.delitem(sys.modules, module_name, raising=False)
    monkeypatch.delattr(standard_address_space, "standard_address_space", raising=False)
    iserver = InternalServer()
    await iserver.load_standard_address_space()

    assert len(importing_threads) == 1
    assert importing_threads != [threading.get_ident()]
    assert ua.NodeId(ua.ObjectIds.RootFolder) in iserver.aspace


async def test_null_auth(server):
    """
    OPC-UA Specification Part 4, 5.6.3 specifies that a:
    > Null or empty user token shall always be interpreted as anonymous

    Ensure a Null token is accepted as an anonymous connection token.
    """
    client = Client(server.endpoint.geturl())

    # Modify the authentication creation in the client request
    def _add_null_auth(self, params):
        params.UserIdentityToken = ua.ExtensionObject(ua.NodeIds.Null)

    client._add_anonymous_auth = _add_null_auth.__get__(client, Client)
    # Attempt to connect, this should be accepted without error
    async with client:
        pass


async def test_start_server_when_port_is_in_use(server: Server):
    server2 = Server()
    await server2.init()
    url = server.endpoint.geturl()
    server2.set_endpoint(url)  # try to bind on the same endpoint as an already running server
    with pytest.raises(OSError):
        await server2.start()
    # now it should still be possible to stop the server with exceptions
    await server2.stop()


def test_import_asyncua_does_not_import_generated_standard_address_space_services():
    """
    Regression test verifying that importing top-level asyncua does not
    import the server standard address-space.

    See https://github.com/FreeOpcUa/opcua-asyncio/issues/1977
    """
    code = """
import sys
import asyncua

loaded = [
    name for name in sys.modules
    if (
        name.startswith("asyncua.server.standard_address_space.standard_address_space_services")
        or name == "asyncua.server.standard_address_space.standard_address_space"
    )
]
assert not loaded, loaded
"""

    # Subprocess required to avoid interference from other tests that
    # may already have imported server modules.
    subprocess.run(
        [sys.executable, "-c", code],
        check=True,
    )


async def test_set_application_uri_updates_server_array(server):
    """set_application_uri must update both NamespaceArray[1] and ServerArray[0] (GH-1966)."""
    new_uri = "urn:freeopcua:python:server:test_server_array"
    await server.set_application_uri(new_uri)

    ns = await server.get_node(ua.NodeIds.Server_NamespaceArray).read_value()
    sa = await server.get_node(ua.NodeIds.Server_ServerArray).read_value()
    assert ns[1] == new_uri
    assert sa[0] == new_uri
    assert server.get_application_uri() == new_uri


async def test_transport_limit_error_closes_the_connection(restore_transport_limits_server: Server, caplog):
    server = restore_transport_limits_server
    assert server.bserver is not None
    server.bserver.limits.max_recv_buffer = 1024
    server.bserver.limits.max_send_buffer = 10240000
    server.bserver.limits.max_chunk_count = 10
    test_string = b"a" * 100 * 1024
    n = await server.nodes.objects.add_variable(1, "MyClosingLimitVariable", test_string)
    await n.set_writable(True)

    client = Client(server.endpoint.geturl())
    with caplog.at_level(logging.ERROR, logger="asyncua.server.binary_server_asyncio"):
        async with client:
            node = client.get_node(n.nodeid)
            with pytest.raises(ua.uaerrors.BadRequestTooLarge):
                await node.write_value(test_string, ua.VariantType.ByteString)
            await asyncio.sleep(0.2)

    assert "Exception raised while processing message from client" not in caplog.text

    async with Client(server.endpoint.geturl()) as fresh:
        assert await fresh.nodes.server_state.read_value() is not None


async def test_process_message_logs_a_request_without_session_as_access_denied(
    caplog: pytest.LogCaptureFixture,
) -> None:
    transport = Mock()
    processor = UaProcessor(Mock(), transport, TransportLimits())
    processor._connection = Mock()
    read_request = ua.NodeId(ua.ObjectIds.ReadRequest_Encoding_DefaultBinary)
    body = Buffer(nodeid_to_binary(read_request) + struct_to_binary(ua.RequestHeader()))

    with caplog.at_level(logging.WARNING, logger="asyncua.server.uaprocessor"):
        keep_open = await processor.process_message(ua.SequenceHeader(), body)

    assert keep_open is True
    assert "Someone attempted to do something they are not permitted to do" in caplog.text
    fault = struct_from_binary(ua.ServiceFault, Buffer(processor._connection.message_to_binary.call_args.args[0]))
    assert fault.ResponseHeader.ServiceResult == ua.StatusCode(ua.StatusCodes.BadUserAccessDenied)


async def test_process_reports_the_connection_should_close_on_a_limit_error():
    processor = UaProcessor.__new__(UaProcessor)
    processor._transport = Mock()
    connection = Mock()
    connection.receive_from_header_and_body.side_effect = ua.uaerrors.BadRequestTooLarge()
    processor._connection = connection

    keep_open = await processor.process(Mock(), Mock())

    assert processor._transport.write.called, "the error message is sent before closing"
    assert keep_open is False


async def test_process_rejects_a_repeated_hello_and_closes_the_connection() -> None:
    transport = Mock()
    processor = UaProcessor(Mock(), transport, TransportLimits())
    connection = Mock()
    connection.receive_from_header_and_body.return_value = ua.Hello()
    processor._connection = connection

    assert await processor.process(Mock(), Mock()) is True
    assert transport.write.call_args.args[0].startswith(b"ACKF")

    keep_open = await processor.process(Mock(), Mock())

    assert transport.write.call_args.args[0].startswith(b"ERRF")
    assert keep_open is False


@pytest.mark.parametrize(("receive_size", "send_size"), [(0, 65535), (8191, 65535), (65535, 0), (65535, 8191)])
async def test_process_rejects_a_hello_below_the_minimum_buffer_size(receive_size: int, send_size: int) -> None:
    transport = Mock()
    limits = TransportLimits()
    processor = UaProcessor(Mock(), transport, limits)
    connection = Mock()
    connection.receive_from_header_and_body.return_value = ua.Hello(
        ReceiveBufferSize=receive_size, SendBufferSize=send_size
    )
    processor._connection = connection

    keep_open = await processor.process(Mock(), Mock())

    assert transport.write.call_args.args[0].startswith(b"ERRF")
    assert keep_open is False
    assert processor._limits == limits


@pytest.mark.parametrize("server_buffer_size", [65535, 1024])
async def test_process_accepts_a_hello_with_the_minimum_buffer_size(server_buffer_size: int) -> None:
    transport = Mock()
    processor = UaProcessor(Mock(), transport, TransportLimits(server_buffer_size, server_buffer_size))
    connection = Mock()
    connection.receive_from_header_and_body.return_value = ua.Hello(ReceiveBufferSize=8192, SendBufferSize=8192)
    processor._connection = connection

    assert await processor.process(Mock(), Mock()) is True
    assert transport.write.call_args.args[0].startswith(b"ACKF")


async def test_server_closes_the_connection_on_a_hello_below_the_minimum_buffer_size(server: Server) -> None:
    url = server.endpoint.geturl()
    reader, writer = await asyncio.open_connection(server.endpoint.hostname, server.endpoint.port)
    writer.write(uatcp_to_binary(ua.MessageType.Hello, ua.Hello(ReceiveBufferSize=0, EndpointUrl=url)))

    try:
        head = await asyncio.wait_for(reader.readexactly(8), 5)
        assert head.startswith(b"ERRF")
        body = await asyncio.wait_for(reader.read(), 5)
    finally:
        writer.close()
        await writer.wait_closed()

    error = struct_from_binary(ua.ErrorMessage, Buffer(body))
    assert error.Error.value == ua.StatusCodes.BadTcpInternalError

    async with Client(url) as client:
        assert await client.nodes.server_state.read_value() is not None


async def test_browse_with_subtypes_follows_reference_type_changes(server: Server) -> None:
    idx = await server.register_namespace("http://test.org/subtype-cache")
    parent = await server.nodes.objects.add_object(idx, "SubtypeCacheParent")
    target = await server.nodes.objects.add_object(idx, "SubtypeCacheTarget")
    reftype = await server.get_node(ua.NodeIds.NonHierarchicalReferences).add_reference_type(idx, "SubtypeCacheRef")
    has_child = server.get_node(ua.NodeIds.HasChild)
    await parent.add_reference(target.nodeid, reftype.nodeid)

    async def related() -> list[ua.NodeId]:
        nodes = await parent.get_referenced_nodes(ua.NodeIds.HasChild, ua.BrowseDirection.Forward)
        return [node.nodeid for node in nodes]

    assert await related() == []
    await has_child.add_reference(reftype.nodeid, ua.NodeIds.HasSubtype)
    assert await related() == [target.nodeid]
    await has_child.delete_reference(reftype.nodeid, ua.NodeIds.HasSubtype)
    assert await related() == []
    await has_child.add_reference(reftype.nodeid, ua.NodeIds.HasSubtype)
    assert await related() == [target.nodeid]
    await reftype.delete()
    assert await related() == []


async def test_duplicate_property_check_on_a_node_with_many_references(server: Server) -> None:
    idx = await server.register_namespace("http://test.org/reference-index")
    parent = await server.nodes.objects.add_object(idx, "ReferenceIndexParent")
    props = [await parent.add_property(idx, f"Prop{i}", i) for i in range(40)]

    async def add_duplicate(name: str) -> None:
        with pytest.raises(ua.UaStatusCodeError) as excinfo:
            await parent.add_property(idx, name, 0)
        assert excinfo.value.code == ua.StatusCodes.BadBrowseNameDuplicated

    await add_duplicate("Prop7")
    await props[7].delete()
    props[7] = await parent.add_property(idx, "Prop7", 7)
    await add_duplicate("Prop7")

    await props[8].write_attribute(
        ua.AttributeIds.BrowseName, ua.DataValue(ua.Variant.from_python(ua.QualifiedName("Renamed", idx)))
    )
    await add_duplicate("Renamed")
    await parent.add_property(idx, "Prop8", 8)

    await parent.add_reference(props[0].nodeid, ua.NodeIds.HasComponent)
    await parent.add_reference(props[0].nodeid, ua.NodeIds.HasComponent)
    assert (
        len(await parent.get_references(ua.NodeIds.HasComponent, ua.BrowseDirection.Forward, includesubtypes=False))
        == 1
    )
    assert len(await parent.get_properties()) == 41


async def test_bind_condition_methods_true_keeps_the_default_severity(server):
    standard_events = server.iserver.subscription_service.standard_events
    saved_events = dict(standard_events)
    saved_flag = server.iserver.bind_condition_methods
    server.iserver.bind_condition_methods = True
    try:
        await server.iserver.setup_condition_methods()
        severity = standard_events[ua.ObjectIds.RefreshStartEventType].event.Severity
        assert severity is not True
    finally:
        server.iserver.bind_condition_methods = saved_flag
        standard_events.clear()
        standard_events.update(saved_events)


async def test_state_machine_install_reuses_an_existing_transition_time(server):
    state_machine = StateMachine(server, server.nodes.objects, 0, "ProgramStateMachine")
    state_machine._state_machine_type = ua.NodeId(ua.ObjectIds.ProgramStateMachineType)

    await state_machine.install(optionals=True)

    node = await server.nodes.objects.get_child_from_string("0:ProgramStateMachine")
    last_transition = await node.get_child_from_string("0:LastTransition")
    names = [(await child.read_browse_name()).Name for child in await last_transition.get_children()]
    assert names.count("TransitionTime") == 1
    await server.delete_nodes([node], recursive=True)


async def test_program_state_machine_phase_two(server: Server) -> None:
    idx = await server.register_namespace("http://test.program.statemachine")
    machine = asyncua.ProgramStateMachine(server, server.nodes.objects, idx, "TestProgramStateMachine")
    await machine.install(optionals=True)

    assert set(machine._states_by_name) == {"Halted", "Ready", "Running", "Suspended"}
    assert {name: state.number for name, state in machine._states_by_name.items()} == {
        "Halted": 11,
        "Ready": 12,
        "Running": 13,
        "Suspended": 14,
    }
    assert {name: state.id.Value for name, state in machine._states_by_name.items()} == {
        "Halted": ua.NodeId(2406, 0),
        "Ready": ua.NodeId(2400, 0),
        "Running": ua.NodeId(2402, 0),
        "Suspended": ua.NodeId(2404, 0),
    }
    assert machine.transition_map is not None
    child_names = {(await child.read_browse_name()).Name for child in await machine._state_machine_node.get_children()}
    assert not {"Halted", "Ready", "Running", "Suspended", "HaltedToReady", "ReadyToRunning"} & child_names

    captured: list[dict] = []
    evgen = machine._evgen
    original_trigger = evgen.trigger

    async def spy_trigger(*args, **kwargs) -> None:
        event = evgen.event
        captured.append(
            {
                "Message": event.Message,
                "FromState/Id": getattr(event, "FromState/Id"),
                "ToState/Id": getattr(event, "ToState/Id"),
                "Transition": event.Transition,
                "Transition/Id": getattr(event, "Transition/Id"),
                "IntermediateResult": getattr(event, "IntermediateResult", None),
            }
        )
        await original_trigger(*args, **kwargs)

    evgen.trigger = spy_trigger
    try:
        start_method = await machine._state_machine_node.get_child_from_string("0:Start")
        with pytest.raises(ua.UaStatusCodeError):
            await machine._state_machine_node.call_method(start_method.nodeid)
        assert captured == []

        reset_method = await machine._state_machine_node.get_child_from_string("0:Reset")
        await machine._state_machine_node.call_method(reset_method.nodeid)
        assert machine._current_state.name == "Ready"

        await machine._state_machine_node.call_method(start_method.nodeid)
        assert machine._current_state.name == "Running"
        current_state = await machine._state_machine_node.get_child_from_string("0:CurrentState")
        current_state_id = await current_state.get_child_from_string("0:Id")
        assert await current_state_id.read_value() == ua.NodeId(2402, 0)

        assert [event["IntermediateResult"].Value for event in captured] == ["Ready", "Running"]
        assert [event["FromState/Id"].Value for event in captured] == [
            ua.NodeId(2406, 0),
            ua.NodeId(2400, 0),
        ]
        assert [event["ToState/Id"].Value for event in captured] == [
            ua.NodeId(2400, 0),
            ua.NodeId(2402, 0),
        ]
        assert [event["Transition/Id"].Value for event in captured] == [
            ua.NodeId(2408, 0),
            ua.NodeId(2410, 0),
        ]

        await machine.suspend(server.nodes.objects.nodeid)
        assert machine._current_state.name == "Suspended"
        await machine.resume(server.nodes.objects.nodeid)
        assert machine._current_state.name == "Running"
        await machine.halt(server.nodes.objects.nodeid)
        assert machine._current_state.name == "Halted"
        assert captured[-1]["IntermediateResult"].Value == "Halted"
        assert getattr(evgen.event, "IntermediateResult") is None

        last_transition = await machine._state_machine_node.get_child_from_string("0:LastTransition")
        last_transition_name = await last_transition.read_value()
        assert last_transition_name.Text == "RunningToHalted"
        last_transition_id = await last_transition.get_child_from_string("0:Id")
        assert await last_transition_id.read_value() == ua.NodeId(2412, 0)
        await machine.reset(server.nodes.objects.nodeid)
        assert machine._current_state.name == "Ready"
    finally:
        evgen.trigger = original_trigger

    results = await asyncio.gather(
        machine.start(server.nodes.objects.nodeid),
        machine.start(server.nodes.objects.nodeid),
        return_exceptions=True,
    )
    failures = [result for result in results if isinstance(result, BaseException)]
    assert len(failures) == 1
    assert failures[0].code == ua.StatusCodes.BadInvalidState
    assert machine._current_state.name == "Running"

    event_filter = await server.get_event_filter([ua.NodeId(ua.ObjectIds.ProgramTransitionEventType)])
    event_fields = machine._evgen.event.to_event_fields(event_filter.SelectClauses)
    for event_field in event_fields:
        variant_to_binary(event_field)


async def test_program_state_machine_writes_mandatory_last_transition_properties(server: Server) -> None:
    idx = await server.register_namespace("http://test.program.statemachine.mandatory")
    machine = asyncua.ProgramStateMachine(server, server.nodes.objects, idx, "MandatoryLastTransitionProgram")
    await machine.install()

    await machine.reset(server.nodes.objects.nodeid)
    await machine.start(server.nodes.objects.nodeid)

    last_transition = await machine._state_machine_node.get_child_from_string("0:LastTransition")
    assert (await last_transition.read_value()).Text == "ReadyToRunning"
    last_transition_id = await last_transition.get_child_from_string("0:Id")
    assert await last_transition_id.read_value() == ua.NodeId(2410, 0)
    last_transition_number = await last_transition.get_child_from_string("0:Number")
    assert await last_transition_number.read_value() == 2
    transition_time = await last_transition.get_child_from_string("0:TransitionTime")
    assert isinstance(await transition_time.read_value(), datetime)


async def test_specialized_state_machines_phase_two(server: Server) -> None:
    idx = await server.register_namespace("http://test.specialized.statemachines")

    exclusive = asyncua.ExclusiveLimitStateMachine(server, server.nodes.objects, idx, "TestExclusiveLimit")
    await exclusive.install(optionals=True)
    assert set(exclusive._states_by_name) == {"LowLow", "Low", "High", "HighHigh"}
    assert {name: state.number for name, state in exclusive._states_by_name.items()} == {
        "LowLow": 4,
        "Low": 3,
        "High": 2,
        "HighHigh": 1,
    }
    assert {name: state.id.Value for name, state in exclusive._states_by_name.items()} == {
        "LowLow": ua.NodeId(9335, 0),
        "Low": ua.NodeId(9333, 0),
        "High": ua.NodeId(9331, 0),
        "HighHigh": ua.NodeId(9329, 0),
    }
    child_names = {
        (await child.read_browse_name()).Name for child in await exclusive._state_machine_node.get_children()
    }
    assert not {"LowLow", "Low", "High", "HighHigh"} & child_names
    available_states = await exclusive._state_machine_node.get_child_from_string("0:AvailableStates")
    assert set(await available_states.read_value()) == {
        ua.NodeId(9335, 0),
        ua.NodeId(9333, 0),
        ua.NodeId(9331, 0),
        ua.NodeId(9329, 0),
    }
    available_transitions = await exclusive._state_machine_node.get_child_from_string("0:AvailableTransitions")
    assert set(await available_transitions.read_value()) == {
        ua.NodeId(9337, 0),
        ua.NodeId(9338, 0),
        ua.NodeId(9339, 0),
        ua.NodeId(9340, 0),
    }
    await exclusive.set_limits(-20, -10, 10, 20)
    assert (await exclusive.set_value(15)).name == "High"
    assert (await exclusive.set_value(-30)).name == "LowLow"

    file_transfer = asyncua.FileTransferStateMachine(server, server.nodes.objects, idx, "TestFileTransfer")
    await file_transfer.install(optionals=True)
    assert {name: state.number for name, state in file_transfer._states_by_name.items()} == {
        "Idle": 1,
        "ReadPrepare": 2,
        "ReadTransfer": 3,
        "ApplyWrite": 4,
        "Error": 5,
    }
    assert {name: state.id.Value for name, state in file_transfer._states_by_name.items()} == {
        "Idle": ua.NodeId(15815, 0),
        "ReadPrepare": ua.NodeId(15817, 0),
        "ReadTransfer": ua.NodeId(15819, 0),
        "ApplyWrite": ua.NodeId(15821, 0),
        "Error": ua.NodeId(15823, 0),
    }
    await file_transfer._state_machine_node.get_child_from_string("0:Reset")
    await file_transfer.generate_file_for_read(server.nodes.objects.nodeid)
    assert file_transfer._current_state.name == "ReadTransfer"
    file_transfer_last_transition = await file_transfer._state_machine_node.get_child_from_string("0:LastTransition")
    file_transfer_last_transition_id = await file_transfer_last_transition.get_child_from_string("0:Id")
    assert await file_transfer_last_transition_id.read_value() == ua.NodeId(15827, 0)
    await file_transfer.request_file_transfer(server.nodes.objects.nodeid)
    assert file_transfer._current_state.name == "Idle"
    await file_transfer.generate_file_for_write(server.nodes.objects.nodeid)
    assert file_transfer._current_state.name == "ApplyWrite"
    await file_transfer.fail("test failure")
    assert file_transfer._current_state.name == "Error"
    await file_transfer.reset(server.nodes.objects.nodeid)
    assert file_transfer._current_state.name == "Idle"

    shelved = asyncua.ShelvedStateMachine(server, server.nodes.objects, idx, "TestShelved")
    await shelved.install(optionals=True)
    assert {name: state.number for name, state in shelved._states_by_name.items()} == {
        "Unshelved": 1,
        "TimedShelved": 2,
        "OneShotShelved": 3,
    }
    assert {name: state.id.Value for name, state in shelved._states_by_name.items()} == {
        "Unshelved": ua.NodeId(2930, 0),
        "TimedShelved": ua.NodeId(2932, 0),
        "OneShotShelved": ua.NodeId(2933, 0),
    }
    await shelved._state_machine_node.get_child_from_string("0:UnshelveTime")
    await shelved.oneShotShelve(server.nodes.objects.nodeid)
    assert shelved._current_state.name == "OneShotShelved"
    last_transition = await shelved._state_machine_node.get_child_from_string("0:LastTransition")
    assert (await last_transition.read_value()).Text == "UnshelvedToOneShotShelved"
    last_transition_id = await last_transition.get_child_from_string("0:Id")
    assert await last_transition_id.read_value() == ua.NodeId(2936, 0)
    await shelved.unshelve(server.nodes.objects.nodeid)
    assert shelved._current_state.name == "Unshelved"
    await shelved.timedShelve(server.nodes.objects.nodeid, ua.Variant(50, ua.VariantType.UInt32))
    assert shelved._current_state.name == "TimedShelved"
    await shelved.oneShotShelve(server.nodes.objects.nodeid)
    await asyncio.sleep(0.08)
    assert shelved._current_state.name == "OneShotShelved"


async def test_shelved_state_machine_rejected_timed_shelve_keeps_timer(server: Server) -> None:
    idx = await server.register_namespace("http://test.shelved.statemachine.rejected")
    shelved = asyncua.ShelvedStateMachine(server, server.nodes.objects, idx, "RejectedShelved")
    await shelved.install(optionals=True)
    await shelved.timedShelve(server.nodes.objects.nodeid, ua.Variant(100, ua.VariantType.UInt32))
    assert shelved._current_state.name == "TimedShelved"
    current_state = await shelved._state_machine_node.get_child_from_string("0:CurrentState")
    current_state_id = await current_state.get_child_from_string("0:Id")
    assert await current_state_id.read_value() == ua.NodeId(2932, 0)

    with pytest.raises(ua.uaerrors.BadConditionAlreadyShelved):
        await shelved.timedShelve(server.nodes.objects.nodeid, ua.Variant(100, ua.VariantType.UInt32))
    assert shelved._current_state.name == "TimedShelved"
    assert shelved._shelve_task is not None
    assert not shelved._shelve_task.done()

    await asyncio.sleep(0.15)
    assert shelved._current_state.name == "Unshelved"


async def test_shelved_state_machine_emits_transition_events(server: Server) -> None:
    idx = await server.register_namespace("http://test.shelved.statemachine.events")
    shelved = asyncua.ShelvedStateMachine(server, server.nodes.objects, idx, "EventShelved")
    await shelved.install(optionals=True)

    captured: list[str] = []
    evgen = shelved._evgen
    original_trigger = evgen.trigger

    async def spy_trigger(*args, **kwargs) -> None:
        captured.append(evgen.event.Message.Text)
        await original_trigger(*args, **kwargs)

    evgen.trigger = spy_trigger
    try:
        await shelved.timedShelve(server.nodes.objects.nodeid, ua.Variant(100, ua.VariantType.UInt32))
        assert shelved._current_state.name == "TimedShelved"
        await shelved.unshelve(server.nodes.objects.nodeid)
        assert shelved._current_state.name == "Unshelved"
        await shelved.timedShelve(server.nodes.objects.nodeid, ua.Variant(50, ua.VariantType.UInt32))
        await asyncio.sleep(0.15)
        assert shelved._current_state.name == "Unshelved"
        await shelved.oneShotShelve(server.nodes.objects.nodeid)
        assert shelved._current_state.name == "OneShotShelved"
    finally:
        evgen.trigger = original_trigger

    assert captured == [
        "Alarm timed shelved",
        "Alarm unshelved",
        "Alarm timed shelved",
        "Timed shelving expired",
        "Alarm one-shot shelved",
    ]


async def test_shelved_state_machine_rejects_calls_in_the_wrong_state(server: Server) -> None:
    idx = await server.register_namespace("http://test.shelved.statemachine.wrong.state")
    shelved = asyncua.ShelvedStateMachine(server, server.nodes.objects, idx, "WrongStateShelved")
    await shelved.install(optionals=True)
    parent = server.nodes.objects.nodeid

    with pytest.raises(ua.uaerrors.BadConditionNotShelved):
        await shelved.unshelve(parent)
    await shelved.oneShotShelve(parent)
    with pytest.raises(ua.uaerrors.BadConditionAlreadyShelved):
        await shelved.oneShotShelve(parent)
    results = await asyncio.gather(shelved.unshelve(parent), shelved.unshelve(parent), return_exceptions=True)
    assert results[0] == []
    assert isinstance(results[1], ua.uaerrors.BadConditionNotShelved)
    assert shelved._current_state.name == "Unshelved"


@pytest.mark.parametrize(
    "nodeid",
    [
        ua.ObjectIds.BaseVariableType,
        ua.ObjectIds.BaseDataVariableType,
        ua.ObjectIds.PropertyType,
        ua.ObjectIds.StateVariableType_Id,
        ua.ObjectIds.TransitionVariableType_Id,
    ],
)
async def test_standard_variable_without_datatype_defaults_to_base_data_type(server: Server, nodeid: int) -> None:
    datatype = await server.get_node(ua.NodeId(nodeid)).read_data_type()
    assert datatype == ua.NodeId(ua.ObjectIds.BaseDataType)


async def test_statemachine_change_state(server: Server) -> None:
    idx = await server.register_namespace("http://test.statemachine")
    statemachine = StateMachine(server, server.nodes.objects, idx, "TestStateMachine")
    await statemachine.install(optionals=True)
    idle = State("State-Id-1", "Idle", 1)
    running = State("State-Id-2", "Running", 2)
    await statemachine.add_state(idle, state_type=ua.NodeId(ua.ObjectIds.InitialStateType))
    await statemachine.add_state(running)
    await statemachine.change_state(idle)
    transition = Transition("Transition-Id-1", "Start", 1, source_state=idle, destination_state=running)
    await statemachine.add_transition(transition, optionals=True)
    await statemachine.change_state(running, transition)
    statemachine_node = await server.nodes.objects.get_child_from_string(f"{idx}:TestStateMachine")
    current_state_id = await statemachine_node.get_child_from_string("0:CurrentState/0:Id")
    last_transition_id = await statemachine_node.get_child_from_string("0:LastTransition/0:Id")
    effective_transition_time = await statemachine_node.get_child_from_string(
        f"0:LastTransition/{idx}:EffectiveTransitionTime"
    )
    assert await current_state_id.read_value() == running.node.nodeid
    assert await last_transition_id.read_value() == transition.node.nodeid
    assert isinstance(await effective_transition_time.read_value(), datetime)
    assert isinstance(await statemachine.read_current_state(), State)
    assert (await statemachine.read_current_state()).node.nodeid == running.node.nodeid

    source_refs = await transition.node.get_references(ua.NodeId(ua.ObjectIds.FromState), includesubtypes=False)
    destination_refs = await transition.node.get_references(ua.NodeId(ua.ObjectIds.ToState), includesubtypes=False)
    assert any(ref.NodeId == idle.node.nodeid for ref in source_refs)
    assert any(ref.NodeId == running.node.nodeid for ref in destination_refs)

    invalid_transition = Transition("Transition-Id-2", "Invalid", 2, source_state=idle, destination_state=running)
    await statemachine.add_transition(invalid_transition)
    with pytest.raises(ValueError, match="not valid from state"):
        await statemachine.change_state(running, invalid_transition)

    await server.delete_nodes([statemachine_node], recursive=True)


async def test_statemachine_phase_three_guards_and_validation(server: Server) -> None:
    idx = await server.register_namespace("http://test.statemachine.phase3")
    machine = asyncua.StateMachine(server, server.nodes.objects, idx, "PhaseThreeMachine")
    await machine.install(optionals=True)

    idle = asyncua.State("phase3-idle", "Idle", 0)
    running = asyncua.State("phase3-running", "Running", 1)
    await machine.add_state(idle)
    await machine.add_state(running)
    await machine.change_state(idle)

    transition_map = asyncua.StateTransitionMap()
    transition_map.allow_transition(idle, running)
    machine.transition_map = transition_map
    start = asyncua.Transition("phase3-start", "Start", 0, source_state=idle, destination_state=running)
    await machine.add_transition(start, optionals=True)
    await machine.change_state(running, start)
    assert machine._current_state.name == "Running"

    idle_again = asyncua.Transition("phase3-idle-again", "IdleAgain", 1, source_state=running, destination_state=idle)
    await machine.add_transition(idle_again, optionals=True)
    with pytest.raises(ValueError, match="is not allowed"):
        await machine.change_state(idle, idle_again)

    with pytest.raises(ValueError, match=r"duplicate State\.name"):
        await machine.add_state(asyncua.State("duplicate-id", "Idle", 2))
    with pytest.raises(ValueError, match=r"duplicate State\.number"):
        await machine.add_state(asyncua.State("duplicate-id", "Duplicate", 1))
    with pytest.raises(ValueError, match=r"duplicate Transition\.name"):
        await machine.add_transition(
            asyncua.Transition("duplicate-transition", "Start", 2),
            optionals=True,
        )
    with pytest.raises(ValueError, match=r"duplicate Transition\.number"):
        await machine.add_transition(
            asyncua.Transition("duplicate-transition", "DuplicateTransition", 0),
            optionals=True,
        )

    exclusive = asyncua.ExclusiveLimitStateMachine(
        server,
        server.nodes.objects,
        idx,
        "PhaseThreeExclusive",
    )
    await exclusive.install(optionals=True)
    available_states = await exclusive._state_machine_node.get_child_from_string("0:AvailableStates")
    assert len(await available_states.read_value()) == 4


async def test_statemachine_phase_three_transition_guard(server: Server) -> None:
    machine = asyncua.StateMachine(server, server.nodes.objects, 0, "GuardMachine")
    await machine.install()
    idle = asyncua.State("guard-idle", "Idle", 0)
    running = asyncua.State("guard-running", "Running", 1)
    await machine.add_state(idle)
    await machine.add_state(running)
    await machine.change_state(idle)

    class RejectGuard(asyncua.TransitionGuard):
        async def can_transition(self, from_state: asyncua.State, to_state: asyncua.State) -> bool:
            return False

    machine.transition_guard = RejectGuard()
    with pytest.raises(ValueError, match="transition guard rejected"):
        await machine.change_state(running)


async def test_statemachine_phase_three_transaction_rollback(server: Server) -> None:
    machine = asyncua.StateMachine(server, server.nodes.objects, 0, "RollbackMachine")
    await machine.install(optionals=True)
    idle = asyncua.State("rollback-idle", "Idle", 0)
    running = asyncua.State("rollback-running", "Running", 1)
    await machine.add_state(idle)
    await machine.add_state(running)
    await machine.change_state(idle)
    transition = asyncua.Transition("rollback-transition", "Start", 0, source_state=idle, destination_state=running)
    await machine.add_transition(transition, optionals=True)

    async def fail_transition_write(
        self: asyncua.StateMachine,
        transition: asyncua.Transition,
    ) -> None:
        transition._transitiontime = datetime(2000, 1, 1)
        transition._effectivetransitiontime = datetime(2000, 1, 1)
        raise RuntimeError("simulated transition write failure")

    machine._write_transition = fail_transition_write.__get__(machine, type(machine))
    with pytest.raises(RuntimeError, match="simulated transition write failure"):
        await machine.change_state(running, transition)
    assert transition.transitiontime != datetime(2000, 1, 1)
    assert transition.effectivetransitiontime != datetime(2000, 1, 1)

    unattached = asyncua.Transition("unattached", "Unattached", 1, source_state=idle, destination_state=running)
    with pytest.raises(ValueError, match="not associated with an address-space node"):
        await machine.change_state(running, unattached)
    assert (await machine.read_current_state()).name == "Idle"


async def test_statemachine_change_state_event_delivery(server: Server) -> None:
    idx = await server.register_namespace("http://test.statemachine.events")
    machine = StateMachine(server, server.nodes.objects, idx, "EventMachine")
    await machine.install(optionals=True)
    idle = State("event-idle", "Idle", 0)
    running = State("event-running", "Running", 1)
    await machine.add_state(idle)
    await machine.add_state(running)
    transition = Transition("event-transition", "Start", 0, source_state=idle, destination_state=running)
    await machine.add_transition(transition, optionals=True)

    captured: list[dict] = []
    evgen = machine._evgen
    original_trigger = evgen.trigger
    event_fields = (
        "Message",
        "Severity",
        "FromState",
        "ToState",
        "Transition",
        "Transition/Id",
        "FromState/Id",
        "ToState/Id",
    )

    async def spy_trigger(*args, **kwargs) -> None:
        event = evgen.event
        captured.append({name: getattr(event, name, None) for name in event_fields})
        await original_trigger(*args, **kwargs)

    evgen.trigger = spy_trigger
    try:
        await machine.change_state(idle)
        assert captured == []

        await machine.change_state(running, transition, event_msg="started")
        assert len(captured) == 1
        first = captured[0]
        assert first["Message"].Text == "started"
        assert first["FromState"].Text == "Idle"
        assert first["ToState"].Text == "Running"
        assert first["Transition"].Text == "Start"
        assert first["Transition/Id"].Value == transition.node.nodeid
        assert first["FromState/Id"].Value == idle.node.nodeid
        assert first["ToState/Id"].Value == running.node.nodeid

        await machine.change_state(idle, event_msg="stopped")
        assert len(captured) == 2
        second = captured[1]
        assert second["Message"].Text == "stopped"
        assert second["FromState"].Text == "Running"
        assert second["ToState"].Text == "Idle"
        assert second["Transition"] is None
        assert second["Transition/Id"] is None
        assert second["FromState/Id"].Value == running.node.nodeid
        assert second["ToState/Id"].Value == idle.node.nodeid
    finally:
        evgen.trigger = original_trigger

    event_filter = await server.get_event_filter([ua.NodeId(ua.ObjectIds.TransitionEventType)])
    for event_field in machine._evgen.event.to_event_fields(event_filter.SelectClauses):
        variant_to_binary(event_field)


async def test_statemachine_change_state_rollback_on_base_exception(server: Server) -> None:
    idx = await server.register_namespace("http://test.statemachine.rollback")
    machine = StateMachine(server, server.nodes.objects, idx, "BaseExceptionRollbackMachine")
    await machine.install(optionals=True)
    idle = State("be-idle", "Idle", 0)
    running = State("be-running", "Running", 1)
    await machine.add_state(idle)
    await machine.add_state(running)
    await machine.change_state(idle)
    transition = Transition("be-transition", "Start", 0, source_state=idle, destination_state=running)
    await machine.add_transition(transition, optionals=True)

    class RollbackError(BaseException):
        pass

    async def fail_transition_write(
        self: StateMachine,
        transition: Transition,
    ) -> None:
        transition._transitiontime = datetime(2000, 1, 1)
        raise RollbackError("simulated BaseException failure")

    machine._write_transition = fail_transition_write.__get__(machine, type(machine))
    with pytest.raises(RollbackError):
        await machine.change_state(running, transition)
    assert (await machine.read_current_state()).name == "Idle"
    assert transition.transitiontime != datetime(2000, 1, 1)


async def test_statemachine_state_accepts_int_id() -> None:
    state = State(5, "Numeric", 5)
    assert state.id.Value == 5
    assert state.id.VariantType == ua.VariantType.Int64
    transition = Transition(7, "NumericTransition", 1)
    assert transition.id.Value == 7
    assert transition.id.VariantType == ua.VariantType.Int64


async def test_finite_state_machine_requires_concrete_objecttype(server: Server) -> None:
    idx = await server.register_namespace("http://test.statemachine.finite.abstract")
    machine = FiniteStateMachine(server, server.nodes.objects, idx, "AbstractFiniteStateMachine")
    with pytest.raises(ValueError, match="is abstract"):
        await machine.install(optionals=True)
    with pytest.raises(ValueError, match="objecttype"):
        await machine.install()


async def test_finite_state_machine_with_custom_object_type(server: Server) -> None:
    idx = await server.register_namespace("http://test.statemachine.finite")
    object_type = await server.create_custom_object_type(
        idx, "CustomFiniteStateMachineType", basetype=ua.NodeIds.FiniteStateMachineType
    )
    machine = FiniteStateMachine(
        server, server.nodes.objects, idx, "CustomFiniteStateMachine", objecttype=object_type.nodeid
    )
    await machine.install(optionals=True)
    assert machine._state_machine_type == object_type.nodeid
    await machine._state_machine_node.get_child_from_string("0:CurrentState")
    idle = State("finite-idle", "Idle", 1)
    await machine.add_state(idle)
    await machine.change_state(idle)
    assert (await machine.read_current_state()).name == "Idle"


async def test_late_configuration_setter_raises():
    server = Server()
    server.set_endpoint(f"opc.tcp://127.0.0.1:{find_free_port()}")
    await server.init()
    server.set_server_name("Configured after init")
    await server.start()
    try:
        with pytest.raises(ua.UaError):
            server.set_endpoint("opc.tcp://127.0.0.1:4841")
        with pytest.raises(ua.UaError):
            server.set_server_name("Too late")
        with pytest.raises(ua.UaError):
            server.set_security_policy([ua.SecurityPolicyType.NoSecurity])
        with pytest.raises(ua.UaError):
            server.disable_clock()
    finally:
        await server.stop()
