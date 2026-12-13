import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest

from asyncua import Node, Server, ua
from asyncua.common.events import Event
from asyncua.server.history_sql import HistorySQLite

from .conftest import find_free_port


@pytest.fixture
async def sqlite_server() -> AsyncIterator[Server]:
    srv = Server()
    await srv.init()
    srv.set_endpoint(f"opc.tcp://127.0.0.1:{find_free_port()}")
    history = HistorySQLite(":memory:")
    await history.init()
    srv.iserver.history_manager.set_storage(history)
    async with srv:
        yield srv


async def _read_all(node: Node, evtype: Node) -> list[Event]:
    end = datetime.now(UTC) + timedelta(days=1)
    return await node.read_event_history(datetime.now(UTC) - timedelta(days=1), end, 0, [evtype.nodeid])


async def test_event_type_with_variable_is_stored(sqlite_server: Server) -> None:
    srv = sqlite_server
    idx = await srv.register_namespace("urn:test:history")
    etype = await srv._create_custom_type(
        idx,
        "MachineEventType",
        ua.NodeIds.BaseEventType,
        [("Station", ua.VariantType.String)],
        [("Temperature", ua.VariantType.Double)],
        [],
    )
    emitter = await srv.nodes.objects.add_object(idx, "Machine")
    await emitter.set_event_notifier([ua.EventNotifier.SubscribeToEvents, ua.EventNotifier.HistoryRead])
    await emitter.add_reference(etype.nodeid, ua.NodeIds.GeneratesEvent)
    await srv.historize_node_event(emitter, period=None)

    gen = await srv.get_event_generator(etype.nodeid, emitter.nodeid)
    gen.event.Station = "S1"
    gen.event.Temperature = 71.5
    await gen.trigger(message="hot")
    await asyncio.sleep(1)

    events = await _read_all(emitter, etype)
    assert len(events) == 1
    assert getattr(events[0], "Temperature") == 71.5
    assert getattr(events[0], "Station") == "S1"


async def test_event_of_a_subtype_is_stored(sqlite_server: Server) -> None:
    srv = sqlite_server
    idx = await srv.register_namespace("urn:test:history")
    emitter = await srv.nodes.objects.add_object(idx, "Boiler")
    await emitter.set_event_notifier([ua.EventNotifier.SubscribeToEvents, ua.EventNotifier.HistoryRead])
    condition_type = srv.get_node(ua.NodeIds.ConditionType)
    await emitter.add_reference(condition_type.nodeid, ua.NodeIds.GeneratesEvent)
    await srv.historize_node_event(emitter, period=None)

    gen = await srv.get_event_generator(ua.NodeIds.AlarmConditionType, emitter.nodeid)
    gen.event.Severity = 600
    await gen.trigger(message="subtype")
    await asyncio.sleep(1)

    events = await _read_all(emitter, condition_type)
    assert len(events) == 1
    assert getattr(events[0], "Severity") == 600


async def test_alarm_states_are_stored(sqlite_server: Server) -> None:
    srv = sqlite_server
    idx = await srv.register_namespace("urn:test:history")
    emitter = await srv.nodes.objects.add_object(idx, "Tank")
    await emitter.set_event_notifier([ua.EventNotifier.SubscribeToEvents, ua.EventNotifier.HistoryRead])
    alarm_type = srv.get_node(ua.NodeIds.AlarmConditionType)
    await emitter.add_reference(alarm_type.nodeid, ua.NodeIds.GeneratesEvent)
    await srv.historize_node_event(emitter, period=None)

    gen = await srv.get_event_generator(alarm_type.nodeid, emitter.nodeid)
    gen.event.Severity = 700
    gen.event.ActiveState = ua.LocalizedText("Active")
    setattr(gen.event, "ActiveState/Id", True)
    await gen.trigger(message="level high")
    await asyncio.sleep(1)

    events = await _read_all(emitter, alarm_type)
    assert len(events) == 1
    assert getattr(events[0], "Severity") == 700
    # ActiveState and ActiveState/Id are distinct fields and must round-trip in their own columns
    assert getattr(events[0], "ActiveState").Text == "Active"
    assert getattr(events[0], "ActiveState/Id") is True


def test_quote_identifier_escapes_embedded_double_quote() -> None:
    # an event field name containing a double quote must not break the generated SQL
    assert HistorySQLite._quote_identifier('Pre"ss') == '"Pre""ss"'
    assert HistorySQLite._list_to_sql_str(['a"b', "c"]) == '"a""b", "c"'


async def test_select_clause_with_a_browse_path_reads_its_own_column() -> None:
    clause = ua.SimpleAttributeOperand(
        BrowsePath=[ua.QualifiedName("ActiveState", 0), ua.QualifiedName("Id", 0)],
        AttributeId=ua.AttributeIds.Value,
    )
    condition_id = ua.SimpleAttributeOperand(AttributeId=ua.AttributeIds.NodeId)
    assert HistorySQLite._select_clause_name(clause) == "ActiveState/Id"
    assert HistorySQLite._select_clause_name(condition_id) == "NodeId"


async def _zone_event_types(srv: Server) -> tuple[int, Node, Node]:
    idx = await srv.register_namespace("urn:test:history")
    upper = await srv.create_custom_event_type(idx, "UpperZoneEventType", properties=[("Zone", ua.VariantType.String)])
    lower = await srv.create_custom_event_type(
        idx, "LowerZoneEventType", properties=[("zone", ua.VariantType.String), ("Level", ua.VariantType.Double)]
    )
    return idx, upper, lower


async def _trigger_zone_events(srv: Server, emitter: Node, upper: Node, lower: Node) -> None:
    upper_gen = await srv.get_event_generator(upper.nodeid, emitter.nodeid)
    upper_gen.event.Zone = "north"
    await upper_gen.trigger(message="upper")
    lower_gen = await srv.get_event_generator(lower.nodeid, emitter.nodeid)
    lower_gen.event.zone = "south"
    lower_gen.event.Level = 3.5
    await lower_gen.trigger(message="lower")
    await asyncio.sleep(1)


async def _read_zone_events(emitter: Node, upper: Node, lower: Node) -> dict[str, Event]:
    end = datetime.now(UTC) + timedelta(days=1)
    events = await emitter.read_event_history(
        datetime.now(UTC) - timedelta(days=1), end, 0, [upper.nodeid, lower.nodeid]
    )
    return {getattr(ev, "Message").Text: ev for ev in events}


async def test_event_types_with_property_names_differing_in_case(sqlite_server: Server) -> None:
    srv = sqlite_server
    idx, upper, lower = await _zone_event_types(srv)
    emitter = await srv.nodes.objects.add_object(idx, "Plant")
    await emitter.set_event_notifier([ua.EventNotifier.SubscribeToEvents, ua.EventNotifier.HistoryRead])
    await emitter.add_reference(upper.nodeid, ua.NodeIds.GeneratesEvent)
    await emitter.add_reference(lower.nodeid, ua.NodeIds.GeneratesEvent)
    await srv.historize_node_event(emitter, period=None)

    await _trigger_zone_events(srv, emitter, upper, lower)

    events = await _read_zone_events(emitter, upper, lower)
    assert getattr(events["upper"], "Zone") == "north"
    assert getattr(events["lower"], "zone") == "south"
    assert getattr(events["lower"], "Level") == 3.5


async def test_rehistorize_with_property_name_differing_in_case(sqlite_server: Server) -> None:
    srv = sqlite_server
    idx, upper, lower = await _zone_event_types(srv)
    emitter = await srv.nodes.objects.add_object(idx, "Plant")
    await emitter.set_event_notifier([ua.EventNotifier.SubscribeToEvents, ua.EventNotifier.HistoryRead])
    await emitter.add_reference(upper.nodeid, ua.NodeIds.GeneratesEvent)
    await srv.historize_node_event(emitter, period=None)
    await emitter.add_reference(lower.nodeid, ua.NodeIds.GeneratesEvent)
    await srv.dehistorize_node_event(emitter)
    await srv.historize_node_event(emitter, period=None)

    await _trigger_zone_events(srv, emitter, upper, lower)

    events = await _read_zone_events(emitter, upper, lower)
    assert getattr(events["upper"], "Zone") == "north"
    assert getattr(events["lower"], "zone") == "south"
    assert getattr(events["lower"], "Level") == 3.5


def test_column_key_folds_ascii_case_only() -> None:
    assert HistorySQLite._column_key("Zone") == HistorySQLite._column_key("zone")
    assert HistorySQLite._column_key("Ä") != HistorySQLite._column_key("ä")


async def test_event_type_node_id_with_quote_is_stored(sqlite_server: Server) -> None:
    srv = sqlite_server
    idx = await srv.register_namespace("urn:test:history")
    base = srv.get_node(ua.NodeIds.BaseEventType)
    etype = await base.add_object_type_with_id(
        ua.NodeId("Pump's AlarmType", idx), ua.QualifiedName("PumpAlarmType", idx)
    )
    await etype.add_property(idx, "Pressure", 0.0, ua.VariantType.Double)
    emitter = await srv.nodes.objects.add_object(idx, "Pump")
    await emitter.set_event_notifier([ua.EventNotifier.SubscribeToEvents, ua.EventNotifier.HistoryRead])
    await emitter.add_reference(etype.nodeid, ua.NodeIds.GeneratesEvent)
    await srv.historize_node_event(emitter, period=None)

    gen = await srv.get_event_generator(etype.nodeid, emitter.nodeid)
    gen.event.Pressure = 4.2
    await gen.trigger(message="pressure high")
    await asyncio.sleep(1)

    events = await _read_all(emitter, etype)
    assert len(events) == 1
    assert getattr(events[0], "Pressure") == 4.2


async def test_events_of_an_emitter_with_a_string_node_id_are_stored(sqlite_server: Server) -> None:
    srv = sqlite_server
    idx = await srv.register_namespace("urn:test:history")
    emitter = await srv.nodes.objects.add_object_with_id(ua.NodeId("Line1.Oven", idx), ua.QualifiedName("Oven", idx))
    gen = await srv.get_event_generator(emitting_node=emitter.nodeid)
    await srv.historize_node_event(emitter, period=None)

    await gen.trigger(message="door open")
    await asyncio.sleep(1)

    events = await _read_all(emitter, srv.get_node(ua.NodeIds.BaseEventType))
    assert [ev.Message.Text for ev in events] == ["door open"]
