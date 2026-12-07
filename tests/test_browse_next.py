from asyncua import ua
from asyncua.server.browse_continuation import MAX_CONTINUATION_POINTS, BrowseContinuationPoints


def _browse_result(count: int) -> ua.BrowseResult:
    return ua.BrowseResult(References=[ua.ReferenceDescription(NodeId=ua.NodeId(i)) for i in range(count)])


def _identifiers(result: ua.BrowseResult) -> list[object]:
    return [reference.NodeId.Identifier for reference in result.References]


def test_result_within_the_page_size_needs_no_continuation_point() -> None:
    points = BrowseContinuationPoints()
    assert points.first_page(_browse_result(3), 3).ContinuationPoint is None
    assert points.first_page(_browse_result(3), 0).ContinuationPoint is None


def test_pages_follow_each_other_until_the_references_are_exhausted() -> None:
    points = BrowseContinuationPoints()
    first = points.first_page(_browse_result(5), 2)
    second = points.next_page(first.ContinuationPoint, release=False)
    third = points.next_page(second.ContinuationPoint, release=False)
    assert [_identifiers(page) for page in (first, second, third)] == [[0, 1], [2, 3], [4]]
    assert third.ContinuationPoint is None


def test_continuation_point_is_usable_only_once() -> None:
    points = BrowseContinuationPoints()
    first = points.first_page(_browse_result(5), 2)
    points.next_page(first.ContinuationPoint, release=False)
    again = points.next_page(first.ContinuationPoint, release=False)
    assert again.StatusCode.value == ua.StatusCodes.BadContinuationPointInvalid


def test_released_continuation_point_returns_nothing_and_is_forgotten() -> None:
    points = BrowseContinuationPoints()
    first = points.first_page(_browse_result(5), 2)
    released = points.next_page(first.ContinuationPoint, release=True)
    assert released.StatusCode.is_good()
    assert released.References == []
    after = points.next_page(first.ContinuationPoint, release=False)
    assert after.StatusCode.value == ua.StatusCodes.BadContinuationPointInvalid


def test_browse_fails_when_too_many_continuation_points_are_pending() -> None:
    points = BrowseContinuationPoints()
    for _ in range(MAX_CONTINUATION_POINTS):
        assert points.first_page(_browse_result(2), 1).StatusCode.is_good()
    assert points.first_page(_browse_result(2), 1).StatusCode.value == ua.StatusCodes.BadNoContinuationPoints


async def test_browse_and_browse_next_services_page_the_references(opc) -> None:
    folder = await opc.opc.nodes.objects.add_folder(2, "BrowseNextFolder")
    children = [await folder.add_variable(2, f"BrowseNextChild{i}", i) for i in range(5)]
    description = ua.BrowseDescription(
        NodeId=folder.nodeid,
        BrowseDirection=ua.BrowseDirection.Forward,
        ReferenceTypeId=ua.NodeId(ua.ObjectIds.HasComponent),
        IncludeSubtypes=True,
        ResultMask=ua.BrowseResultMask.All,
    )
    params = ua.BrowseParameters(RequestedMaxReferencesPerNode=2, NodesToBrowse=[description])
    [page] = await folder.session.browse(params)
    found = _identifiers(page)
    while page.ContinuationPoint:
        assert len(page.References) == 2
        next_params = ua.BrowseNextParameters(
            ReleaseContinuationPoints=False, ContinuationPoints=[page.ContinuationPoint]
        )
        [page] = await folder.session.browse_next(next_params)
        found.extend(_identifiers(page))
    await opc.opc.delete_nodes([folder], recursive=True)
    assert found == [child.nodeid.Identifier for child in children]
