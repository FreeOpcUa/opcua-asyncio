"""
Interoperability tests of the client against a running third-party simulation server.

Two servers offer the address space these tests expect:

- the Prosys OPC UA Simulation Server, after trusting examples/my_cert.der in its certificate tab:

    uv run pytest tests/test_interop_asyncua_client.py

- the open62541 server of tests/open62541, which imitates the Prosys address space:

    cmake -S tests/open62541 -B tests/open62541/build && cmake --build tests/open62541/build --parallel
    tests/open62541/build/open62541_simulation_server 4841
    SIMULATION_SERVER_URL=opc.tcp://localhost:4841 uv run pytest tests/test_interop_asyncua_client.py

  It accepts the user "asyncua" with password "asyncua" (SIMULATION_SERVER_USER, SIMULATION_SERVER_PASSWORD).

The whole module is skipped when no server answers at SIMULATION_SERVER_URL.
"""

import asyncio
import math
import os
import socket
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

from asyncua import Client, Node, ua
from asyncua.common.subscription import DataChangeEvent, DataChangeNotif, OpcEvent, Subscription
from asyncua.crypto import security_policies
from asyncua.sync import Client as SyncClient

URL = os.environ.get("SIMULATION_SERVER_URL", "opc.tcp://localhost:53530/OPCUA/SimulationServer")
EXAMPLES = Path(__file__).parent.parent / "examples"
CERT = EXAMPLES / "my_cert.der"
KEY = EXAMPLES / "my_private_key.pem"

NS_SIMULATION = "http://www.prosysopc.com/OPCUA/SimulationNodes/"
NS_STATIC = "http://www.prosysopc.com/OPCUA/StaticNodes"
NS_SAMPLE = "http://www.prosysopc.com/OPCUA/SampleAddressSpace"


def _server_is_reachable() -> bool:
    parsed = urlparse(URL)
    try:
        with socket.create_connection((parsed.hostname, parsed.port), timeout=1):
            return True
    except OSError:
        return False


pytestmark = pytest.mark.skipif(not _server_is_reachable(), reason=f"no simulation server at {URL}")


@pytest.fixture(scope="module")
async def remote() -> AsyncIterator[Client]:
    async with Client(URL) as client:
        yield client


@pytest.fixture(scope="module")
async def ns_simulation(remote: Client) -> int:
    return await remote.get_namespace_index(NS_SIMULATION)


@pytest.fixture(scope="module")
async def ns_static(remote: Client) -> int:
    return await remote.get_namespace_index(NS_STATIC)


@pytest.fixture(scope="module")
async def ns_sample(remote: Client) -> int:
    return await remote.get_namespace_index(NS_SAMPLE)


@pytest.fixture(scope="module")
def counter(remote: Client, ns_simulation: int) -> Node:
    return remote.get_node(ua.NodeId(1002, ns_simulation))


@pytest.fixture(scope="module")
def sinusoid(remote: Client, ns_simulation: int) -> Node:
    return remote.get_node(ua.NodeId(1005, ns_simulation))


@pytest.fixture(scope="module")
def my_device(remote: Client, ns_sample: int) -> Node:
    return remote.get_node(ua.NodeId("MyDevice", ns_sample))


class RecordingHandler:
    def __init__(self) -> None:
        self.data_changes: asyncio.Queue[tuple[Node, Any, DataChangeNotif]] = asyncio.Queue()
        self.events: asyncio.Queue[Any] = asyncio.Queue()

    def datachange_notification(self, node: Node, val: Any, data: DataChangeNotif) -> None:
        self.data_changes.put_nowait((node, val, data))

    def event_notification(self, event: Any) -> None:
        self.events.put_nowait(event)


async def next_data_change(handler: RecordingHandler, timeout: float = 5) -> tuple[Node, Any, DataChangeNotif]:
    return await asyncio.wait_for(handler.data_changes.get(), timeout)


async def next_iterator_data_change(sub: Subscription, timeout: float = 5) -> DataChangeEvent:
    event = await sub.next_event(timeout)
    assert isinstance(event, DataChangeEvent)
    return event


async def collect_events_until_refresh_end(sub: Subscription, timeout: float = 10) -> list[Any]:
    events = []
    async with asyncio.timeout(timeout):
        async for sub_event in sub:
            assert isinstance(sub_event, OpcEvent)
            events.append(sub_event.event)
            if sub_event.event.EventType == ua.NodeId(ua.ObjectIds.RefreshEndEventType):
                return events
    return events


async def condition_refresh(client: Client, sub: Subscription) -> None:
    await client.get_node(ua.ObjectIds.ConditionType).call_method(
        ua.NodeId(ua.ObjectIds.ConditionType_ConditionRefresh), ua.Variant(sub.subscription_id, ua.VariantType.UInt32)
    )


# Discovery


async def test_endpoints_offer_all_security_policies() -> None:
    endpoints = await Client(URL).connect_and_get_server_endpoints()
    offered = {(e.SecurityPolicyUri.rsplit("#", 1)[-1], e.SecurityMode) for e in endpoints}
    assert ("None", ua.MessageSecurityMode.None_) in offered
    for policy in ("Basic256Sha256", "Aes128_Sha256_RsaOaep", "Aes256_Sha256_RsaPss"):
        assert (policy, ua.MessageSecurityMode.Sign) in offered
        assert (policy, ua.MessageSecurityMode.SignAndEncrypt) in offered
    for endpoint in endpoints:
        assert endpoint.ServerCertificate
        token_types = {token.TokenType for token in endpoint.UserIdentityTokens}
        assert ua.UserTokenType.Anonymous in token_types


async def test_find_servers() -> None:
    servers = await Client(URL).connect_and_find_servers()
    assert len(servers) == 1
    assert servers[0].ApplicationType == ua.ApplicationType.Server
    assert servers[0].ProductUri
    assert servers[0].DiscoveryUrls


async def test_find_servers_filtered_by_unknown_uri(remote: Client) -> None:
    assert await remote.find_servers(["urn:does:not:exist"]) == []


async def test_get_endpoints_within_session(remote: Client) -> None:
    assert len(await remote.get_endpoints()) > 1


# Session and server object


async def test_namespace_array(remote: Client) -> None:
    namespaces = await remote.get_namespace_array()
    assert namespaces[0] == "http://opcfoundation.org/UA/"
    for uri in (NS_SIMULATION, NS_STATIC, NS_SAMPLE):
        assert uri in namespaces


async def test_unknown_namespace_raises(remote: Client) -> None:
    with pytest.raises(ValueError):
        await remote.get_namespace_index("urn:does:not:exist")


async def test_server_status(remote: Client) -> None:
    status = await remote.get_node(ua.ObjectIds.Server_ServerStatus).read_value()
    assert isinstance(status, ua.ServerStatusDataType)
    assert status.State == ua.ServerState.Running
    assert status.BuildInfo.ManufacturerName
    assert abs(status.CurrentTime - datetime.now(UTC)) < timedelta(minutes=5)
    assert status.StartTime < status.CurrentTime


async def test_server_state_is_enum_value(remote: Client) -> None:
    assert await remote.nodes.server_state.read_value() == ua.ServerState.Running


async def test_service_level(remote: Client) -> None:
    assert await remote.get_node(ua.ObjectIds.Server_ServiceLevel).read_value() == 255


async def test_operation_limits(remote: Client) -> None:
    limits = remote.get_node(ua.ObjectIds.Server_ServerCapabilities_OperationLimits)
    children = await limits.get_children()
    values = await remote.read_values(children)
    assert values
    assert all(isinstance(value, int) and value > 0 for value in values)


async def test_server_profile_array(remote: Client) -> None:
    profiles = await remote.get_node(ua.ObjectIds.Server_ServerCapabilities_ServerProfileArray).read_value()
    assert all(isinstance(profile, str) for profile in profiles)
    assert profiles


async def test_session_appears_in_diagnostics(remote: Client) -> None:
    summary = remote.get_node(ua.ObjectIds.Server_ServerDiagnostics_SessionsDiagnosticsSummary_SessionDiagnosticsArray)
    data_value = await summary.read_data_value(raise_on_bad_status=False)
    if not data_value.StatusCode.is_good() or not data_value.Value.Value:
        pytest.skip("session diagnostics are not enabled on the server")
    assert remote.session_id in [diagnostics.SessionId for diagnostics in data_value.Value.Value]


# Browsing


async def test_objects_folder_children(remote: Client) -> None:
    names = {(await child.read_browse_name()).Name for child in await remote.nodes.objects.get_children()}
    assert {"Server", "Simulation", "StaticData", "MyObjects"} <= names


async def test_get_child_by_path(remote: Client, ns_simulation: int, counter: Node) -> None:
    assert await remote.nodes.objects.get_child([f"{ns_simulation}:Simulation", f"{ns_simulation}:Counter"]) == counter
    assert await remote.nodes.root.get_child(f"0:Objects/{ns_simulation}:Simulation/{ns_simulation}:Counter") == counter


async def test_get_child_unknown_path_raises(remote: Client) -> None:
    with pytest.raises(ua.uaerrors.BadNoMatch):
        await remote.nodes.objects.get_child("0:DoesNotExist")


async def test_get_path(remote: Client, ns_static: int) -> None:
    node = remote.get_node(ua.NodeId("DeepObject02", ns_static))
    path = await node.get_path()
    assert path[0] == remote.nodes.root
    assert path[-1] == node
    names = [name.split(":", 1)[1] for name in await node.get_path(as_string=True)]
    assert names == ["Root", "Objects", "StaticData", "DeepFolder", "DeepObject01", "DeepObject02"]


async def test_get_parent(remote: Client, ns_static: int) -> None:
    node = remote.get_node(ua.NodeId("DeepObject02", ns_static))
    assert await node.get_parent() == remote.get_node(ua.NodeId("DeepObject01", ns_static))


async def test_translate_browsepaths(remote: Client, ns_simulation: int, counter: Node) -> None:
    results = await remote.translate_browsepaths(
        remote.nodes.objects.nodeid, [f"/{ns_simulation}:Simulation/{ns_simulation}:Counter", "/0:DoesNotExist"]
    )
    assert results[0].StatusCode.is_good()
    assert results[0].Targets[0].TargetId == counter.nodeid
    assert results[1].StatusCode.value == ua.StatusCodes.BadNoMatch


async def test_browse_nodes(remote: Client, my_device: Node) -> None:
    results = await remote.browse_nodes([remote.nodes.objects, my_device])
    assert [node for node, _ in results] == [remote.nodes.objects, my_device]
    device_children = {ref.BrowseName.Name for ref in results[1][1].References}
    assert {"MyLevel", "MySwitch", "MyMethod", "MyLevelAlarm"} <= device_children


async def test_inverse_references(remote: Client, counter: Node, ns_simulation: int) -> None:
    refs = await counter.get_references(ua.ObjectIds.Organizes, ua.BrowseDirection.Inverse)
    assert [ref.BrowseName for ref in refs] == [ua.QualifiedName("Simulation", ns_simulation)]
    assert not refs[0].IsForward


async def test_get_referenced_nodes_filtered_by_class(remote: Client, my_device: Node) -> None:
    methods = await my_device.get_methods()
    assert [(await method.read_browse_name()).Name for method in methods] == ["MyMethod"]
    variables = await my_device.get_variables()
    assert {(await variable.read_browse_name()).Name for variable in variables} == {"MyLevel", "MySwitch"}


async def test_type_definition(remote: Client, counter: Node, my_device: Node, ns_sample: int) -> None:
    assert await counter.read_type_definition() == ua.NodeId(ua.ObjectIds.BaseDataVariableType)
    alarm = remote.get_node(ua.NodeId("MyLevel.Alarm", ns_sample))
    assert await alarm.read_type_definition() == ua.NodeId(ua.ObjectIds.ExclusiveLevelAlarmType)


async def test_browse_with_continuation_points(remote: Client) -> None:
    all_refs = await remote.nodes.base_data_type.get_references()
    description = ua.BrowseDescription()
    description.NodeId = remote.nodes.base_data_type.nodeid
    description.BrowseDirection = ua.BrowseDirection.Both
    description.ReferenceTypeId = ua.NodeId(ua.ObjectIds.References)
    description.IncludeSubtypes = True
    description.ResultMask = ua.BrowseResultMask.All
    params = ua.BrowseParameters()
    params.RequestedMaxReferencesPerNode = 2
    params.NodesToBrowse = [description]
    result = (await remote.uaclient.browse(params))[0]
    assert len(result.References) == 2
    assert result.ContinuationPoint
    await remote._browse_remaining_references(result)
    assert [ref.NodeId for ref in result.References] == [ref.NodeId for ref in all_refs]


async def test_browse_whole_type_hierarchy(remote: Client) -> None:
    async def count_subtypes(node: Node) -> int:
        children = await node.get_children(ua.ObjectIds.HasSubtype)
        return len(children) + sum([await count_subtypes(child) for child in children])

    assert await count_subtypes(remote.nodes.base_event_type) > 50


# Attributes


async def test_variable_attributes(remote: Client, counter: Node, ns_simulation: int) -> None:
    assert await counter.read_browse_name() == ua.QualifiedName("Counter", ns_simulation)
    assert (await counter.read_display_name()).Text == "Counter"
    assert await counter.read_node_class() == ua.NodeClass.Variable
    assert await counter.read_data_type() == ua.NodeId(ua.ObjectIds.Int32)
    assert await counter.read_data_type_as_variant_type() == ua.VariantType.Int32
    assert await counter.read_value_rank() == ua.ValueRank.Scalar
    assert ua.AccessLevel.CurrentRead in await counter.get_access_level()
    assert ua.AccessLevel.HistoryRead in await counter.get_access_level()
    assert ua.AccessLevel.CurrentRead in await counter.get_user_access_level()


async def test_read_several_attributes_in_one_call(remote: Client, counter: Node) -> None:
    browse_name, node_class, value, historizing = await counter.read_attributes(
        [ua.AttributeIds.BrowseName, ua.AttributeIds.NodeClass, ua.AttributeIds.Value, ua.AttributeIds.Historizing]
    )
    assert browse_name.Value.Value.Name == "Counter"
    assert node_class.Value.Value == ua.NodeClass.Variable
    assert isinstance(value.Value.Value, int)
    assert value.SourceTimestamp is not None
    assert historizing.Value.Value is True


async def test_attribute_not_valid_for_node_class(remote: Client, my_device: Node) -> None:
    with pytest.raises(ua.uaerrors.BadAttributeIdInvalid):
        await my_device.read_value()


async def test_read_unknown_node_raises(remote: Client, ns_static: int) -> None:
    with pytest.raises(ua.uaerrors.BadNodeIdUnknown):
        await remote.get_node(ua.NodeId("DoesNotExist", ns_static)).read_value()


async def test_read_values_of_many_nodes(remote: Client, ns_static: int) -> None:
    folder = remote.get_node(ua.NodeId("StaticVariables", ns_static))
    variables = await folder.get_variables()
    assert len(variables) > 30
    data_values = await remote.read_attributes(variables)
    assert all(data_value.StatusCode.is_good() for data_value in data_values)
    assert len(await remote.read_values(variables)) == len(variables)


async def test_object_event_notifier(remote: Client, my_device: Node) -> None:
    assert ua.EventNotifier.SubscribeToEvents in await remote.nodes.server.read_event_notifier()
    assert await my_device.read_event_notifier() == {ua.EventNotifier.SubscribeToEvents, ua.EventNotifier.HistoryRead}


async def test_data_type_definition_of_standard_structure(remote: Client) -> None:
    definition = await remote.get_node(ua.ObjectIds.Range).read_data_type_definition()
    assert isinstance(definition, ua.StructureDefinition)
    assert [field.Name for field in definition.Fields] == ["Low", "High"]


async def test_data_type_definition_of_standard_enum(remote: Client) -> None:
    try:
        definition = await remote.get_node(ua.ObjectIds.ServerState).read_data_type_definition()
    except ua.uaerrors.BadAttributeIdInvalid:
        pytest.skip("the server does not expose the DataTypeDefinition of enumerations")
    assert isinstance(definition, ua.EnumDefinition)
    assert definition.Fields[0].Name == "Running"


# Static scalar variables

SCALARS: list[tuple[str, ua.VariantType, Any]] = [
    ("Boolean", ua.VariantType.Boolean, False),
    ("SByte", ua.VariantType.SByte, -128),
    ("Byte", ua.VariantType.Byte, 255),
    ("Int16", ua.VariantType.Int16, -32768),
    ("UInt16", ua.VariantType.UInt16, 65535),
    ("Int32", ua.VariantType.Int32, -(2**31)),
    ("UInt32", ua.VariantType.UInt32, 2**32 - 1),
    ("Int64", ua.VariantType.Int64, -(2**63)),
    ("UInt64", ua.VariantType.UInt64, 2**64 - 1),
    ("Float", ua.VariantType.Float, 1.5),
    ("Double", ua.VariantType.Double, -1.23456789e200),
    ("String", ua.VariantType.String, "blåbærsyltetøy ☃"),
    ("DateTime", ua.VariantType.DateTime, datetime(2001, 2, 3, 4, 5, 6, 789000, tzinfo=UTC)),
    ("GUID", ua.VariantType.Guid, uuid.UUID("12345678-1234-5678-1234-567812345678")),
    ("ByteString", ua.VariantType.ByteString, bytes(range(256))),
    ("XmlElement", ua.VariantType.XmlElement, ua.XmlElement("<a>b</a>")),
    ("NodeId", ua.VariantType.NodeId, ua.NodeId("some string id", 3)),
    ("QualifiedName", ua.VariantType.QualifiedName, ua.QualifiedName("name", 2)),
    ("LocalizedText", ua.VariantType.LocalizedText, ua.LocalizedText("tekst", "nb")),
    ("Duration", ua.VariantType.Double, 1234.5),
    ("UtcTime", ua.VariantType.DateTime, datetime(2020, 1, 1, tzinfo=UTC)),
    ("LocaleId", ua.VariantType.String, "nb-NO"),
    ("ImagePNG", ua.VariantType.ByteString, b"\x89PNG\r\n"),
]


@pytest.mark.parametrize(("name", "variant_type", "new_value"), SCALARS, ids=[scalar[0] for scalar in SCALARS])
async def test_static_scalar_write_and_read_back(
    remote: Client, ns_static: int, name: str, variant_type: ua.VariantType, new_value: Any
) -> None:
    node = remote.get_node(ua.NodeId(name, ns_static))
    original = await node.read_data_value()
    assert original.Value.VariantType == variant_type
    assert not original.Value.is_array
    assert await node.read_data_type_as_variant_type() == variant_type
    await node.write_value(new_value, variant_type)
    try:
        assert await node.read_value() == new_value
    finally:
        await node.write_value(ua.DataValue(original.Value))
    assert await node.read_value() == original.Value.Value


@pytest.mark.parametrize(
    ("name", "variant_type", "value"),
    [
        ("Number", ua.VariantType.Double, 2.5),
        ("Number", ua.VariantType.Int16, -3),
        ("Integer", ua.VariantType.Int64, -5),
        ("UInteger", ua.VariantType.UInt16, 5),
        ("Variant", ua.VariantType.String, "any type"),
        ("Variant", ua.VariantType.Double, 4.5),
        ("Variant", ua.VariantType.Int32, [1, 2, 3]),
    ],
)
async def test_abstract_data_type_accepts_several_variant_types(
    remote: Client, ns_static: int, name: str, variant_type: ua.VariantType, value: Any
) -> None:
    node = remote.get_node(ua.NodeId(name, ns_static))
    original = await node.read_data_value()
    await node.write_value(value, variant_type)
    try:
        read_back = await node.read_data_value()
        assert read_back.Value.VariantType == variant_type
        assert read_back.Value.Value == value
    finally:
        await node.write_value(ua.DataValue(original.Value))


async def test_float_special_values(remote: Client, ns_static: int) -> None:
    node = remote.get_node(ua.NodeId("Double", ns_static))
    original = await node.read_value()
    try:
        await node.write_value(math.inf)
        assert await node.read_value() == math.inf
        await node.write_value(math.nan)
        assert math.isnan(await node.read_value())
    finally:
        await node.write_value(original)


async def test_empty_and_null_string(remote: Client, ns_static: int) -> None:
    node = remote.get_node(ua.NodeId("String", ns_static))
    original = await node.read_value()
    try:
        await node.write_value("")
        assert await node.read_value() == ""
        await node.write_value(ua.Variant(None, ua.VariantType.String))
        assert await node.read_value() is None
    finally:
        await node.write_value(ua.Variant(original, ua.VariantType.String))


async def test_large_string(remote: Client, ns_static: int) -> None:
    node = remote.get_node(ua.NodeId("String", ns_static))
    original = await node.read_value()
    large = "x" * 500_000
    try:
        await node.write_value(large)
        assert await node.read_value() == large
    finally:
        await node.write_value(ua.Variant(original, ua.VariantType.String))


async def test_enumeration_variable(remote: Client, ns_static: int) -> None:
    node = remote.get_node(ua.NodeId("Enumeration", ns_static))
    assert await node.read_data_type() == ua.NodeId(ua.ObjectIds.ServerState)
    original = await node.read_value()
    try:
        await node.write_value(ua.ServerState.Suspended)
        assert await node.read_value() == ua.ServerState.Suspended
    finally:
        await node.write_value(original, ua.VariantType.Int32)


async def test_write_wrong_type_is_rejected(remote: Client, ns_static: int) -> None:
    node = remote.get_node(ua.NodeId("Int32", ns_static))
    with pytest.raises(ua.uaerrors.BadTypeMismatch):
        await node.write_value("not a number")
    with pytest.raises(ua.uaerrors.BadTypeMismatch):
        await node.write_value(1.5)


async def test_write_values_of_many_nodes(remote: Client, ns_static: int) -> None:
    names = ["Int16", "Int32", "Int64"]
    nodes = [remote.get_node(ua.NodeId(name, ns_static)) for name in names]
    variant_types = [ua.VariantType.Int16, ua.VariantType.Int32, ua.VariantType.Int64]
    originals = await remote.read_values(nodes)
    try:
        await remote.write_values(nodes, [ua.Variant(11, vtype) for vtype in variant_types])
        assert await remote.read_values(nodes) == [11, 11, 11]
    finally:
        await remote.write_values(nodes, [ua.Variant(val, vtype) for val, vtype in zip(originals, variant_types)])


async def test_write_values_reports_partial_errors(remote: Client, ns_static: int) -> None:
    good = remote.get_node(ua.NodeId("Int32", ns_static))
    read_only = remote.get_node(ua.NodeId("AccessLevelCurrentRead", ns_static))
    original = await good.read_data_value()
    value = await read_only.read_data_value()
    results = await remote.write_values([good, read_only], [original.Value, value.Value], raise_on_partial_error=False)
    assert results[0].is_good()
    assert not results[1].is_good()
    with pytest.raises(ua.UaStatusCodeError):
        await remote.write_values([good, read_only], [original.Value, value.Value])


async def test_write_with_source_timestamp(remote: Client, ns_static: int) -> None:
    node = remote.get_node(ua.NodeId("Int32", ns_static))
    original = await node.read_data_value()
    timestamp = datetime(2015, 5, 5, 5, 5, 5, tzinfo=UTC)
    try:
        await node.write_value(ua.DataValue(ua.Variant(77, ua.VariantType.Int32), SourceTimestamp=timestamp))
    except ua.uaerrors.BadWriteNotSupported:
        pytest.skip("server does not accept writing timestamps")
    try:
        read_back = await node.read_data_value()
        assert read_back.Value.Value == 77
        assert read_back.SourceTimestamp == timestamp
    finally:
        await node.write_value(ua.DataValue(original.Value))


# Access levels


async def test_read_only_variable_rejects_write(remote: Client, ns_static: int) -> None:
    node = remote.get_node(ua.NodeId("AccessLevelCurrentRead", ns_static))
    assert await node.get_access_level() == {ua.AccessLevel.CurrentRead}
    data_value = await node.read_data_value()
    with pytest.raises(ua.uaerrors.BadNotWritable):
        await node.write_value(ua.DataValue(data_value.Value))


async def test_write_only_variable_rejects_read(remote: Client, ns_static: int) -> None:
    node = remote.get_node(ua.NodeId("AccessLevelCurrentWrite", ns_static))
    assert await node.get_access_level() == {ua.AccessLevel.CurrentWrite}
    with pytest.raises(ua.uaerrors.BadNotReadable):
        await node.read_value()
    data_value = await node.read_data_value(raise_on_bad_status=False)
    assert data_value.StatusCode.value == ua.StatusCodes.BadNotReadable


async def test_user_access_level_denies_read(remote: Client, ns_static: int) -> None:
    node = remote.get_node(ua.NodeId("AccessLevelCurrentReadNotUser", ns_static))
    assert ua.AccessLevel.CurrentRead in await node.get_access_level()
    assert ua.AccessLevel.CurrentRead not in await node.get_user_access_level()
    with pytest.raises(ua.uaerrors.BadUserAccessDenied):
        await node.read_value()


async def test_user_access_level_denies_write(remote: Client, ns_static: int) -> None:
    node = remote.get_node(ua.NodeId("AccessLevelCurrentWriteNotUser", ns_static))
    assert ua.AccessLevel.CurrentWrite in await node.get_access_level()
    assert ua.AccessLevel.CurrentWrite not in await node.get_user_access_level()
    data_type = await node.read_data_type_as_variant_type()
    with pytest.raises(ua.uaerrors.BadUserAccessDenied):
        await node.write_value(ua.Variant(0, data_type))


async def test_node_management_is_not_supported(remote: Client) -> None:
    with pytest.raises((ua.uaerrors.BadServiceUnsupported, ua.uaerrors.BadUserAccessDenied)):
        await remote.nodes.objects.add_folder(2, "FolderAddedByAsyncua")


# Static array variables

ARRAYS: list[tuple[str, ua.VariantType, list[Any]]] = [
    ("BooleanArray", ua.VariantType.Boolean, [True, False, True]),
    ("SByteArray", ua.VariantType.SByte, [-128, 0, 127]),
    ("ByteArray", ua.VariantType.Byte, [0, 1, 255]),
    ("Int16Array", ua.VariantType.Int16, [-32768, 0, 32767]),
    ("UInt16Array", ua.VariantType.UInt16, [0, 65535]),
    ("Int32Array", ua.VariantType.Int32, [-(2**31), 2**31 - 1]),
    ("UInt32Array", ua.VariantType.UInt32, [0, 2**32 - 1]),
    ("Int64Array", ua.VariantType.Int64, [-(2**63), 2**63 - 1]),
    ("UInt64Array", ua.VariantType.UInt64, [0, 2**64 - 1]),
    ("FloatArray", ua.VariantType.Float, [0.5, -0.25, 1024.0]),
    ("DoubleArray", ua.VariantType.Double, [0.1, -0.2, 1e300]),
    ("StringArray", ua.VariantType.String, ["en", "", "tre"]),
    ("DateTimeArray", ua.VariantType.DateTime, [datetime(2000, 1, 1, tzinfo=UTC), datetime(2030, 6, 6, tzinfo=UTC)]),
    ("GUIDArrayArray", ua.VariantType.Guid, [uuid.UUID(int=1), uuid.UUID(int=2)]),
    ("ByteStringArray", ua.VariantType.ByteString, [b"\x00\x01", b"abc"]),
    ("XmlElementArray", ua.VariantType.XmlElement, [ua.XmlElement("<a/>"), ua.XmlElement("<b/>")]),
    ("QualifiedNameArray", ua.VariantType.QualifiedName, [ua.QualifiedName("a", 1), ua.QualifiedName("b", 2)]),
    ("LocalizedTextArray", ua.VariantType.LocalizedText, [ua.LocalizedText("a", "en"), ua.LocalizedText("b", "nb")]),
    (
        "VariantArray",
        ua.VariantType.Variant,
        [ua.Variant(1, ua.VariantType.Int32), ua.Variant("two"), ua.Variant(3.0, ua.VariantType.Double)],
    ),
]


@pytest.mark.parametrize(("name", "variant_type", "new_value"), ARRAYS, ids=[array[0] for array in ARRAYS])
async def test_static_array_write_and_read_back(
    remote: Client, ns_static: int, name: str, variant_type: ua.VariantType, new_value: list[Any]
) -> None:
    node = remote.get_node(ua.NodeId(name, ns_static))
    original = await node.read_data_value()
    assert original.Value.VariantType == variant_type
    assert original.Value.is_array
    assert isinstance(original.Value.Value, list)
    assert await node.read_value_rank() == ua.ValueRank.OneDimension
    await node.write_value(new_value, variant_type)
    try:
        assert await node.read_value() == new_value
    finally:
        await node.write_value(ua.DataValue(original.Value))
    assert await node.read_value() == original.Value.Value


async def test_array_dimensions(remote: Client, ns_static: int) -> None:
    node = remote.get_node(ua.NodeId("Int32Array", ns_static))
    dimensions = await node.read_array_dimensions()
    assert len(dimensions) == 1


async def test_empty_array(remote: Client, ns_static: int) -> None:
    node = remote.get_node(ua.NodeId("Int32Array", ns_static))
    original = await node.read_data_value()
    try:
        await node.write_value(ua.Variant([], ua.VariantType.Int32))
        assert await node.read_value() == []
    finally:
        await node.write_value(ua.DataValue(original.Value))


async def test_large_array(remote: Client, ns_static: int) -> None:
    node = remote.get_node(ua.NodeId("DoubleArray", ns_static))
    original = await node.read_data_value()
    large = [float(i) for i in range(100_000)]
    try:
        await node.write_value(large, ua.VariantType.Double)
        assert await node.read_value() == large
    finally:
        await node.write_value(ua.DataValue(original.Value))


async def test_read_and_write_index_range(remote: Client, ns_static: int) -> None:
    node = remote.get_node(ua.NodeId("Int32Array", ns_static))
    original = await node.read_data_value()
    try:
        await node.write_value([10, 11, 12, 13, 14], ua.VariantType.Int32)
        part = await node.read_attribute(ua.AttributeIds.Value, indexrange="1:3")
        assert part.Value.Value == [11, 12, 13]
        single = await node.read_attribute(ua.AttributeIds.Value, indexrange="4")
        assert single.Value.Value == [14]
        await node.write_attribute(
            ua.AttributeIds.Value, ua.DataValue(ua.Variant([21, 22], ua.VariantType.Int32)), indexrange="1:2"
        )
        assert await node.read_value() == [10, 21, 22, 13, 14]
        with pytest.raises(ua.uaerrors.BadIndexRangeNoData):
            await node.read_attribute(ua.AttributeIds.Value, indexrange="10:12")
    finally:
        await node.write_value(ua.DataValue(original.Value))


async def test_string_index_range(remote: Client, ns_static: int) -> None:
    node = remote.get_node(ua.NodeId("String", ns_static))
    original = await node.read_value()
    try:
        await node.write_value("0123456789")
        part = await node.read_attribute(ua.AttributeIds.Value, indexrange="2:4")
        assert part.Value.Value == "234"
    finally:
        await node.write_value(ua.Variant(original, ua.VariantType.String))


# Data access items


async def test_analog_item_properties(remote: Client, ns_static: int) -> None:
    item = remote.get_node(ua.NodeId("DoubleAnalogItem", ns_static))
    assert await item.read_type_definition() == ua.NodeId(ua.ObjectIds.AnalogItemType)
    eu_range = await (await item.get_child("0:EURange")).read_value()
    assert isinstance(eu_range, ua.Range)
    assert eu_range.Low < eu_range.High
    units = await (await item.get_child("0:EngineeringUnits")).read_value()
    assert isinstance(units, ua.EUInformation)
    assert isinstance(units.DisplayName, ua.LocalizedText)
    assert isinstance(await item.read_value(), float)


async def test_write_structure_property(remote: Client, ns_static: int) -> None:
    eu_range = remote.get_node(ua.NodeId("DoubleAnalogItem/0:EURange", ns_static))
    original = await eu_range.read_value()
    try:
        await eu_range.write_value(ua.Range(Low=-5.0, High=5.0))
    except (ua.uaerrors.BadNotWritable, ua.uaerrors.BadUserAccessDenied):
        pytest.skip("EURange is read-only on this server")
    try:
        assert await eu_range.read_value() == ua.Range(Low=-5.0, High=5.0)
    finally:
        await eu_range.write_value(original)


async def test_analog_item_array(remote: Client, ns_static: int) -> None:
    item = remote.get_node(ua.NodeId("Int32AnalogItemArray", ns_static))
    value = await item.read_value()
    assert isinstance(value, list)
    assert all(isinstance(element, int) for element in value)


async def test_multi_state_discrete_item(remote: Client, ns_static: int) -> None:
    item = remote.get_node(ua.NodeId("MultiStateDiscreteItem", ns_static))
    enum_strings = await (await item.get_child("0:EnumStrings")).read_value()
    assert all(isinstance(text, ua.LocalizedText) for text in enum_strings)
    assert 0 <= await item.read_value() < len(enum_strings)


async def test_two_state_discrete_item(remote: Client, ns_static: int) -> None:
    item = remote.get_node(ua.NodeId("TwoStateDiscreteItem", ns_static))
    assert isinstance(await item.read_value(), bool)
    properties = {(await prop.read_browse_name()).Name: await prop.read_value() for prop in await item.get_properties()}
    assert isinstance(properties["TrueState"], ua.LocalizedText)
    assert isinstance(properties["FalseState"], ua.LocalizedText)


# Simulated signals


async def test_counter_changes_over_time(remote: Client, counter: Node) -> None:
    first = await counter.read_data_value()
    await asyncio.sleep(2.1)
    second = await counter.read_data_value()
    assert first.Value.Value != second.Value.Value
    assert second.SourceTimestamp > first.SourceTimestamp


async def test_simulation_signal_types(remote: Client, ns_simulation: int) -> None:
    signals = await remote.get_node(ua.NodeId("85/0:Simulation", ns_simulation)).get_children(
        nodeclassmask=ua.NodeClass.Variable
    )
    names = {(await signal.read_browse_name()).Name for signal in signals}
    assert {"Constant", "Counter", "Random", "Sawtooth", "Sinusoid", "Square", "Triangle"} <= names
    values = await remote.read_values([signal for signal in signals if signal.nodeid.Identifier != 1001])
    assert all(isinstance(value, int | float) for value in values)


async def test_registered_node_reads_same_value(remote: Client, ns_static: int) -> None:
    node = remote.get_node(ua.NodeId("Int32", ns_static))
    (registered,) = await remote.register_nodes([remote.get_node(node.nodeid)])
    try:
        assert await registered.read_value() == await node.read_value()
    finally:
        await remote.unregister_nodes([registered])


# Methods


@pytest.mark.parametrize(
    ("operation", "parameter", "expected"),
    [("sin", 30.0, 0.5), ("cos", 60.0, 0.5), ("tan", 45.0, 1.0), ("pow", 3.0, 9.0)],
)
async def test_call_method(
    remote: Client, my_device: Node, ns_sample: int, operation: str, parameter: float, expected: float
) -> None:
    result = await my_device.call_method(f"{ns_sample}:MyMethod", operation, parameter)
    assert result == pytest.approx(expected)


async def test_method_arguments(remote: Client, ns_sample: int) -> None:
    method = remote.get_node(ua.NodeId("MyMethod", ns_sample))
    inputs = await (await method.get_child("0:InputArguments")).read_value()
    outputs = await (await method.get_child("0:OutputArguments")).read_value()
    assert [(arg.Name, arg.DataType) for arg in inputs] == [
        ("Operation", ua.NodeId(ua.ObjectIds.String)),
        ("Parameter", ua.NodeId(ua.ObjectIds.Double)),
    ]
    assert [arg.Name for arg in outputs] == ["Result"]


async def test_call_method_with_missing_argument(remote: Client, my_device: Node, ns_sample: int) -> None:
    with pytest.raises(ua.uaerrors.BadArgumentsMissing):
        await my_device.call_method(f"{ns_sample}:MyMethod", "sin")


async def test_call_method_with_wrong_argument_type(remote: Client, my_device: Node, ns_sample: int) -> None:
    with pytest.raises(ua.uaerrors.BadInvalidArgument):
        await my_device.call_method(f"{ns_sample}:MyMethod", "sin", "not a number")


async def test_call_unknown_method(remote: Client, my_device: Node, ns_sample: int) -> None:
    with pytest.raises(ua.uaerrors.BadMethodInvalid):
        await my_device.call_method(ua.NodeId("DoesNotExist", ns_sample))


async def test_get_monitored_items_method(remote: Client, counter: Node) -> None:
    async with await remote.create_subscription(500) as sub:
        await sub.subscribe_data_change(counter)
        server_handles, client_handles = await remote.nodes.server.call_method(
            ua.NodeId(ua.ObjectIds.Server_GetMonitoredItems), ua.Variant(sub.subscription_id, ua.VariantType.UInt32)
        )
        assert len(server_handles) == 1
        assert len(client_handles) == 1


# Subscriptions


async def test_data_change_handler(remote: Client, counter: Node) -> None:
    handler = RecordingHandler()
    sub = await remote.create_subscription(200, handler)
    try:
        handle = await sub.subscribe_data_change(counter)
        node, first, data = await next_data_change(handler)
        assert node == counter
        assert data.monitored_item.Value.SourceTimestamp is not None
        _, second, _ = await next_data_change(handler)
        assert first != second
        await sub.unsubscribe(handle)
    finally:
        await sub.delete()


async def test_data_change_iterator(remote: Client, counter: Node) -> None:
    async with await remote.create_subscription(200) as sub:
        await sub.subscribe_data_change(counter)
        first = await next_iterator_data_change(sub)
        second = await next_iterator_data_change(sub)
        assert first.node == counter
        assert first.value != second.value
        assert not first.replayed


async def test_subscribe_to_many_nodes(remote: Client, ns_static: int) -> None:
    variables = await remote.get_node(ua.NodeId("StaticArrayVariables", ns_static)).get_variables()
    async with await remote.create_subscription(100) as sub:
        handles = await sub.subscribe_data_change(variables)
        assert all(isinstance(handle, int) for handle in handles)
        seen = set()
        while len(seen) < len(variables):
            seen.add((await next_iterator_data_change(sub)).node)
        assert seen == set(variables)
        await sub.unsubscribe(handles)


async def test_subscribe_to_unknown_node(remote: Client, ns_static: int, counter: Node) -> None:
    unknown = remote.get_node(ua.NodeId("DoesNotExist", ns_static))
    async with await remote.create_subscription(100) as sub:
        with pytest.raises(ua.uaerrors.BadNodeIdUnknown):
            await sub.subscribe_data_change(unknown)
        handles = await sub.subscribe_data_change([counter, unknown])
        assert isinstance(handles[0], int)
        assert isinstance(handles[1], ua.StatusCode)
        assert handles[1].value == ua.StatusCodes.BadNodeIdUnknown


async def test_write_triggers_data_change(remote: Client, ns_static: int) -> None:
    node = remote.get_node(ua.NodeId("Int32", ns_static))
    original = await node.read_value()
    async with await remote.create_subscription(100) as sub:
        await sub.subscribe_data_change(node)
        assert (await next_iterator_data_change(sub)).value == original
        try:
            await node.write_value(original + 1, ua.VariantType.Int32)
            assert (await next_iterator_data_change(sub)).value == original + 1
        finally:
            await node.write_value(original, ua.VariantType.Int32)


async def test_unsubscribe_stops_notifications(remote: Client, counter: Node) -> None:
    async with await remote.create_subscription(100) as sub:
        handle = await sub.subscribe_data_change(counter)
        await next_iterator_data_change(sub)
        await sub.unsubscribe(handle)
        while await sub.next_event(timeout=0.5) is not None:
            pass
        assert await sub.next_event(timeout=2.5) is None


async def test_queue_keeps_values_sampled_between_publishes(remote: Client, counter: Node) -> None:
    async with await remote.create_subscription(4000) as sub:
        await sub.subscribe_data_change(counter, queuesize=10, sampling_interval=100)
        await next_iterator_data_change(sub, timeout=10)
        values = [(await next_iterator_data_change(sub, timeout=10)).value]
        while (event := await sub.next_event(timeout=0.5)) is not None:
            values.append(event.value)
        assert len(values) >= 3


async def test_deadband_filters_small_changes(remote: Client, sinusoid: Node) -> None:
    async with await remote.create_subscription(100) as sub:
        await sub.deadband_monitor(sinusoid, 1.0)
        previous = (await next_iterator_data_change(sub)).value
        for _ in range(3):
            value = (await next_iterator_data_change(sub, timeout=20)).value
            assert abs(value - previous) > 1.0
            previous = value


async def test_modify_monitored_item(remote: Client, sinusoid: Node) -> None:
    async with await remote.create_subscription(100) as sub:
        handle = await sub.subscribe_data_change(sinusoid)
        results = await sub.modify_monitored_item(handle, 2000, new_queuesize=5)
        assert results[0].StatusCode.is_good()
        assert results[0].RevisedSamplingInterval == 2000
        assert results[0].RevisedQueueSize == 5
        results = await sub.modify_monitored_item(handle, 500, mod_filter_val=1)
        assert results[0].StatusCode.is_good()


async def test_modify_subscription(remote: Client) -> None:
    async with await remote.create_subscription(500) as sub:
        params = ua.ModifySubscriptionParameters()
        params.SubscriptionId = sub.subscription_id
        params.RequestedPublishingInterval = 1000
        params.RequestedLifetimeCount = 300
        params.RequestedMaxKeepAliveCount = 10
        result = await sub.update(params)
        assert result.RevisedPublishingInterval == 1000
        assert result.RevisedMaxKeepAliveCount == 10


async def test_publishing_mode_pauses_notifications(remote: Client, counter: Node) -> None:
    async with await remote.create_subscription(100) as sub:
        await sub.subscribe_data_change(counter)
        await next_iterator_data_change(sub)
        assert all(status.is_good() for status in await sub.set_publishing_mode(False))
        while await sub.next_event(timeout=0.5) is not None:
            pass
        assert await sub.next_event(timeout=2.5) is None
        assert all(status.is_good() for status in await sub.set_publishing_mode(True))
        await next_iterator_data_change(sub)


async def test_monitoring_mode_disabled_pauses_notifications(remote: Client, counter: Node) -> None:
    async with await remote.create_subscription(100) as sub:
        await sub.subscribe_data_change(counter)
        await next_iterator_data_change(sub)
        assert all(status.is_good() for status in await sub.set_monitoring_mode(ua.MonitoringMode.Disabled))
        while await sub.next_event(timeout=0.5) is not None:
            pass
        assert await sub.next_event(timeout=2.5) is None
        assert all(status.is_good() for status in await sub.set_monitoring_mode(ua.MonitoringMode.Reporting))
        await next_iterator_data_change(sub)


async def test_subscribe_to_non_value_attribute(remote: Client, counter: Node) -> None:
    async with await remote.create_subscription(100) as sub:
        await sub.subscribe_data_change(counter, attr=ua.AttributeIds.DisplayName)
        assert (await next_iterator_data_change(sub)).value.Text == "Counter"


async def test_several_subscriptions_in_parallel(remote: Client, counter: Node, sinusoid: Node) -> None:
    async with await remote.create_subscription(100) as first, await remote.create_subscription(300) as second:
        assert first.subscription_id != second.subscription_id
        await first.subscribe_data_change(counter)
        await second.subscribe_data_change(sinusoid)
        assert (await next_iterator_data_change(first)).node == counter
        assert (await next_iterator_data_change(second)).node == sinusoid


async def test_delete_subscriptions_by_id(remote: Client) -> None:
    sub = await remote.create_subscription(500)
    results = await remote.delete_subscriptions([sub.subscription_id])
    assert results[0].is_good()
    results = await remote.delete_subscriptions([sub.subscription_id])
    assert results[0].value == ua.StatusCodes.BadSubscriptionIdInvalid


# Events, alarms and conditions


async def test_condition_refresh_delivers_events(remote: Client) -> None:
    async with await remote.create_subscription(100) as sub:
        await sub.subscribe_events()
        await condition_refresh(remote, sub)
        events = await collect_events_until_refresh_end(sub)
    event_types = [event.EventType for event in events]
    assert ua.NodeId(ua.ObjectIds.RefreshStartEventType) in event_types
    assert event_types[-1] == ua.NodeId(ua.ObjectIds.RefreshEndEventType)
    for event in events:
        assert isinstance(event.EventId, bytes)
        assert isinstance(event.Time, datetime)
        assert isinstance(event.Message, ua.LocalizedText)
        assert 1 <= event.Severity <= 1000


async def test_subscribe_alarms_and_conditions(remote: Client, my_device: Node, ns_sample: int) -> None:
    async with await remote.create_subscription(100) as sub:
        await sub.subscribe_alarms_and_conditions(my_device, ua.ObjectIds.ExclusiveLevelAlarmType)
        await condition_refresh(remote, sub)
        try:
            events = await collect_events_until_refresh_end(sub)
        except TimeoutError:
            pytest.skip("the server does not send refresh events to a subscription filtered by alarm type")
        alarms = [event for event in events if event.EventType == ua.NodeId(ua.ObjectIds.ExclusiveLevelAlarmType)]
    if not alarms:
        pytest.skip("MyLevelAlarm is not retained right now")
    alarm = alarms[0]
    assert alarm.SourceName == "MyLevel"
    assert alarm.NodeId == ua.NodeId("MyLevel.Alarm", ns_sample)
    assert alarm.Retain is True
    assert isinstance(alarm.HighLimit, float)
    assert isinstance(alarm.ActiveState, ua.LocalizedText)


async def test_event_filter_by_type_excludes_other_events(remote: Client) -> None:
    refresh_types = {ua.NodeId(ua.ObjectIds.RefreshStartEventType), ua.NodeId(ua.ObjectIds.RefreshEndEventType)}
    async with await remote.create_subscription(100) as sub:
        await sub.subscribe_events(evtypes=ua.ObjectIds.SystemEventType)
        await condition_refresh(remote, sub)
        events = await collect_events_until_refresh_end(sub)
    assert {event.EventType for event in events} == refresh_types


async def test_alarm_events_while_level_changes(remote: Client, my_device: Node) -> None:
    async with await remote.create_subscription(100) as sub:
        await sub.subscribe_alarms_and_conditions(my_device)
        sub_event = await sub.next_event(timeout=30)
    if sub_event is None:
        pytest.skip("MyLevel did not cross an alarm limit within 30 s")
    assert isinstance(sub_event, OpcEvent)
    assert sub_event.event.SourceName == "MyLevel"


async def test_alarm_state_variables(remote: Client, ns_sample: int) -> None:
    alarm = remote.get_node(ua.NodeId("MyLevel.Alarm", ns_sample))
    enabled = await alarm.get_child("0:EnabledState")
    assert isinstance(await enabled.read_value(), ua.LocalizedText)
    assert isinstance(await (await enabled.get_child("0:Id")).read_value(), bool)
    assert (
        await (await alarm.get_child("0:HighHighLimit")).read_value()
        > await (await alarm.get_child("0:LowLowLimit")).read_value()
    )


# History


async def test_read_raw_history(remote: Client, counter: Node) -> None:
    end = datetime.now(UTC)
    start = end - timedelta(seconds=30)
    history = await counter.read_raw_history(start, end, return_bounds=False)
    assert 10 <= len(history) <= 31
    timestamps = [data_value.SourceTimestamp for data_value in history]
    assert timestamps == sorted(timestamps)
    assert all(start <= timestamp <= end for timestamp in timestamps)
    assert all(data_value.Value.VariantType == ua.VariantType.Int32 for data_value in history)


async def test_read_raw_history_backwards(remote: Client, counter: Node) -> None:
    end = datetime.now(UTC)
    history = await counter.read_raw_history(end, end - timedelta(seconds=30), return_bounds=False)
    timestamps = [data_value.SourceTimestamp for data_value in history]
    assert len(timestamps) >= 10
    assert timestamps == sorted(timestamps, reverse=True)


async def test_history_of_non_historized_node(remote: Client, ns_static: int) -> None:
    node = remote.get_node(ua.NodeId("Int32", ns_static))
    with pytest.raises(ua.UaStatusCodeError):
        await node.read_raw_history(datetime.now(UTC) - timedelta(seconds=10), datetime.now(UTC))


@pytest.mark.parametrize(
    "event_type", [ua.ObjectIds.BaseEventType, ua.ObjectIds.ConditionType, ua.ObjectIds.ExclusiveLevelAlarmType]
)
async def test_read_event_history(remote: Client, my_device: Node, event_type: int) -> None:
    end = datetime.now(UTC)
    try:
        async with asyncio.timeout(10):
            events = await my_device.read_event_history(end - timedelta(hours=1), end, evtypes=event_type)
    except (ua.uaerrors.BadNotSupported, ua.uaerrors.BadHistoryOperationUnsupported):
        pytest.skip("the server does not record event history")
    if not events:
        pytest.skip("no alarm event was recorded during the last hour")
    assert all(isinstance(event.Time, datetime) for event in events)
    assert all(event.SourceName == "MyLevel" for event in events)
    assert all(event.EventType == ua.NodeId(ua.ObjectIds.ExclusiveLevelAlarmType) for event in events)


# Data type definitions


async def test_load_data_type_definitions(remote: Client) -> None:
    types = await remote.load_data_type_definitions()
    assert types
    status = await remote.get_node(ua.ObjectIds.Server_ServerStatus).read_value()
    assert status.State == ua.ServerState.Running


async def test_load_enums(remote: Client) -> None:
    enums = await remote.load_enums()
    assert isinstance(enums, dict)


# Security

SECURITY_POLICIES = [
    security_policies.SecurityPolicyBasic256Sha256,
    security_policies.SecurityPolicyAes128Sha256RsaOaep,
    security_policies.SecurityPolicyAes256Sha256RsaPss,
    security_policies.SecurityPolicyBasic256,
    security_policies.SecurityPolicyBasic128Rsa15,
]


async def skip_unless_offered(policy: type[security_policies.SecurityPolicy]) -> None:
    endpoints = await Client(URL).connect_and_get_server_endpoints()
    if policy.URI not in {endpoint.SecurityPolicyUri for endpoint in endpoints}:
        pytest.skip(f"the server does not offer {policy.__name__}")


async def connect_or_skip_when_untrusted(client: Client) -> None:
    try:
        await client.connect()
    except (ua.uaerrors.BadSecurityChecksFailed, ua.uaerrors.BadCertificateUntrusted):
        pytest.skip(f"trust {CERT.name} in the server to run the security tests")


@pytest.mark.parametrize("mode", [ua.MessageSecurityMode.Sign, ua.MessageSecurityMode.SignAndEncrypt])
@pytest.mark.parametrize("policy", SECURITY_POLICIES)
async def test_secure_connection(
    policy: type[security_policies.SecurityPolicy], mode: ua.MessageSecurityMode, ns_static: int
) -> None:
    await skip_unless_offered(policy)
    client = Client(URL)
    await client.set_security(policy, CERT, KEY, mode=mode)
    await connect_or_skip_when_untrusted(client)
    try:
        assert await client.nodes.server_state.read_value() == ua.ServerState.Running
        node = client.get_node(ua.NodeId("ByteString", ns_static))
        original = await node.read_value()
        payload = bytes(range(256)) * 400
        try:
            await node.write_value(payload)
            assert await node.read_value() == payload
        finally:
            await node.write_value(ua.Variant(original, ua.VariantType.ByteString))
    finally:
        await client.disconnect()


async def test_secure_connection_with_security_string(counter: Node) -> None:
    client = Client(URL)
    await client.set_security_string(f"Basic256Sha256,SignAndEncrypt,{CERT},{KEY}")
    await connect_or_skip_when_untrusted(client)
    try:
        async with await client.create_subscription(100) as sub:
            await sub.subscribe_data_change(client.get_node(counter.nodeid))
            assert isinstance((await next_iterator_data_change(sub)).value, int)
    finally:
        await client.disconnect()


async def test_wrong_username_is_rejected() -> None:
    client = Client(URL)
    client.set_user("asyncua-unknown-user")
    client.set_password("wrong password")
    with pytest.raises((ua.uaerrors.BadIdentityTokenRejected, ua.uaerrors.BadUserAccessDenied)):
        await client.connect()
    assert client.uaclient.protocol is None or client.uaclient.protocol.state != "open"


async def test_username_login() -> None:
    username = os.environ.get("SIMULATION_SERVER_USER")
    if username is None:
        pytest.skip("set SIMULATION_SERVER_USER and SIMULATION_SERVER_PASSWORD to a user defined in the server")
    client = Client(URL)
    client.set_user(username)
    client.set_password(os.environ.get("SIMULATION_SERVER_PASSWORD", ""))
    async with client:
        assert await client.nodes.server_state.read_value() == ua.ServerState.Running


async def test_certificate_user_identity() -> None:
    client = Client(URL)
    await client.load_client_certificate(str(CERT))
    await client.load_private_key(str(KEY))
    try:
        await client.connect()
    except (ua.uaerrors.BadIdentityTokenRejected, ua.uaerrors.BadIdentityTokenInvalid):
        pytest.skip(f"trust {CERT.name} as a user certificate in the server to run this test")
    try:
        assert await client.nodes.server_state.read_value() == ua.ServerState.Running
    finally:
        await client.disconnect()


# Connection handling


async def test_many_concurrent_requests(remote: Client, ns_static: int) -> None:
    variables = await remote.get_node(ua.NodeId("StaticVariables", ns_static)).get_variables()
    results = await asyncio.gather(*[variable.read_data_value() for variable in variables * 20])
    assert len(results) == len(variables) * 20


async def test_several_sessions_in_parallel(counter: Node) -> None:
    async with Client(URL) as first, Client(URL) as second:
        assert first.session_id != second.session_id
        values = await asyncio.gather(
            first.get_node(counter.nodeid).read_value(), second.get_node(counter.nodeid).read_value()
        )
        assert all(isinstance(value, int) for value in values)


async def test_reconnect_after_disconnect(counter: Node) -> None:
    client = Client(URL)
    for _ in range(3):
        async with client:
            assert isinstance(await client.get_node(counter.nodeid).read_value(), int)


async def test_auto_reconnect_restores_subscription(counter: Node) -> None:
    client = Client(URL)
    await client.connect(auto_reconnect=True, reconnect_max_delay=1.0)
    try:
        async with await client.create_subscription(200) as sub:
            await sub.subscribe_data_change(client.get_node(counter.nodeid))
            await next_iterator_data_change(sub)
            client.uaclient.protocol.transport.abort()
            async with asyncio.timeout(20):
                while True:
                    event = await sub.next_event(timeout=20)
                    if isinstance(event, DataChangeEvent) and not event.replayed:
                        break
            assert isinstance(await client.get_node(counter.nodeid).read_value(), int)
    finally:
        await client.disconnect()


async def test_request_timeout_does_not_break_the_session(counter: Node) -> None:
    async with Client(URL) as client:
        client.uaclient.protocol.timeout = 0.000001
        with pytest.raises(TimeoutError):
            await client.get_node(counter.nodeid).read_value()
        client.uaclient.protocol.timeout = 4
        assert isinstance(await client.get_node(counter.nodeid).read_value(), int)


# Synchronous API


def test_sync_client_reads_and_subscribes() -> None:
    with SyncClient(URL) as client:
        ns_simulation = client.get_namespace_index(NS_SIMULATION)
        counter = client.get_node(ua.NodeId(1002, ns_simulation))
        assert isinstance(counter.read_value(), int)
        names = {child.read_browse_name().Name for child in client.nodes.objects.get_children()}
        assert "Simulation" in names
