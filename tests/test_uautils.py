from dataclasses import dataclass

import pytest

from asyncua import ua
from asyncua.common.ua_utils import copy_dataclass_attr, val_to_string


def test_copy_dataclass_attr() -> None:
    @dataclass
    class A:
        x: int = 1
        y: int = 2

    @dataclass
    class B:
        y: int = 12
        z: int = 13

    b = B()
    a = A()

    assert a.y != b.y
    copy_dataclass_attr(a, b)
    assert a.y == b.y == 2
    assert a.x == 1
    assert b.z == 13

    b.y = 9
    copy_dataclass_attr(b, a)
    assert a.y == b.y == 9
    assert a.x == 1
    assert b.z == 13


@pytest.mark.parametrize("value", ["a" * 101, b"a" * 101])
def test_val_to_string_truncates_array_items(value: str | bytes) -> None:
    assert val_to_string([value], truncate=True) == "[aaaaaaaaaa....aaaaaaaaaa]"
    assert val_to_string((value,), truncate=True) == "[aaaaaaaaaa....aaaaaaaaaa]"
    assert val_to_string([[value]], truncate=True) == "[[aaaaaaaaaa....aaaaaaaaaa]]"
    assert val_to_string([value]) == "[" + "a" * 101 + "]"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("a" * 101, "aaaaaaaaaa....aaaaaaaaaa"),
        (["a" * 101], "[aaaaaaaaaa....aaaaaaaaaa]"),
        (b"a" * 101, "aaaaaaaaaa....aaaaaaaaaa"),
    ],
)
def test_val_to_string_truncates_data_value(value: str | list[str] | bytes, expected: str) -> None:
    data_value = ua.DataValue(ua.Variant.from_python(value))
    assert val_to_string(data_value, truncate=True) == expected
    assert val_to_string(data_value) == val_to_string(value)
