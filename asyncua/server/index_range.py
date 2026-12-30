"""
One-dimensional NumericRange ("3" or "1:2") applied to array, string and bytestring values.
https://reference.opcfoundation.org/Core/Part4/v105/docs/7.27
"""

import dataclasses
from typing import Any

from asyncua import ua


class IndexRangeError(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(ua.StatusCode(code).name)
        self.code = code


def parse_index_range(index_range: str) -> slice:
    bounds = index_range.split(":")
    if len(bounds) > 2 or not all(bound.isascii() and bound.isdigit() for bound in bounds):
        raise IndexRangeError(ua.StatusCodes.BadIndexRangeInvalid)
    first, last = int(bounds[0]), int(bounds[-1])
    if len(bounds) == 2 and first >= last:
        raise IndexRangeError(ua.StatusCodes.BadIndexRangeInvalid)
    return slice(first, last + 1)


def read_index_range(value: ua.DataValue, index_range: str) -> ua.DataValue:
    if value.StatusCode is not None and value.StatusCode.is_bad():
        return value
    try:
        selected = _indexable(value)[parse_index_range(index_range)]
        if not selected:
            raise IndexRangeError(ua.StatusCodes.BadIndexRangeNoData)
    except IndexRangeError as error:
        return ua.DataValue(StatusCode=ua.StatusCode(error.code))
    return _with_value(value, selected)


def write_index_range(current: ua.DataValue, new: ua.DataValue, index_range: str) -> ua.DataValue:
    selection = parse_index_range(index_range)
    target = _indexable(current)
    if selection.stop > len(target):
        raise IndexRangeError(ua.StatusCodes.BadIndexRangeNoData)
    if new.Value is None or type(new.Value.Value) is not type(target):
        raise IndexRangeError(ua.StatusCodes.BadTypeMismatch)
    if len(new.Value.Value) != selection.stop - selection.start:
        raise IndexRangeError(ua.StatusCodes.BadIndexRangeDataMismatch)
    patched = target[: selection.start] + new.Value.Value + target[selection.stop :]
    return dataclasses.replace(new, Value=_with_value(current, patched).Value)


def _indexable(value: ua.DataValue) -> Any:
    if value.Value is None or not isinstance(value.Value.Value, list | str | bytes):
        raise IndexRangeError(ua.StatusCodes.BadIndexRangeNoData)
    return value.Value.Value


def _with_value(value: ua.DataValue, content: Any) -> ua.DataValue:
    variant = ua.Variant(content, value.Value.VariantType) if value.Value else None
    return dataclasses.replace(value, Value=variant)
