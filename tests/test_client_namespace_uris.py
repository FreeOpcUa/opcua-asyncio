import asyncio
from collections.abc import AsyncGenerator
from dataclasses import replace

import pytest

from asyncua import Client, Node, Server, ua

from .conftest import find_free_port

URI = "http://namespace-uris.freeopcua.github.io"


def _with_uri(nodeid: ua.NodeId, namespaces: list[str]) -> ua.ExpandedNodeId:
    return ua.ExpandedNodeId(nodeid.Identifier, NamespaceUri=namespaces[nodeid.NamespaceIndex])


@pytest.fixture
async def server() -> AsyncGenerator[Server, None]:
    srv = Server()
    await srv.init()
    srv.set_endpoint(f"opc.tcp://127.0.0.1:{find_free_port()}")
    await srv.register_namespace(URI)
    async with srv:
        yield srv


@pytest.fixture
async def idx(server: Server) -> int:
    return await server.get_namespace_index(URI)


@pytest.fixture
async def client(server: Server) -> AsyncGenerator[Client, None]:
    async with Client(server.endpoint.geturl()) as clt:
        yield clt


@pytest.fixture
def answer_with_uris(server: Server, monkeypatch: pytest.MonkeyPatch):
    view_service = server.iserver.view_service
    browse = view_service.browse
    translate = view_service.translate_browsepaths_to_nodeids

    def patch(namespaces: list[str]) -> None:
        def browse_with_uris(params: ua.BrowseParameters) -> list[ua.BrowseResult]:
            results = browse(params)
            for result in results:
                result.References = [
                    replace(
                        ref,
                        NodeId=_with_uri(ref.NodeId, namespaces),
                        TypeDefinition=_with_uri(ref.TypeDefinition, namespaces),
                    )
                    for ref in result.References
                ]
            return results

        def translate_with_uris(paths: list[ua.BrowsePath]) -> list[ua.BrowsePathResult]:
            results = translate(paths)
            for result in results:
                for target in result.Targets:
                    target.TargetId = _with_uri(target.TargetId, namespaces)
            return results

        monkeypatch.setattr(view_service, "browse", browse_with_uris)
        monkeypatch.setattr(view_service, "translate_browsepaths_to_nodeids", translate_with_uris)

    return patch


class EventHandler:
    def __init__(self) -> None:
        self.received: asyncio.Future = asyncio.get_running_loop().create_future()

    def event_notification(self, event) -> None:
        self.received.set_result(event)


async def test_subscribe_to_custom_event_type(server, client, idx, answer_with_uris):
    event_type = await server.create_custom_event_type(
        idx, "CycleEventType", properties=[("CycleCount", ua.VariantType.Int32)]
    )
    generator = await server.get_event_generator(event_type.nodeid)
    answer_with_uris(await server.get_namespace_array())
    found = await client.nodes.base_event_type.get_child_from_string(f"{idx}:CycleEventType")
    handler = EventHandler()
    async with await client.create_subscription(10, handler) as subscription:
        await subscription.subscribe_events(evtypes=[found.nodeid])
        generator.event.CycleCount = 7
        await generator.trigger()
        event = await asyncio.wait_for(handler.received, 5)
    assert event.CycleCount == 7
    assert event.EventType == event_type.nodeid


async def test_browsed_nodes_are_usable(server, client, idx, answer_with_uris):
    object_type = await server.nodes.base_object_type.add_object_type(idx, "MachineType")
    machine = await server.nodes.objects.add_object(idx, "Machine", objecttype=object_type.nodeid)
    variable = await machine.add_variable(idx, "Speed", 3)
    answer_with_uris(await server.get_namespace_array())
    references = await client.nodes.objects.get_references(ua.NodeIds.HierarchicalReferences)
    [reference] = [ref for ref in references if ref.BrowseName.Name == "Machine"]
    assert reference.NodeId == machine.nodeid
    assert reference.TypeDefinition == object_type.nodeid
    [child] = await Node(client.uaclient.session, reference.NodeId).get_children()
    assert child.nodeid == variable.nodeid
    assert await child.read_value() == 3


async def test_browse_next_resolves_uris(server, client, idx, answer_with_uris):
    folder = await server.nodes.objects.add_folder(idx, "Folder")
    children = [await folder.add_variable(idx, f"Child{i}", i) for i in range(3)]
    answer_with_uris(await server.get_namespace_array())
    description = ua.BrowseDescription(
        NodeId=folder.nodeid,
        BrowseDirection=ua.BrowseDirection.Forward,
        ReferenceTypeId=ua.NodeIds.HasComponent,
        ResultMask=ua.BrowseResultMask.All,
    )
    params = ua.BrowseParameters(RequestedMaxReferencesPerNode=1, NodesToBrowse=[description])
    [page] = await client.uaclient.session.browse(params)
    found = [ref.NodeId for ref in page.References]
    while page.ContinuationPoint:
        next_params = ua.BrowseNextParameters(
            ReleaseContinuationPoints=False, ContinuationPoints=[page.ContinuationPoint]
        )
        [page] = await client.uaclient.session.browse_next(next_params)
        found.extend(ref.NodeId for ref in page.References)
    assert found == [child.nodeid for child in children]


async def test_namespace_array_is_read_again_only_for_a_new_uri(server, client, idx, answer_with_uris, mocker):
    await server.nodes.objects.add_folder(idx, "First")
    answer_with_uris(await server.get_namespace_array())
    read = mocker.spy(client.uaclient.session, "read_attributes")
    await client.nodes.objects.get_children()
    await client.nodes.objects.get_children()
    assert read.call_count == 1
    new_idx = await server.register_namespace("urn:added:later")
    second = await server.nodes.objects.add_folder(new_idx, "Second")
    answer_with_uris(await server.get_namespace_array())
    assert second in await client.nodes.objects.get_children()
    assert read.call_count == 2


async def test_new_session_reads_the_namespace_array_again(server, client, idx, answer_with_uris):
    folder = await server.nodes.objects.add_folder(idx, "Folder")
    namespaces = await server.get_namespace_array()
    answer_with_uris(namespaces)
    assert folder in await client.nodes.objects.get_children()
    await client.close_session()
    namespace_array = server.get_node(ua.NodeIds.Server_NamespaceArray)
    await namespace_array.write_value([*namespaces[:idx], "urn:inserted", *namespaces[idx:]])
    await client.create_session()
    await client.activate_session()
    nodeids = [node.nodeid for node in await client.nodes.objects.get_children()]
    assert ua.NodeId(folder.nodeid.Identifier, idx + 1) in nodeids


@pytest.mark.parametrize(
    "nodeid",
    [
        ua.ExpandedNodeId(5000, NamespaceUri="urn:unknown"),
        ua.ExpandedNodeId(5000, NamespaceUri=URI, ServerIndex=1),
    ],
)
async def test_unresolvable_nodeids_are_returned_unchanged(server, client, nodeid, monkeypatch):
    result = ua.BrowseResult(References=[ua.ReferenceDescription(NodeId=nodeid)])
    monkeypatch.setattr(server.iserver.view_service, "browse", lambda params: [result])
    [reference] = await client.nodes.objects.get_references()
    assert reference.NodeId.to_string() == nodeid.to_string()
