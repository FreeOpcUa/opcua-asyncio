import uuid

from asyncua import ua

MAX_CONTINUATION_POINTS = 100


class BrowseContinuationPoints:
    """
    References of one session that did not fit in a Browse response, waiting for BrowseNext.
    """

    def __init__(self) -> None:
        self._pending: dict[bytes, tuple[list[ua.ReferenceDescription], int]] = {}

    def first_page(self, result: ua.BrowseResult, page_size: int) -> ua.BrowseResult:
        if page_size <= 0 or len(result.References) <= page_size:
            return result
        if len(self._pending) >= MAX_CONTINUATION_POINTS:
            return ua.BrowseResult(StatusCode=ua.StatusCode(ua.StatusCodes.BadNoContinuationPoints))
        return self._page(result.References, page_size)

    def next_page(self, continuation_point: bytes | None, release: bool) -> ua.BrowseResult:
        pending = None if continuation_point is None else self._pending.pop(continuation_point, None)
        if pending is None:
            return ua.BrowseResult(StatusCode=ua.StatusCode(ua.StatusCodes.BadContinuationPointInvalid))
        if release:
            return ua.BrowseResult()
        return self._page(*pending)

    def _page(self, references: list[ua.ReferenceDescription], page_size: int) -> ua.BrowseResult:
        result = ua.BrowseResult(References=references[:page_size])
        if len(references) > page_size:
            result.ContinuationPoint = uuid.uuid4().bytes
            self._pending[result.ContinuationPoint] = (references[page_size:], page_size)
        return result
