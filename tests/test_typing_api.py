"""
Static checks of the public API types. mypy checks this file with no error code disabled.
"""

from typing import assert_type

from asyncua import ua


def check_ua_constructors() -> None:
    assert_type(ua.NodeId.from_string("i=1"), ua.NodeId)
    assert_type(ua.ExpandedNodeId.from_string("i=1;srv=2"), ua.ExpandedNodeId)
    assert_type(ua.Variant.from_python(1), ua.Variant)
    assert_type(ua.Variant.array(ua.VariantType.Double, [1.0]), ua.Variant)
    assert_type(ua.DataValue.from_python(1), ua.DataValue)
    assert_type(ua.Argument.scalar(ua.NodeIds.Int32), ua.Argument)
    assert_type(ua.Argument.array(ua.NodeIds.Int32, "values"), ua.Argument)


def test_typing_checks_are_importable() -> None:
    check_ua_constructors()
