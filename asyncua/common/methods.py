"""
High level method related functions
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Sequence
from functools import wraps
from typing import Any, ParamSpec, TypeVar, cast

import asyncua
from asyncua import ua
from asyncua.common.session_interface import AbstractSession
from asyncua.common.ua_utils import require_type

_P = ParamSpec("_P")
_R = TypeVar("_R")


async def call_method(parent: asyncua.Node, methodid: ua.NodeId, *args: Any) -> list[Any]:
    """
    Call the OPC-UA method methodid on parent with python values as arguments.
    Return the output arguments as a list of python values, empty when the method has none.
    """
    outputs = await call_method_with_variants(parent, methodid, [ua.Variant.from_python(arg) for arg in args])
    return [output.Value for output in outputs]


async def call_method_with_variants(
    parent: asyncua.Node, methodid: ua.NodeId, args: Sequence[ua.Variant]
) -> list[ua.Variant]:
    """
    Call the OPC-UA method methodid on parent with variants as arguments and return the output variants.
    """
    result = await _call_method(parent.session, parent.nodeid, methodid, list(args))
    result.StatusCode.check()
    return result.OutputArguments or []


async def call_method_full(parent: asyncua.Node, methodid: ua.NodeId, *args: Any) -> ua.CallMethodResult:
    """
    Call the OPC-UA method methodid on parent with python values as arguments.
    Return the CallMethodResult with its OutputArguments converted to python values.
    Raise `ua.UaStatusCodeError` only for a Bad status: an Uncertain result is returned, so check its StatusCode.
    """
    arguments = [ua.Variant.from_python(arg) for arg in args]
    result = await _call_method(parent.session, parent.nodeid, methodid, arguments)
    if result.StatusCode.is_bad():
        raise ua.UaStatusCodeError(result.StatusCode.value)
    result.OutputArguments = [var.Value for var in result.OutputArguments or []]
    return result


async def _call_method(
    session: AbstractSession,
    parentnodeid: ua.NodeId,
    methodid: ua.NodeId,
    arguments: list[ua.Variant],
) -> ua.CallMethodResult:
    require_type(methodid, ua.NodeId, "method", "find the method with get_child_from_string and pass its nodeid")
    request = ua.CallMethodRequest()
    request.ObjectId = parentnodeid
    request.MethodId = methodid
    request.InputArguments = arguments
    results = await session.call([request])
    return results[0]


def uamethod(func: Callable[_P, _R]) -> Callable[_P, _R]:
    """
    Method decorator to automatically convert
    arguments and output to and from variants
    """
    callback: Callable[..., Any] = func
    if inspect.iscoroutinefunction(func):

        @wraps(func)
        async def wrapper(parent: Any, *args: Any) -> Any:
            func_args = _format_call_inputs(parent, *args)
            result = await callback(*func_args)
            return _format_call_outputs(result)

    else:

        @wraps(func)
        def wrapper(parent: Any, *args: Any) -> Any:
            func_args = _format_call_inputs(parent, *args)
            result = callback(*func_args)
            return _format_call_outputs(result)

    return cast(Callable[_P, _R], wrapper)


def _format_call_inputs(parent: Any, *args: Any) -> tuple[Any, ...]:
    if isinstance(parent, ua.NodeId):
        return (parent, *[arg.Value for arg in args])
    self = parent
    parent = args[0]
    args = args[1:]
    return (self, parent, *[arg.Value for arg in args])


def _format_call_outputs(result: Any) -> Any:
    if result is None:
        return []
    if isinstance(result, ua.CallMethodResult):
        result.OutputArguments = _to_variants(result.OutputArguments)
        return result
    if isinstance(result, ua.StatusCode):
        return result
    if isinstance(result, tuple):
        return _to_variants(result)
    return _to_variants([result])


def _to_variants(values: Sequence[Any]) -> list[ua.Variant]:
    return [value if isinstance(value, ua.Variant) else ua.Variant.from_python(value) for value in values]
