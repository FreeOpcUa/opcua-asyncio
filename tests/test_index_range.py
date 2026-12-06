import pytest

from asyncua import ua
from asyncua.server.index_range import IndexRangeError, read_index_range, write_index_range

ARRAY = ua.DataValue(ua.Variant([10, 11, 12, 13], ua.VariantType.Int32))
TEXT = ua.DataValue(ua.Variant("abcdef", ua.VariantType.String))


@pytest.mark.parametrize(
    ("value", "index_range", "expected"),
    [
        (ARRAY, "0", [10]),
        (ARRAY, "1:2", [11, 12]),
        (ARRAY, "2:10", [12, 13]),
        (TEXT, "1:3", "bcd"),
        (ua.DataValue(ua.Variant(b"abcdef", ua.VariantType.ByteString)), "5", b"f"),
    ],
)
def test_read_index_range(value: ua.DataValue, index_range: str, expected: object) -> None:
    result = read_index_range(value, index_range)
    assert result.Value.Value == expected
    assert result.Value.VariantType == value.Value.VariantType


@pytest.mark.parametrize(
    ("value", "index_range", "status"),
    [
        (ARRAY, "4", ua.StatusCodes.BadIndexRangeNoData),
        (ARRAY, "2:1", ua.StatusCodes.BadIndexRangeInvalid),
        (ARRAY, "1:1", ua.StatusCodes.BadIndexRangeInvalid),
        (ARRAY, "-1", ua.StatusCodes.BadIndexRangeInvalid),
        (ARRAY, "a:b", ua.StatusCodes.BadIndexRangeInvalid),
        (ARRAY, "1:2,0:1", ua.StatusCodes.BadIndexRangeInvalid),
        (ua.DataValue(ua.Variant(5, ua.VariantType.Int32)), "0", ua.StatusCodes.BadIndexRangeNoData),
    ],
)
def test_read_index_range_errors(value: ua.DataValue, index_range: str, status: int) -> None:
    assert read_index_range(value, index_range).StatusCode.value == status


def test_read_index_range_keeps_a_bad_value() -> None:
    bad = ua.DataValue(StatusCode=ua.StatusCode(ua.StatusCodes.BadNodeIdUnknown))
    assert read_index_range(bad, "0") is bad


def test_write_index_range_replaces_only_the_selected_elements() -> None:
    patch = ua.DataValue(ua.Variant([21, 22], ua.VariantType.Int32))
    assert write_index_range(ARRAY, patch, "1:2").Value.Value == [10, 21, 22, 13]
    assert ARRAY.Value.Value == [10, 11, 12, 13]


def test_write_index_range_in_a_string() -> None:
    patch = ua.DataValue(ua.Variant("XY", ua.VariantType.String))
    assert write_index_range(TEXT, patch, "2:3").Value.Value == "abXYef"


@pytest.mark.parametrize(
    ("patch", "index_range", "status"),
    [
        ([21, 22], "3:4", ua.StatusCodes.BadIndexRangeNoData),
        ([21, 22, 23], "1:2", ua.StatusCodes.BadIndexRangeDataMismatch),
        ("ab", "1:2", ua.StatusCodes.BadTypeMismatch),
        ([21, 22], "2:1", ua.StatusCodes.BadIndexRangeInvalid),
    ],
)
def test_write_index_range_errors(patch: object, index_range: str, status: int) -> None:
    with pytest.raises(IndexRangeError) as error:
        write_index_range(ARRAY, ua.DataValue(ua.Variant.from_python(patch)), index_range)
    assert error.value.code == status


async def test_index_range_through_read_and_write_services(opc) -> None:
    node = await opc.opc.nodes.objects.add_variable(2, "IndexRangeArray", [10, 11, 12, 13], ua.VariantType.Int32)
    await node.set_writable()
    patch = ua.DataValue(ua.Variant([21, 22], ua.VariantType.Int32))
    await node.write_attribute(ua.AttributeIds.Value, patch, indexrange="1:2")
    assert await node.read_value() == [10, 21, 22, 13]
    assert (await node.read_attribute(ua.AttributeIds.Value, indexrange="2:3")).Value.Value == [22, 13]
    with pytest.raises(ua.uaerrors.BadIndexRangeNoData):
        await node.read_attribute(ua.AttributeIds.Value, indexrange="7")
    await opc.opc.delete_nodes([node])
