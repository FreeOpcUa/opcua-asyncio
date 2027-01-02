import asyncio
import logging
import selectors
import socket
import struct
import time
import uuid
from datetime import UTC
from typing import Any, ClassVar
from unittest.mock import Mock, patch

import pytest

from asyncua import pubsub, ua
from asyncua.common.node import Node
from asyncua.common.utils import Buffer
from asyncua.pubsub.connection import PubSubConnection
from asyncua.pubsub.dataset import DataSetMeta, PublishedDataSet
from asyncua.pubsub.reader import _CHUNK_TOTAL_SIZE_LIMIT, DataSetReader, ReaderGroup
from asyncua.pubsub.uadp import (
    DeltaVariant,
    MessageDataSetFlags,
    MessageHeaderFlags,
    UadpChunk,
    UadpDataSetDataValue,
    UadpDataSetDeltaDataValue,
    UadpDataSetDeltaVariant,
    UadpDataSetKeepAlive,
    UadpDataSetMessage,
    UadpDataSetMessageHeader,
    UadpDataSetRaw,
    UadpDataSetSkipped,
    UadpDataSetVariant,
    UadpDiscoveryAnnouncement,
    UadpDiscoveryProbe,
    UadpGroupHeader,
    UadpHeader,
    UadpNetworkMessage,
    _unpack_payload,
)
from asyncua.pubsub.udp import OpcUdp, UdpSettings
from asyncua.pubsub.writer import DataSetWriter, WriterGroup
from asyncua.server.server import Server
from asyncua.ua.object_ids import ObjectIds
from asyncua.ua.status_codes import StatusCodes
from asyncua.ua.ua_binary import Primitives, to_binary
from asyncua.ua.uaerrors import UaError, UaStatusCodeError
from asyncua.ua.uatypes import (
    Byte,
    DataValue,
    DateTime,
    Int16,
    Int32,
    Int64,
    NodeId,
    StatusCode,
    String,
    UInt16,
    UInt32,
    UInt64,
    Variant,
    VariantType,
)

_logger = logging.getLogger(__name__)


def _get_test_msg() -> UadpNetworkMessage:
    gp_header = UadpGroupHeader(UInt16(2), NetworkMessageNo=UInt16(3), SequenceNo=UInt16(5))
    datasets = [
        UadpDataSetVariant(
            Header=UadpDataSetMessageHeader(True, UInt16(5), DateTime.now(UTC), None, UInt16(StatusCodes.Good)),
            Data=[Variant.from_python(123), Variant.from_python(True), Variant.from_python("1234565456")],
        ),
        UadpDataSetDataValue(
            Header=UadpDataSetMessageHeader(True, UInt16(5), DateTime.now(UTC), None, UInt16(StatusCodes.Good)),
            Data=[
                DataValue(Variant.from_python(123), StatusCode(UInt32(StatusCodes.Good)), None, DateTime.now(UTC)),
                DataValue(Variant.from_python(True), StatusCode(UInt32(StatusCodes.Good)), None, DateTime.now(UTC)),
                DataValue(
                    Variant.from_python("1234565456"), StatusCode(UInt32(StatusCodes.Good)), None, DateTime.now(UTC)
                ),
                DataValue(None, StatusCode(UInt32(StatusCodes.BadNodeIdUnknown)), None, DateTime.now(UTC)),
            ],
        ),
    ]
    return UadpNetworkMessage(
        UadpHeader(UInt16(16)),
        GroupHeader=gp_header,
        Timestamp=DateTime.now(UTC),
        DataSetPayloadHeader=[UInt16(5), UInt16(4)],
        Payload=datasets,
    )


def test_uadp_basic():
    msg = _get_test_msg()
    b = msg.to_binary()
    buffer = Buffer(b)
    new_msg = msg.from_binary(buffer)
    assert msg, new_msg


def test_uadp_header_publisher_id_roundtrip() -> None:
    # Every PublisherId type must survive a wire round-trip with its type intact.
    # (C1: a String id used to decode to a plain str that could not be re-encoded.)
    for publisher_id in [Byte(5), UInt16(13), UInt32(55), UInt64(0x0102030405060708), String("TestPub")]:
        header = UadpHeader(PublisherId=publisher_id)
        data = header.to_binary(MessageHeaderFlags.NONE)
        _flags, decoded = UadpHeader.from_binary(Buffer(data))
        assert decoded.PublisherId == publisher_id
        assert type(decoded.PublisherId) is type(publisher_id)


def test_opcudp_wraps_raw_publisher_id() -> None:
    # A connection hands the PublisherId to OpcUdp as a Variant whose .Value may be
    # a bare int/str. OpcUdp must wrap it by VariantType so the UADP header encoder
    # can set the correct type flags. (C1: a bare value was packed as Byte, or raised
    # struct.error when > 255, and a bare str raised struct.error.)
    settings = UdpSettings(Url="opc.udp://127.0.0.1:4840")
    udp = OpcUdp(settings, None, Variant(300, VariantType.UInt32))
    pid = udp.get_publisher_id()
    assert type(pid) is UInt32
    assert pid == 300

    udp = OpcUdp(settings, None, Variant("TestPub", VariantType.String))
    pid = udp.get_publisher_id()
    assert type(pid) is String
    assert pid == "TestPub"


def test_uadp_header_encodes_spec_type_field() -> None:
    # Independent wire vectors per Table 154: UADPFlags bit 7 signals that
    # ExtendedFlags1 follows; its bits 0-2 carry the PublisherId type as a
    # 3-bit field (000 Byte, 001 UInt16, 010 UInt32, 011 UInt64, 100 String).
    vectors = [
        (UadpHeader(Byte(5)), b"\x10\x05"),
        (UadpHeader(UInt16(13)), b"\x90\x01\x0d\x00"),
        (UadpHeader(UInt32(55)), b"\x90\x02\x37\x00\x00\x00"),
        (UadpHeader(UInt64(0x0102030405060708)), b"\x90\x03\x08\x07\x06\x05\x04\x03\x02\x01"),
        (UadpHeader(String("TestPub")), b"\x90\x04\x07\x00\x00\x00TestPub"),
    ]
    for header, expected in vectors:
        assert header.to_binary(MessageHeaderFlags.NONE) == expected


def test_uadp_header_decodes_spec_type_field() -> None:
    # The same independent vectors must decode back with the right type: the
    # decoder may not dispatch on single overlapping bits.
    vectors = [
        (b"\x10\x05", Byte(5)),
        (b"\x90\x01\x0d\x00", UInt16(13)),
        (b"\x90\x02\x37\x00\x00\x00", UInt32(55)),
        (b"\x90\x03\x08\x07\x06\x05\x04\x03\x02\x01", UInt64(0x0102030405060708)),
        (b"\x90\x04\x07\x00\x00\x00TestPub", String("TestPub")),
    ]
    for data, expected in vectors:
        _flags, decoded = UadpHeader.from_binary(Buffer(data))
        assert decoded.PublisherId == expected
        assert type(decoded.PublisherId) is type(expected)


def test_uadp_uint64_publisher_id_keeps_following_fields_aligned() -> None:
    # A spec-compliant UInt64 message (type 011) must consume 8 bytes; the
    # DataSetClassId that follows proves the offset stayed aligned.
    guid = uuid.UUID("01020304-0506-0708-090a-0b0c0d0e0f10")
    data = b"\x90\x0b" + (0x0102030405060708).to_bytes(8, "little") + Primitives.Guid.pack(guid)
    _flags, decoded = UadpHeader.from_binary(Buffer(data))
    assert decoded.PublisherId == UInt64(0x0102030405060708)
    assert type(decoded.PublisherId) is UInt64
    assert decoded.DataSetClassId == guid


def test_uadp_header_rejects_reserved_publisher_id_types() -> None:
    # Table 154: type values 101, 110 and 111 are reserved and receivers shall
    # skip the message. The old code decoded 110/111 as String (reading a length
    # prefix from raw bytes) and 101 as Byte, silently misreading the header.
    for ext1 in (0x05, 0x06, 0x07):
        with pytest.raises(UaError):
            UadpHeader.from_binary(Buffer(b"\x90" + bytes([ext1]) + b"\x00" * 8))


def test_uadp_header_ignores_type_when_publisher_id_disabled() -> None:
    # Table 154: if the PublisherId-enabled flag (UADPFlags bit 4) is false the
    # type field shall be handled as false; no PublisherId is present on the wire.
    _flags, decoded = UadpHeader.from_binary(Buffer(b"\x80\x03"))
    assert decoded.PublisherId is None


def test_uadp_network_message_uint64_publisher_id_prefix() -> None:
    # Full message path: UADPVersion 1, GroupHeader, PayloadHeader and a UInt64
    # PublisherId (type 011) yield this wire prefix.
    msg = UadpNetworkMessage(
        UadpHeader(UInt64(0x0102030405060708)),
        GroupHeader=UadpGroupHeader(UInt16(2), NetworkMessageNo=UInt16(3), SequenceNo=UInt16(5)),
        DataSetPayloadHeader=[UInt16(5)],
        Payload=[
            UadpDataSetRaw(
                Header=UadpDataSetMessageHeader(True, UInt16(5), DateTime.now(UTC), None, UInt16(StatusCodes.Good)),
                Data=b"\x01\x02\x03\x04\x05",
            )
        ],
    )
    assert msg.to_binary()[:10] == b"\xf1\x03" + (0x0102030405060708).to_bytes(8, "little")


class _Receiver:
    msgs: list[UadpNetworkMessage]

    def __init__(self) -> None:
        self.msgs = []

    async def got_uadp(self, msg: UadpNetworkMessage):
        # Called when a msg is received
        self.msgs.append(msg)


async def test_connection():
    for ids in [Byte(5), UInt16(13), UInt32(55), UInt64(33), "TestPub"]:
        con = PubSubConnection.udp_uadp("test", ids, UdpSettings(Url="opc.udp://127.0.0.1:4840"))
        recv = _Receiver()
        con.set_receiver(recv)
        msg = _get_test_msg()
        try:
            await con.start()
            await asyncio.sleep(0.001)
            await con.send_uadp_msg(msg)
            await asyncio.sleep(0.01)
            assert msg == recv.msgs[0]
        finally:
            await con.stop()


CFG = {
    "PublisherId": UInt16(1),
    "WriterGroupId": UInt16(1),
    "DataSetWriterId": UInt16(32),
    "url": "opc.udp://224.0.0.22:4840",
    "PdsName": "SimpleDataSet",
}


async def create_published_dataset() -> PublishedDataSet:
    dataset = DataSetMeta.Create(String("Simple"))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("Int32"), VariantType.Int32))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("String"), VariantType.String))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("Bool"), ObjectIds.Boolean))
    dataset.add_field(pubsub.DataSetField.CreateArray(String("ArrayInt16"), ObjectIds.Double))
    return pubsub.PublishedDataSet.Create(CFG["PdsName"], dataset)


class OnDataReceived:
    values: ClassVar[dict[Any, Any]] = {}

    async def on_dataset_received(self, meta: pubsub.DataSetMeta, fields: list[pubsub.DataSetValue]):
        _logger.info("Got Dataset %s", meta.Name)
        if meta.Name not in self.values:
            self.values[meta.Name] = {}
        for f in fields:
            self.values[meta.Name][f.Meta.Name] = f.Value

    async def on_state_change(self, meta: pubsub.DataSetMeta, state):
        _logger.info("State changed %s - %s", meta.Name, state.name)


async def test_full_simple():
    pds = await create_published_dataset()
    source = pds.get_source()
    source.datasources["Simple"] = {
        "Int32": DataValue(Variant.from_python(Int32(1))),
        "String": DataValue(Variant.from_python("0")),
        "Bool": DataValue(Variant.from_python(True)),
        "ArrayInt16": DataValue(Variant.from_python([UInt16(123), UInt16(234)])),
    }
    sink = OnDataReceived()
    pub_writer = pubsub.WriterGroup.new_uadp(
        name=String("WriterGroup1"),
        writer_group_id=CFG["WriterGroupId"],
        publishing_interval=100,
        writer=[
            pubsub.DataSetWriter.new_uadp(
                name=String("Writer1"),
                dataset_writer_id=CFG["DataSetWriterId"],
                dataset_name=CFG["PdsName"],
                datavalue=True,
            )
        ],
    )
    pub_reader = ReaderGroup.new(
        name="ReaderGroup1",
        reader=[
            DataSetReader.new(
                name="SimpleDataSetReader",
                publisherId=Variant.from_python(CFG["PublisherId"]),
                writer_group_id=CFG["WriterGroupId"],
                dataset_writer_id=CFG["DataSetWriterId"],
                meta=await pds.get_meta(),
                subscribed=sink,
                enabled=True,
            )
        ],
        enable=True,
    )
    con = pubsub.PubSubConnection.udp_uadp(
        "Publisher Connection1 UDP UADP", CFG["PublisherId"], UdpSettings(Url=CFG["url"])
    )
    await con.add_writer_group(pub_writer)
    await con.add_reader_group(pub_reader)
    ps = pubsub.PubSub()
    await ps.add_connection(con)
    await ps.add_published_dataset(pds)
    async with ps:
        await asyncio.sleep(0.5)
        for x in range(10):
            i32 = Int32(x)
            source.datasources["Simple"]["Int32"] = DataValue(Variant.from_python(i32))
            source.datasources["Simple"]["String"] = DataValue(Variant.from_python(str(i32)))
            source.datasources["Simple"]["Bool"] = DataValue(Variant.from_python((i32 % 2) > 0))
            source.datasources["Simple"]["ArrayInt16"] = DataValue(
                Variant.from_python([UInt16(1), UInt16(2), UInt16(3)])
            )
            await asyncio.sleep(0.2)
            for key in source.datasources:
                assert source.datasources[key] == sink.values[key]


@pytest.fixture
async def pusbsub_src_nodes(server) -> list[NodeId]:
    node = server.nodes.objects
    ns = 1
    folder = await node.add_folder_with_id(NodeId(String("SrcTestNodes"), Int16(ns)), ua.QualifiedName("TestNodes"))
    nodes = [
        await folder.add_variable_with_id(
            NodeId(String("PubInt32"), Int16(ns)), ua.QualifiedName("Int32"), ua.Variant(1, VariantType.Int32)
        ),
        await folder.add_variable_with_id(
            NodeId(String("PubString"), Int16(ns)), ua.QualifiedName("String"), ua.Variant.from_python("DemoString")
        ),
        await folder.add_variable_with_id(
            NodeId(String("PubBool"), Int16(ns)), ua.QualifiedName("Bool"), ua.Variant(True, VariantType.Boolean)
        ),
        await folder.add_variable_with_id(
            NodeId(String("PubArrayInt16"), Int16(ns)),
            ua.QualifiedName("ArrayInt16"),
            ua.Variant([1, 2, 3], VariantType.Int16),
        ),
    ]
    for n in nodes:
        await n.set_writable()
    return nodes


@pytest.fixture
async def pubsub_dest_nodes(server) -> list[NodeId]:
    node = server.nodes.objects
    ns = 1
    dest_folder = await node.add_folder_with_id(
        NodeId(String("DestTestNodes"), Int16(ns)), ua.QualifiedName("TestNodes")
    )
    dest_nodes = [
        await dest_folder.add_variable_with_id(
            NodeId(String("DestPubInt32"), Int16(ns)), ua.QualifiedName("Int32"), ua.Variant(1, VariantType.Int32)
        ),
        await dest_folder.add_variable_with_id(
            NodeId(String("DestPubString"), Int16(ns)), ua.QualifiedName("String"), ua.Variant.from_python("DemoString")
        ),
        await dest_folder.add_variable_with_id(
            NodeId(String("DestPubBool"), Int16(ns)), ua.QualifiedName("Bool"), ua.Variant(True, VariantType.Boolean)
        ),
        await dest_folder.add_variable_with_id(
            NodeId(String("DestPubArrayInt16"), Int16(ns)),
            ua.QualifiedName("ArrayInt16"),
            ua.Variant([1, 2, 3], VariantType.Int16),
        ),
    ]
    for n in dest_nodes:
        await n.set_writable()
    return dest_nodes


async def test_datasource_and_subscribed_dataset(
    server: Server, pubsub_dest_nodes: list[Node], pusbsub_src_nodes: list[Node]
):
    ps = await server.get_pubsub()
    pubid = Variant.from_python(UInt32(1))
    writer_group_id = UInt16(2)
    datasetwriter_id = UInt16(32)
    dataset = pubsub.DataSetMeta.Create(String("Simple"))
    dataset.add_scalar(String("Int32"), VariantType.Int32)
    dataset.add_scalar(String("String"), VariantType.String)
    dataset.add_scalar(String("Bool"), ObjectIds.Boolean)
    dataset.add_array(String("ArrayInt16"), ObjectIds.Int16)
    subscribed_ds = pubsub.SubScribedTargetVariables(
        server,
        [
            pubsub.FieldTargets.createTarget(dataset.get_field((await n.read_browse_name()).Name), n.nodeid)
            for n in pubsub_dest_nodes
        ],
    )
    variables = []
    for node in pusbsub_src_nodes:
        name = await node.read_display_name()
        variables.append(pubsub.TargetVariable(name.Text, node.nodeid))

    await ps.add_published_dataset(await pubsub.PublishedDataItems.Create(String("Simple"), server, variables))
    con = PubSubConnection.udp_uadp(
        "Publisher Connection1 UDP UADP",
        pubid,
        UdpSettings(Url="opc.udp://127.0.0.1:4841"),
        reader_groups=[
            pubsub.ReaderGroup.new(
                name="ReaderGroup1",
                enable=True,
                reader=[
                    pubsub.DataSetReader.new(
                        pubid,
                        writer_group_id,
                        datasetwriter_id,
                        dataset,
                        name="SimpleDataSetReader",
                        subscribed=subscribed_ds,
                        enabled=True,
                    )
                ],
            )
        ],
        writer_groups=[
            pubsub.WriterGroup.new_uadp(
                name=String("WriterGroup1"),
                writer_group_id=writer_group_id,
                publishing_interval=100,
                writer=[
                    pubsub.DataSetWriter.new_uadp(
                        name=String("Writer1"),
                        dataset_writer_id=datasetwriter_id,
                        dataset_name=String("Simple"),
                        datavalue=True,
                    )
                ],
            )
        ],
    )
    await ps.add_connection(con)
    async with ps:
        for i in range(20):
            await pusbsub_src_nodes[0].write_value(Int32(i))
            await pusbsub_src_nodes[1].write_value(str(i))
            await pusbsub_src_nodes[2].write_value(i % 2 == 0)
            await pusbsub_src_nodes[3].write_value([Int16(x) for x in range(i, i + 3)])
            await asyncio.sleep(0.200)
            for dest, src in zip(pubsub_dest_nodes, pusbsub_src_nodes):
                assert await dest.read_value() == await src.read_value()


async def test_dataset_writer_seq_no_starts_at_zero_and_wraps_at_uint16():
    """Test that DataSetWriter sequence numbers start at 0 and wrap at 2^16.

    Regression test for https://github.com/FreeOpcUa/opcua-asyncio/issues/1953
    Per OPC UA Part 14 §7.2.3, the SequenceNumber starts at 0, is incremented
    by exactly one per message, and rolls over from the largest possible value
    (65535 for UInt16) back to 0. This supersedes the range [1, 65535] chosen
    by the original fix for issue 1953.
    """
    writer = DataSetWriter.new_uadp(
        name=String("TestWriter"),
        dataset_writer_id=UInt16(1),
        dataset_name=String("Test"),
        datavalue=True,
    )

    dataset = DataSetMeta.Create(String("Test"))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("Val"), VariantType.Int32))
    pds = pubsub.PublishedDataSet.Create(String("Test"), dataset)
    source = pds.get_source()
    source.datasources["Test"] = {"Val": DataValue(Variant.from_python(Int32(42)))}

    # First message carries 0
    msg0 = await writer.generate_uadp_dataset(pds)
    assert msg0.Header.SequenceNo == UInt16(0)

    # Normal increments
    msg1 = await writer.generate_uadp_dataset(pds)
    assert msg1.Header.SequenceNo == UInt16(1)
    assert writer._seq_no == 2

    # Simulate reaching the maximum value and cross the rollover boundary
    writer._seq_no = 0xFFFE
    msg_max = await writer.generate_uadp_dataset(pds)
    assert msg_max.Header.SequenceNo == UInt16(0xFFFE)

    msg_last = await writer.generate_uadp_dataset(pds)
    assert msg_last.Header.SequenceNo == UInt16(0xFFFF)

    # Rollover from UInt16 max back to 0
    msg_wrapped = await writer.generate_uadp_dataset(pds)
    assert msg_wrapped.Header.SequenceNo == UInt16(0)
    assert writer._seq_no == 1


def test_writer_group_seq_no_starts_at_zero_and_wraps_at_uint16():
    """Test that the UADP GroupHeader sequence number starts at 0 and wraps at 2^16.

    Per OPC UA Part 14 §7.2.3 and §7.2.4.4.2, the GroupHeader SequenceNumber is a
    UInt16 that starts at 0 and rolls over from 65535 back to 0.
    """
    group = pubsub.WriterGroup.new_uadp(name=String("TestGroup"), writer_group_id=UInt16(1))
    msg_cfg = ua.UadpWriterGroupMessageDataType(
        NetworkMessageContentMask=(
            ua.UadpNetworkMessageContentMask.GroupHeader | ua.UadpNetworkMessageContentMask.SequenceNumber
        ),
    )
    sender = Mock()

    msg0, _, _ = group._init_msg(sender, msg_cfg, 1)
    assert msg0.GroupHeader.SequenceNo == UInt16(0)

    msg1, _, _ = group._init_msg(sender, msg_cfg, 1)
    assert msg1.GroupHeader.SequenceNo == UInt16(1)

    # Simulate reaching the maximum value and cross the rollover boundary
    group._sequence_number = 0xFFFF
    msg_max, _, _ = group._init_msg(sender, msg_cfg, 1)
    assert msg_max.GroupHeader.SequenceNo == UInt16(0xFFFF)

    msg_wrapped, _, _ = group._init_msg(sender, msg_cfg, 1)
    assert msg_wrapped.GroupHeader.SequenceNo == UInt16(0)
    assert group._sequence_number == 1


def _delta_test_dataset(name: str, fields: list[tuple[str, int]]) -> pubsub.PublishedDataSet:
    dataset = DataSetMeta.Create(String(name))
    for field_name, value in fields:
        dataset.add_field(pubsub.DataSetField.CreateScalar(String(field_name), VariantType.Int32))
    pds = pubsub.PublishedDataSet.Create(String(name), dataset)
    pds.get_source().datasources[name] = {
        field_name: DataValue(Variant.from_python(Int32(value))) for field_name, value in fields
    }
    return pds


async def test_uadp_delta_frames_follow_key_frame_count() -> None:
    """With KeyFrameCount > 1 the writer must send key frames every KeyFrameCount
    messages, delta frames with only the changed fields in between and keep-alives
    when nothing changed (Part 14 §7.2.4.5.5/§7.2.4.5.6, Table 163)."""
    writer = DataSetWriter.new_uadp(
        name=String("Delta writer"),
        dataset_writer_id=UInt16(1),
        dataset_name=String("Delta"),
        datavalue=True,
        key_frame_count=3,
    )
    pds = _delta_test_dataset("Delta", [("A", 1), ("B", 2)])
    source = pds.get_source().datasources["Delta"]

    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetDataValue)

    source["A"] = DataValue(Variant.from_python(Int32(11)))
    msg = await writer.generate_uadp_dataset(pds)
    assert isinstance(msg, UadpDataSetDeltaDataValue)
    assert [d.No for d in msg.Data] == [UInt16(0)]
    assert msg.Data[0].Value.Value.Value == Int32(11)

    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetKeepAlive)

    source["B"] = DataValue(Variant.from_python(Int32(22)))
    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetDataValue)

    source["A"] = DataValue(Variant.from_python(Int32(12)))
    msg = await writer.generate_uadp_dataset(pds)
    assert isinstance(msg, UadpDataSetDeltaDataValue)
    assert [d.No for d in msg.Data] == [UInt16(0)]

    # Both fields changing makes the delta larger than the key frame, so the
    # publisher must fall back to a key frame (Part 14 7.2.4.5.6).
    source["A"] = DataValue(Variant.from_python(Int32(13)))
    source["B"] = DataValue(Variant.from_python(Int32(24)))
    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetDataValue)


async def test_uadp_delta_falls_back_to_key_frame_when_not_smaller() -> None:
    """Part 14 §7.2.4.5.6: the publisher shall send a key frame if the delta frame
    is larger than the key frame; with a single field the index makes deltas larger."""
    writer = DataSetWriter.new_uadp(
        name=String("Fallback writer"),
        dataset_writer_id=UInt16(1),
        dataset_name=String("Fallback"),
        datavalue=True,
        key_frame_count=2,
    )
    pds = _delta_test_dataset("Fallback", [("A", 1)])
    source = pds.get_source().datasources["Fallback"]

    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetDataValue)
    source["A"] = DataValue(Variant.from_python(Int32(11)))
    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetDataValue)


async def test_uadp_raw_dataset_writer_still_sends_key_frames() -> None:
    """RawData-encoded delta frames are not supported, so RawData writers must
    keep sending key frames regardless of KeyFrameCount."""
    writer = DataSetWriter.new_uadp(
        name=String("Raw writer"),
        dataset_writer_id=UInt16(1),
        dataset_name=String("Raw"),
        raw=True,
        key_frame_count=3,
    )
    pds = _delta_test_dataset("Raw", [("A", 1)])
    source = pds.get_source().datasources["Raw"]

    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetRaw)
    source["A"] = DataValue(Variant.from_python(Int32(11)))
    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetRaw)


async def test_uadp_variant_delta_detects_variant_type_change() -> None:
    writer = DataSetWriter.new_uadp(
        name=String("Variant type writer"),
        dataset_writer_id=UInt16(1),
        dataset_name=String("Variant type"),
        key_frame_count=2,
    )
    pds = _delta_test_dataset("Variant type", [("A", 2), ("B", 3), ("C", 4)])
    source = pds.get_source().datasources["Variant type"]

    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetVariant)
    source["A"] = DataValue(Variant(Int64(2), VariantType.Int64))
    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetDeltaVariant)


async def test_uadp_variant_delta_detects_header_status_change() -> None:
    writer = DataSetWriter.new_uadp(
        name=String("Variant status writer"),
        dataset_writer_id=UInt16(1),
        dataset_name=String("Variant status"),
        message_status=True,
        key_frame_count=2,
    )
    pds = _delta_test_dataset("Variant status", [("A", 2), ("B", 3), ("C", 4)])
    source = pds.get_source().datasources["Variant status"]

    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetVariant)
    source["A"] = DataValue(Variant.from_python(Int32(2)), StatusCode(UInt32(StatusCodes.BadSensorFailure)))
    msg = await writer.generate_uadp_dataset(pds)
    assert not isinstance(msg, UadpDataSetKeepAlive)


async def test_uadp_datavalue_delta_detects_status_change() -> None:
    writer = DataSetWriter.new_uadp(
        name=String("DataValue status writer"),
        dataset_writer_id=UInt16(1),
        dataset_name=String("DataValue status"),
        datavalue=True,
        key_frame_count=2,
    )
    pds = _delta_test_dataset("DataValue status", [("A", 2), ("B", 3), ("C", 4)])
    source = pds.get_source().datasources["DataValue status"]

    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetDataValue)
    source["A"] = DataValue(Variant.from_python(Int32(2)), StatusCode(UInt32(StatusCodes.BadSensorFailure)))
    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetDeltaDataValue)


async def test_uadp_datavalue_delta_respects_field_content_mask() -> None:
    writer = DataSetWriter.new_uadp(
        name=String("Masked status writer"),
        dataset_writer_id=UInt16(1),
        dataset_name=String("Masked status"),
        datavalue=True,
        key_frame_count=2,
    )
    writer._cfg.DataSetFieldContentMask = ua.DataSetFieldContentMask.SourceTimestamp
    pds = _delta_test_dataset("Masked status", [("A", 2), ("B", 3), ("C", 4)])
    source = pds.get_source().datasources["Masked status"]

    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetDataValue)
    source["A"] = DataValue(
        Variant.from_python(Int32(2)),
        StatusCode(UInt32(StatusCodes.BadSensorFailure)),
        SourceTimestamp=DateTime.now(UTC),
    )
    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetDeltaDataValue)


async def test_uadp_delta_mutable_array_change() -> None:
    writer = DataSetWriter.new_uadp(
        name=String("Array writer"),
        dataset_writer_id=UInt16(1),
        dataset_name=String("Array"),
        key_frame_count=2,
    )
    dataset = DataSetMeta.Create(String("Array"))
    dataset.add_field(pubsub.DataSetField.CreateArray(String("A"), VariantType.Int32))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("B"), VariantType.Int32))
    pds = pubsub.PublishedDataSet.Create(String("Array"), dataset)
    values = [Int32(1), Int32(2)]
    pds.get_source().datasources["Array"] = {
        String("A"): DataValue(Variant(values, VariantType.Int32, is_array=True)),
        String("B"): DataValue(Variant.from_python(Int32(3))),
    }

    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetVariant)
    values[0] = Int32(9)
    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetDeltaVariant)


async def test_uadp_delta_field_change_resets_baseline() -> None:
    writer = DataSetWriter.new_uadp(
        name=String("Metadata writer"),
        dataset_writer_id=UInt16(1),
        dataset_name=String("Metadata"),
        key_frame_count=5,
    )
    pds = _delta_test_dataset("Metadata", [("A", 1), ("B", 2)])

    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetVariant)
    pds.dataset.add_field(pubsub.DataSetField.CreateScalar(String("C"), VariantType.Int32))
    pds.get_source().datasources["Metadata"]["C"] = DataValue(Variant.from_python(Int32(3)))
    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetVariant)


async def test_uadp_delta_timestamp_change_respects_message_timestamp() -> None:
    writer = DataSetWriter.new_uadp(
        name=String("Timestamp writer"),
        dataset_writer_id=UInt16(1),
        dataset_name=String("Timestamp"),
        datavalue=True,
        message_timestamp=True,
        key_frame_count=5,
    )
    pds = _delta_test_dataset("Timestamp", [("A", 1), ("B", 2), ("C", 3)])

    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetDataValue)
    source = pds.get_source().datasources["Timestamp"]
    old = source["A"]
    source["A"] = DataValue(old.Value, old.StatusCode, ServerTimestamp=DateTime.now(UTC))
    msg = await writer.generate_uadp_dataset(pds)
    assert not isinstance(msg, UadpDataSetKeepAlive)


async def test_uadp_delta_keepalive_preserves_baseline() -> None:
    writer = DataSetWriter.new_uadp(
        name=String("Keepalive baseline writer"),
        dataset_writer_id=UInt16(1),
        dataset_name=String("Keepalive baseline"),
        key_frame_count=5,
    )
    pds = _delta_test_dataset("Keepalive baseline", [("A", 1), ("B", 2), ("C", 3)])

    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetVariant)
    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetKeepAlive)
    pds.get_source().datasources["Keepalive baseline"]["A"] = DataValue(Variant.from_python(Int32(10)))
    assert isinstance(await writer.generate_uadp_dataset(pds), UadpDataSetDeltaVariant)


async def test_uadp_keepalive_carries_next_expected_sequence_number() -> None:
    """Part 14 7.2.4.5.8: the sequence number of a keep-alive provides the next
    expected sequence number for the DataSetWriter, so a keep-alive must not
    consume one; the following data frame continues with that same number."""
    writer = DataSetWriter.new_uadp(
        name=String("Keepalive seq writer"),
        dataset_writer_id=UInt16(1),
        dataset_name=String("Keepalive seq"),
        datavalue=True,
        key_frame_count=5,
    )
    pds = _delta_test_dataset("Keepalive seq", [("A", 1), ("B", 2)])
    source = pds.get_source().datasources["Keepalive seq"]

    key_frame = await writer.generate_uadp_dataset(pds)
    assert isinstance(key_frame, UadpDataSetDataValue)
    assert key_frame.Header.SequenceNo == UInt16(0)

    assert writer._last_uadp_message_time is not None
    writer._last_uadp_message_time -= 5.0
    keep_alive = await writer.generate_uadp_dataset(pds, keep_alive_time=1000)
    assert isinstance(keep_alive, UadpDataSetKeepAlive)
    assert keep_alive.Header.SequenceNo == UInt16(1)

    source["A"] = DataValue(Variant.from_python(Int32(2)))
    delta = await writer.generate_uadp_dataset(pds, keep_alive_time=1000)
    assert isinstance(delta, UadpDataSetDeltaDataValue)
    assert delta.Header.SequenceNo == UInt16(1)
    assert writer._seq_no == 2


async def test_uadp_keepalive_sent_after_keep_alive_time() -> None:
    """Part 14 6.2.6.3: a keep-alive is sent when no DataSetMessage was sent
    within KeepAliveTime, not on every idle publish cycle."""
    writer = DataSetWriter.new_uadp(
        name=String("Keepalive time writer"),
        dataset_writer_id=UInt16(1),
        dataset_name=String("Keepalive time"),
        datavalue=True,
        key_frame_count=5,
    )
    pds = _delta_test_dataset("Keepalive time", [("A", 1)])

    assert isinstance(await writer.generate_uadp_dataset(pds, keep_alive_time=1000), UadpDataSetDataValue)
    assert await writer.generate_uadp_dataset(pds, keep_alive_time=1000) is None
    assert await writer.generate_uadp_dataset(pds, keep_alive_time=1000) is None

    assert writer._last_uadp_message_time is not None
    writer._last_uadp_message_time -= 5.0
    assert isinstance(await writer.generate_uadp_dataset(pds, keep_alive_time=1000), UadpDataSetKeepAlive)


async def test_uadp_group_skips_network_message_when_nothing_to_send() -> None:
    """A WriterGroup must not send an empty NetworkMessage and must not consume
    its GroupHeader sequence number for a cycle in which no writer produced a
    DataSetMessage."""
    writer = DataSetWriter.new_uadp(
        name=String("Idle writer"),
        dataset_writer_id=UInt16(1),
        dataset_name=String("Idle"),
        datavalue=True,
        key_frame_count=5,
    )
    pds = _delta_test_dataset("Idle", [("A", 1)])
    group = WriterGroup.new_uadp(name=String("Idle group"), writer_group_id=UInt16(1), writer=[writer])
    sender = Mock()
    sender.get_publisher_id.return_value = UInt16(7)
    ps = Mock()
    ps.get_published_dataset.return_value = pds

    await group._generate_uadp(sender, ps)
    assert sender.send_uadp.call_count == 1
    sent = sender.send_uadp.call_args[0][0]
    assert len(sent) == 1
    assert len(sent[0].Payload) == 1
    assert group._sequence_number == 1

    await group._generate_uadp(sender, ps)
    assert sender.send_uadp.call_count == 2
    assert sender.send_uadp.call_args[0][0] == []
    assert group._sequence_number == 1


async def test_uadp_delta_variant_wire_format() -> None:
    """Hand-built wire vector for the delta frame encoding (Part 14 Table 164):
    FieldCount, then FieldIndex/FieldValue pairs with the key frame field encoding."""
    msg = UadpDataSetDeltaVariant(
        Header=UadpDataSetMessageHeader(),
        Data=[DeltaVariant(No=UInt16(1), Value=Variant(7, VariantType.Int32))],
    )
    # DataSetFlags1 = VALID | FLAGS2, DataSetFlags2 = DeltaFrame, FieldCount = 1,
    # FieldIndex = 1, then the Variant encoding of Int32 7.
    expected = bytes([0x81, 0x01, 0x01, 0x00, 0x01, 0x00, 0x06, 0x07, 0x00, 0x00, 0x00])
    assert msg.message_to_binary() == expected
    decoded = UadpDataSetDeltaVariant.message_from_binary(
        UadpDataSetMessageHeader(), Buffer(expected[2:]), len(expected) - 2
    )
    assert decoded.Data[0].No == UInt16(1)
    assert decoded.Data[0].Value.Value == 7


async def test_uadp_delta_frame_end_to_end() -> None:
    """A delta frame produced by the writer must survive the UADP wire format and
    be applied onto the reader's field metadata."""

    class Recorder:
        values: ClassVar[list[pubsub.DataSetValue]] = []

        async def on_dataset_received(self, meta, fields):
            Recorder.values = fields

        async def on_state_change(self, meta, state):
            pass

    writer = DataSetWriter.new_uadp(
        name=String("E2E delta writer"),
        dataset_writer_id=UInt16(1),
        dataset_name=String("E2E"),
        datavalue=True,
        key_frame_count=5,
    )
    pds = _delta_test_dataset("E2E", [("A", 1), ("B", 2)])
    source = pds.get_source().datasources["E2E"]
    reader = DataSetReader.new(
        publisherId=Variant.from_python(UInt16(1)),
        writer_group_id=UInt16(1),
        dataset_writer_id=UInt16(1),
        meta=pds.dataset,
        subscribed=Recorder(),
        enabled=True,
    )

    key = await writer.generate_uadp_dataset(pds)
    net_msg = UadpNetworkMessage(Payload=[key])
    parsed = UadpNetworkMessage.from_binary(Buffer(net_msg.to_binary()))
    assert isinstance(parsed.Payload, list)
    await reader.handle_dataset(parsed.Payload[0])
    assert Recorder.values[0].Value.Value.Value == Int32(1)
    assert Recorder.values[1].Value.Value.Value == Int32(2)

    source["A"] = DataValue(Variant.from_python(Int32(11)))
    delta = await writer.generate_uadp_dataset(pds)
    assert isinstance(delta, UadpDataSetDeltaDataValue)
    net_msg = UadpNetworkMessage(Payload=[delta])
    parsed = UadpNetworkMessage.from_binary(Buffer(net_msg.to_binary()))
    assert isinstance(parsed.Payload, list)
    await reader.handle_dataset(parsed.Payload[0])
    assert Recorder.values[0].Value.Value.Value == Int32(11)


async def test_load_save_ua_binary_publisher(server: Server, tmpdir_factory):
    ps = await server.get_pubsub()
    in_file = "tests/check_publisher_configuration.bin"
    out_file = tmpdir_factory.mktemp("pubsub") / "check_publisher_configuration.bin"
    await ps.load_binary_file(in_file)
    assert len(ps._con) == 1
    con = ps.get_connection(String("UADP Connection 1"))
    assert con is not None
    assert len(con._writer_groups) == 1
    wgr = con.get_writer_group(String("Demo WriterGroup"))
    assert wgr is not None
    assert len(wgr._writer) == 1
    dsw = wgr.get_writer("Demo DataSetWriter")
    assert dsw is not None
    await ps.save_binary_file(out_file)

    ps = pubsub.PubSub(None, server)
    in_file = "tests/check_publisher_configuration.bin"
    out_file = tmpdir_factory.mktemp("pubsub") / "check_publisher_configuration.bin"
    await ps.load_binary_file(in_file)
    assert len(ps._con) == 1
    con = ps.get_connection(String("UADP Connection 1"))
    assert con is not None
    assert len(con._writer_groups) == 1
    wgr = con.get_writer_group(String("Demo WriterGroup"))
    assert wgr is not None
    assert len(wgr._writer) == 1
    dsw = wgr.get_writer("Demo DataSetWriter")
    assert dsw is not None


def test_udp_settings_key_value_roundtrip():
    """Test that get_key_value/set_key_value round-trip preserves all settings.

    Regression test for https://github.com/FreeOpcUa/opcua-asyncio/issues/1945
    where 'Loopback' (capital L) in get_key_value did not match 'loopback'
    (lowercase l) in set_key_value, causing the value to be silently lost.
    """
    original = UdpSettings(Addr=("239.0.0.1", 4840), Loopback=False, Reuse=False, TTL=5)
    kvs = original.get_key_value()

    restored = UdpSettings(Addr=("239.0.0.1", 4840))
    restored.set_key_value(kvs)

    assert restored.Loopback == original.Loopback
    assert restored.Reuse == original.Reuse
    assert restored.TTL == original.TTL


def test_udp_settings_key_names_consistent():
    """Test that key names in get_key_value match the keys expected by set_key_value."""
    settings = UdpSettings(Addr=("239.0.0.1", 4840), TTL=10)
    kvs = settings.get_key_value()
    key_names = [kv.Key.Name for kv in kvs]
    assert "loopback" in key_names
    assert "reuse" in key_names
    assert "ttl" in key_names


def test_discovery_probe_wire_format() -> None:
    # Part 14 Table 154: ExtendedFlags2 bits 2-4 = 001 selects a Discovery
    # Probe; §7.2.4.6.12.3 Table 178: payload is a single ProbeType byte.
    msg = UadpNetworkMessage.from_binary(Buffer(bytes([0x81, 0x80, 0x04, 0x02])))
    assert msg.Payload == UadpDiscoveryProbe(ProbeType=Byte(2))


def test_discovery_probe_roundtrip() -> None:
    msg = UadpNetworkMessage(Payload=UadpDiscoveryProbe(ProbeType=Byte(2)))
    assert UadpNetworkMessage.from_binary(Buffer(msg.to_binary())).Payload == msg.Payload


def test_discovery_announcement_wire_format() -> None:
    # Part 14 Table 154: ExtendedFlags2 bits 2-4 = 010 selects a Discovery
    # Announcement; §7.2.4.6.3 Table 168: payload is AnnouncementType + SequenceNumber.
    msg = UadpNetworkMessage.from_binary(Buffer(bytes([0x81, 0x80, 0x08, 0x03, 0x2A, 0x00])))
    assert msg.Payload == UadpDiscoveryAnnouncement(AnnouncementType=Byte(3), SequenceNumber=UInt16(42))


def test_discovery_announcement_roundtrip() -> None:
    msg = UadpNetworkMessage(Payload=UadpDiscoveryAnnouncement(AnnouncementType=Byte(1), SequenceNumber=UInt16(7)))
    assert UadpNetworkMessage.from_binary(Buffer(msg.to_binary())).Payload == msg.Payload


def test_reserved_network_message_type_is_rejected() -> None:
    # Part 14 Table 154: ExtendedFlags2 bits 2-4 = 011 and 1xx are reserved.
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(bytes([0x81, 0x80, 0x0C])))


def test_security_header_is_rejected() -> None:
    # Part 14 Table 154: ExtendedFlags1 bit 4 enables a SecurityHeader,
    # which asyncua does not support; the message must be skipped.
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(bytes([0x81, 0x10, 0x00])))


def test_action_header_is_rejected() -> None:
    # Part 14 Table 154: ExtendedFlags2 bit 5 enables an ActionHeader,
    # which asyncua does not support; the message must be skipped.
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(bytes([0x81, 0x80, 0x20])))


def test_reserved_extended_flags_2_bits_are_rejected() -> None:
    # Part 14 Table 154: ExtendedFlags2 bits 6-7 are reserved.
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(bytes([0x81, 0x80, 0xC0])))


def test_promoted_fields_are_rejected() -> None:
    # PromotedFields encoding depends on the promoted field structure and is
    # not supported; the message must be skipped instead of misparsed.
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(bytes([0x81, 0x80, 0x02])))


def test_reserved_field_encoding_is_rejected() -> None:
    # Part 14 Table 162: DataSetFlags1 bits 1-2 = 11 (RawData and DataValue
    # set at the same time) is a reserved field encoding.
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(bytes([0x01, 0x06])))


def test_reserved_dataset_flags_2_bits_are_rejected() -> None:
    # Part 14 Table 163: DataSetFlags2 bits 6-7 are reserved.
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(bytes([0x01, 0x80, 0xC0])))


def test_event_dataset_message_is_skipped() -> None:
    # Part 14 Table 163: DataSetFlags2 bits 0-3 = 0010 selects an Event
    # DataSetMessage, which asyncua does not support; it must be skipped
    # (keeping a placeholder slot) instead of being parsed as a key frame.
    msg = UadpNetworkMessage.from_binary(Buffer(bytes([0x01, 0x80, 0x02, 0x00, 0x00])))
    payload = msg.Payload
    assert isinstance(payload, list)
    assert len(payload) == 1
    assert isinstance(payload[0], UadpDataSetSkipped)


def test_skipped_event_keeps_dataset_writer_id_positions() -> None:
    # Review regression (Part 14 Table 154/161): the payload header carries one
    # DataSetWriterId and one size per DataSetMessage, positionally. Skipping an
    # Event must consume its bytes and keep its slot, otherwise the following
    # DataSetMessage is read from the wrong offset.
    event = bytes([0x81, 0x02, 0x00, 0x01, 0xFF])
    key_frame = UadpDataSetVariant(
        Header=UadpDataSetMessageHeader(), Data=[Variant.from_python(42)]
    ).message_to_binary()
    payload_header = bytes([0x41, 0x02, 0x00, 0x05, 0x00, 0x06])
    for event_first in (True, False):
        messages = [event, key_frame] if event_first else [key_frame, event]
        sizes = b"".join(Primitives.UInt16.pack(len(m)) for m in messages)
        msg = UadpNetworkMessage.from_binary(Buffer(payload_header + sizes + b"".join(messages)))
        payload = msg.Payload
        assert isinstance(payload, list)
        assert len(payload) == 2
        skipped = payload[0] if event_first else payload[1]
        decoded = payload[1] if event_first else payload[0]
        assert isinstance(skipped, UadpDataSetSkipped)
        assert isinstance(decoded, UadpDataSetVariant)
        assert decoded.Data == [Variant.from_python(42)]


def test_dataset_message_size_smaller_than_header_is_rejected() -> None:
    # A wire-supplied size smaller than the parsed header would make the decoder
    # read or skip a negative byte count; reject the message instead.
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(
            Buffer(bytes([0x41, 0x02, 0x00, 0x05, 0x00, 0x06, 0x00, 0x00, 0x06, 0x00, 0x01]))
        )


def test_action_dataset_message_is_rejected() -> None:
    # Part 14 Table 163: DataSetFlags2 bits 0-3 = 0101/0110 select Action
    # messages, which are reserved for this parser.
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(bytes([0x01, 0x80, 0x05])))
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(bytes([0x01, 0x80, 0x06])))


def test_raw_delta_frame_is_rejected() -> None:
    # RawData-encoded DeltaFrames are not supported; decoding must raise a
    # clear UaError instead of NotImplementedError or a misparse.
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(bytes([0x01, 0x82, 0x01])))


async def test_reader_group_skips_non_dataset_payloads() -> None:
    group = ReaderGroup.new()
    await group.handle_msg(UadpNetworkMessage(Payload=UadpDiscoveryProbe(ProbeType=Byte(1))))
    await group.handle_msg(UadpNetworkMessage(Payload=UadpChunk()))


async def test_reader_group_rejects_inconsistent_payload_header() -> None:
    group = ReaderGroup.new()
    msg = UadpNetworkMessage(DataSetPayloadHeader=[UInt16(1)], Payload=[])
    await group.handle_msg(msg)


class _FieldRecorder:
    def __init__(self) -> None:
        self.fields: list[pubsub.DataSetValue] = []

    async def on_dataset_received(self, meta: DataSetMeta, fields: list[pubsub.DataSetValue]) -> None:
        self.fields.extend(fields)

    async def on_state_change(self, meta: DataSetMeta, state: ua.PubSubState) -> None:
        pass


async def test_reader_group_delivers_data_around_skipped_event() -> None:
    # Review regression: a skipped Event DataSetMessage must not drop the whole
    # NetworkMessage; the placeholder keeps the DataSetWriterId positions so the
    # following DataSetMessage still reaches its reader, and the placeholder
    # itself must not be handed to wildcard readers.
    specific = _FieldRecorder()
    wildcard = _FieldRecorder()
    dataset = DataSetMeta.Create(String("SkippedEvent"))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("Val"), VariantType.Int32))
    group = ReaderGroup.new(
        reader=[
            DataSetReader.new(
                publisherId=Variant.from_python(UInt16(1)),
                writer_group_id=UInt16(0),
                dataset_writer_id=UInt16(6),
                meta=dataset,
                enabled=True,
                subscribed=specific,
            ),
            DataSetReader.new(
                publisherId=Variant.from_python(UInt16(1)),
                writer_group_id=UInt16(0),
                dataset_writer_id=UInt16(0),
                meta=dataset,
                enabled=True,
                subscribed=wildcard,
            ),
        ]
    )
    key_frame = UadpDataSetVariant(Header=UadpDataSetMessageHeader(), Data=[Variant.from_python(42)])
    msg = UadpNetworkMessage(
        Header=UadpHeader(PublisherId=UInt16(1)),
        DataSetPayloadHeader=[UInt16(5), UInt16(6)],
        Payload=[UadpDataSetSkipped(), key_frame],
    )
    await group.handle_msg(msg)
    assert len(specific.fields) == 1
    assert specific.fields[0].Name == String("Val")
    variant = specific.fields[0].Value.Value
    assert isinstance(variant, Variant)
    assert variant.Value == 42
    assert len(wildcard.fields) == 1


async def test_reader_delta_field_index_out_of_range() -> None:
    dataset = DataSetMeta.Create(String("Test"))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("Val"), VariantType.Int32))
    reader = DataSetReader.new(
        publisherId=Variant.from_python(UInt16(1)),
        writer_group_id=UInt16(1),
        dataset_writer_id=UInt16(1),
        meta=dataset,
    )
    ds = UadpDataSetDeltaVariant(Data=[DeltaVariant(No=UInt16(5), Value=Variant.from_python(1))])
    with pytest.raises(UaError):
        await reader.handle_dataset(ds)


def test_udp_settings_take_the_address_from_the_url() -> None:
    settings = UdpSettings(Url="opc.udp://239.0.0.1:4841")
    assert settings.Addr == ("239.0.0.1", 4841)
    assert settings.Adapter == (None, 4841)


@pytest.mark.parametrize("url", [None, "opc.udp://:4840"])
def test_udp_settings_need_a_host(url: str | None) -> None:
    with pytest.raises(ua.UaError):
        UdpSettings(Url=url)


def test_udp_settings_without_address_cannot_send() -> None:
    settings = UdpSettings(Addr=("239.0.0.1", 4840))
    settings.Addr = None
    with pytest.raises(ua.UaError):
        settings.get_address()


def _local_ipv4() -> str | None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 1))
            return probe.getsockname()[0]
        except OSError:
            return None


def _free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_udp_socket_sets_the_send_interface_for_multicast() -> None:
    """Part 14 7.3.2.2: the configured NetworkInterface selects the outgoing interface."""
    interface = _local_ipv4()
    if interface is None:
        pytest.skip("no usable IPv4 interface")
    port = _free_udp_port()
    settings = UdpSettings(Addr=("224.0.0.100", port), Adapter=(interface, port))
    sock, _, _ = settings.create_socket()
    try:
        value = sock.getsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF)
        if isinstance(value, int):
            value = struct.pack("<I", value & 0xFFFFFFFF)
        assert value == socket.inet_aton(interface)
    finally:
        sock.close()


def test_udp_multicast_end_to_end_on_the_configured_interface() -> None:
    """A socket joined and sending on the configured interface receives its own multicast."""
    interface = _local_ipv4()
    if interface is None:
        pytest.skip("no usable IPv4 interface")
    port = _free_udp_port()
    settings = UdpSettings(Addr=("224.0.0.101", port), Adapter=(interface, port))
    try:
        sock, _, _ = settings.create_socket()
    except (UaError, OSError) as exc:
        pytest.skip(f"cannot join a multicast group on {interface} here: {exc}")
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(interface))
        tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        tx.sendto(b"ping", ("224.0.0.101", port))
        deadline = time.monotonic() + 2.0
        with selectors.DefaultSelector() as selector:
            selector.register(sock, selectors.EVENT_READ)
            while time.monotonic() < deadline:
                if selector.select(deadline - time.monotonic()):
                    assert sock.recvfrom(1024)[0] == b"ping"
                    return
        pytest.fail("no multicast datagram was received on the configured interface")
    finally:
        tx.close()
        sock.close()


def test_udp_socket_enables_broadcast_for_broadcast_addresses() -> None:
    """Part 14 7.3.2.2 covers broadcast; sending there requires SO_BROADCAST."""
    settings = UdpSettings(Addr=("255.255.255.255", _free_udp_port()))
    sock, _, _ = settings.create_socket()
    try:
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST) == 1
    finally:
        sock.close()


@pytest.mark.parametrize("destination", ["224.0.0.100", "127.0.0.1"])
def test_udp_socket_reports_an_unusable_interface_clearly(destination: str) -> None:
    port = _free_udp_port()
    settings = UdpSettings(Addr=(destination, port), Adapter=("192.0.2.1", port))
    with pytest.raises(UaError, match=r"192\.0\.2\.1"):
        settings.create_socket()


def test_udp_socket_rejects_a_non_ip_interface() -> None:
    settings = UdpSettings(Addr=("224.0.0.100", _free_udp_port()), Adapter=("Ethernet", 4841))
    with pytest.raises(UaError, match="Ethernet"):
        settings.create_socket()


def test_udp_socket_reports_an_unresolvable_host_clearly() -> None:
    settings = UdpSettings(Addr=("no-such-host.invalid", 4841))
    with pytest.raises(UaError, match=r"no-such-host\.invalid"):
        settings.create_socket()


def test_udp_settings_network_interface_roundtrip() -> None:
    settings = UdpSettings(Addr=("224.0.0.1", 4840), Adapter=("192.168.1.10", 4840))
    address = settings.get_address()
    assert address.NetworkInterface == "192.168.1.10"
    assert str(address.Url) == "opc.udp://224.0.0.1:4840"
    from_cfg = UdpSettings.from_cfg(
        ua.PubSubConnectionDataType(
            Address=ua.NetworkAddressUrlDataType(NetworkInterface="192.168.1.10", Url="opc.udp://224.0.0.1:4840")
        )
    )
    assert from_cfg.Adapter == ("192.168.1.10", 4840)
    empty = UdpSettings(Url="opc.udp://224.0.0.1:4840", Adapter=("", 4840))
    assert empty.Adapter == (None, 4840)


async def test_raw_dataset_status_is_status_code():
    """Raw (fixed-layout) datasets must expose a StatusCode object, not a raw int.

    Regression test for https://github.com/FreeOpcUa/opcua-asyncio/issues/1960
    where `_datavalues_from_raw` passed the UInt16 header status straight into
    `DataValue`, so `DataValue.StatusCode.is_good()` raised AttributeError.
    """
    dataset = DataSetMeta.Create(String("Raw"))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("Val"), VariantType.Int32))
    reader = DataSetReader.new(
        publisherId=Variant.from_python(UInt16(1)),
        writer_group_id=UInt16(1),
        dataset_writer_id=UInt16(1),
        meta=dataset,
    )
    header = UadpDataSetMessageHeader(Status=UInt16(0))
    raw = UadpDataSetRaw(header, struct.pack("<i", 42))
    values = reader._datavalues_from_raw(raw, header)
    assert isinstance(values[0].StatusCode, StatusCode)
    assert values[0].StatusCode.is_good()


async def test_raw_dataset_values_keep_the_field_type() -> None:
    dataset = DataSetMeta.Create(String("Raw"))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("Byte"), VariantType.Byte))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("UInt16"), VariantType.UInt16))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("Float"), VariantType.Float))
    reader = DataSetReader.new(
        publisherId=Variant.from_python(UInt16(1)),
        writer_group_id=UInt16(1),
        dataset_writer_id=UInt16(1),
        meta=dataset,
    )
    header = UadpDataSetMessageHeader(Status=UInt16(0))
    raw = UadpDataSetRaw(header, struct.pack("<BHf", 7, 513, 1.5))
    values = reader._datavalues_from_raw(raw, header)
    assert [v.Value.Value for v in values] == [7, 513, 1.5]
    assert [v.Value.VariantType for v in values] == [VariantType.Byte, VariantType.UInt16, VariantType.Float]


def test_dataset_add_array_declares_a_one_dimensional_field() -> None:
    dataset = DataSetMeta.Create(String("Arrays"))

    dataset.add_array(String("ArrayInt16"), ObjectIds.Int16)

    assert dataset.get_config().Fields[0].ValueRank == 1


class _FieldCapture:
    def __init__(self) -> None:
        self.fields: list[pubsub.DataSetValue] = []

    async def on_dataset_received(self, meta: pubsub.DataSetMeta, fields: list[pubsub.DataSetValue]) -> None:
        self.fields = fields

    async def on_state_change(self, meta: pubsub.DataSetMeta, state: ua.PubSubState) -> None:
        pass


async def test_variant_encoding_carries_field_status() -> None:
    dataset = DataSetMeta.Create(String("Field statuses"))
    dataset.add_scalar(String("Good"), VariantType.Int32)
    dataset.add_scalar(String("Uncertain"), VariantType.Int64)
    dataset.add_scalar(String("Bad"), VariantType.Int32)
    pds = pubsub.PublishedDataSet.Create(String("Field statuses"), dataset)
    pds.get_source().datasources["Field statuses"] = {
        "Good": DataValue(Variant.from_python(Int32(42))),
        "Uncertain": DataValue(
            Variant.from_python(Int64(7)), StatusCode(UInt32(StatusCodes.UncertainSensorNotAccurate))
        ),
        "Bad": DataValue(None, StatusCode(UInt32(StatusCodes.BadNodeIdUnknown))),
    }
    writer = DataSetWriter.new_uadp(String("Status writer"), String("Field statuses"), UInt16(1))

    msg = await writer.generate_uadp_dataset(pds)

    assert isinstance(msg, UadpDataSetVariant)
    good, uncertain, bad = msg.Data
    assert good.VariantType == VariantType.Int32
    assert good.Value == 42
    # Table 34 note (b): an uncertain field is encoded as a DataValue inside the Variant.
    assert uncertain.VariantType == VariantType.DataValue
    assert isinstance(uncertain.Value, DataValue)
    assert uncertain.Value.Value.Value == 7
    assert uncertain.Value.StatusCode is not None
    assert uncertain.Value.StatusCode.value == StatusCodes.UncertainSensorNotAccurate
    # Table 34 note (c): a bad field transfers its StatusCode instead of the value.
    assert bad.VariantType == VariantType.StatusCode
    assert bad.Value.value == StatusCodes.BadNodeIdUnknown
    # Table 34: with the Variant representation the header status stays Good.
    assert msg.Header.Status == UInt16(0)
    # The payload matches hand-built Variant bytes (Part 6 encoding, Table 162).
    expected_variants = bytes.fromhex("062a0000001703080700000000000000000093401300003480")
    assert msg.message_to_binary() == (
        msg.Header.to_binary(MessageDataSetFlags(0)) + Primitives.UInt16.pack(3) + expected_variants
    )


async def test_variant_field_status_wire_decoding() -> None:
    dataset = DataSetMeta.Create(String("Wire statuses"))
    dataset.add_scalar(String("Good"), VariantType.Int32)
    dataset.add_scalar(String("Uncertain"), VariantType.Int64)
    dataset.add_scalar(String("Bad"), VariantType.Int32)
    capture = _FieldCapture()
    reader = DataSetReader.new(
        publisherId=Variant.from_python(UInt16(1)),
        writer_group_id=UInt16(1),
        dataset_writer_id=UInt16(1),
        meta=dataset,
        subscribed=capture,
    )
    # Hand-built per the Part 6 Variant encoding and Part 14 Table 162:
    # Int32 42 | DataValue{Int64 7, UncertainSensorNotAccurate} | StatusCode BadNodeIdUnknown
    variants = bytes.fromhex("062a0000001703080700000000000000000093401300003480")
    payload = Primitives.UInt16.pack(3) + variants
    header = UadpDataSetMessageHeader(Valid=True)
    ds = UadpDataSetVariant.message_from_binary(header, Buffer(payload), len(payload))

    await reader.handle_dataset(ds)

    assert len(capture.fields) == 3
    good, uncertain, bad = (field.Value for field in capture.fields)
    assert good.Value.Value == 42
    assert good.StatusCode.is_good()
    assert uncertain.Value.Value == 7
    assert uncertain.StatusCode.value == StatusCodes.UncertainSensorNotAccurate
    assert bad.Value.VariantType == VariantType.Null
    assert bad.StatusCode.value == StatusCodes.BadNodeIdUnknown


async def test_raw_encoding_pads_strings_to_their_maximum_length() -> None:
    dataset = DataSetMeta.Create(String("Raw strings"))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("Greeting"), VariantType.String, max_string_length=8))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("Blob"), VariantType.ByteString, max_string_length=4))
    pds = pubsub.PublishedDataSet.Create(String("Raw strings"), dataset)
    pds.get_source().datasources["Raw strings"] = {
        "Greeting": DataValue(Variant.from_python("abc")),
        "Blob": DataValue(Variant.from_python(b"\x01\x02")),
    }
    writer = DataSetWriter.new_uadp(String("Raw writer"), String("Raw strings"), UInt16(1), raw=True)

    msg = await writer.generate_uadp_dataset(pds)

    assert isinstance(msg, UadpDataSetRaw)
    assert msg.Header.Valid
    assert msg.Data == (struct.pack("<i", 3) + b"abc" + b"\x00" * 5 + struct.pack("<i", 2) + b"\x01\x02" + b"\x00" * 2)


async def test_raw_encoding_pads_arrays_to_their_declared_dimensions() -> None:
    dataset = DataSetMeta.Create(String("Raw arrays"))
    dataset.add_field(pubsub.DataSetField.CreateArray(String("Short"), VariantType.Int32, array_dimensions=[3]))
    dataset.add_field(pubsub.DataSetField.CreateArray(String("Grid"), VariantType.Int16, array_dimensions=[2, 2]))
    pds = pubsub.PublishedDataSet.Create(String("Raw arrays"), dataset)
    pds.get_source().datasources["Raw arrays"] = {
        "Short": DataValue(Variant.from_python([Int32(1), Int32(2)])),
        "Grid": DataValue(Variant.from_python([Int16(1), Int16(2), Int16(3), Int16(4)])),
    }
    writer = DataSetWriter.new_uadp(String("Raw writer"), String("Raw arrays"), UInt16(1), raw=True)

    msg = await writer.generate_uadp_dataset(pds)

    assert isinstance(msg, UadpDataSetRaw)
    assert msg.Data == struct.pack("<iii", 1, 2, 0) + struct.pack("<hhhh", 1, 2, 3, 4)


async def test_raw_decoding_consumes_padding_and_arrays() -> None:
    dataset = DataSetMeta.Create(String("Raw decode"))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("Greeting"), VariantType.String, max_string_length=8))
    dataset.add_field(pubsub.DataSetField.CreateArray(String("Numbers"), VariantType.Int32, array_dimensions=[3]))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("Temp"), VariantType.Float))
    capture = _FieldCapture()
    reader = DataSetReader.new(
        publisherId=Variant.from_python(UInt16(1)),
        writer_group_id=UInt16(1),
        dataset_writer_id=UInt16(1),
        meta=dataset,
        subscribed=capture,
    )
    # Hand-built per Part 14 7.2.4.5.11: a length-prefixed string padded to its
    # maximum length, three Int32 without a length prefix, then one Float.
    payload = struct.pack("<i", 3) + b"abc" + b"\x00" * 5 + struct.pack("<iii", 1, 2, 3) + struct.pack("<f", 1.5)
    header = UadpDataSetMessageHeader(Valid=True, Status=UInt16(0))

    await reader.handle_dataset(UadpDataSetRaw(header, payload))

    assert len(capture.fields) == 3
    greeting, numbers, temp = (field.Value for field in capture.fields)
    assert greeting.Value.Value == "abc"
    assert numbers.Value.Value == [1, 2, 3]
    assert numbers.Value.VariantType == VariantType.Int32
    assert temp.Value.Value == 1.5
    assert all(field.Value.StatusCode.is_good() for field in capture.fields)


async def test_raw_encoding_rejects_values_it_cannot_represent() -> None:
    dataset = DataSetMeta.Create(String("Raw rejects"))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("Number"), VariantType.Int32))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("Text"), VariantType.String, max_string_length=4))
    pds = pubsub.PublishedDataSet.Create(String("Raw rejects"), dataset)
    source = pds.get_source()
    writer = DataSetWriter.new_uadp(String("Reject writer"), String("Raw rejects"), UInt16(1), raw=True)

    # A missing value with a Good status cannot be encoded without misleading readers.
    source.datasources["Raw rejects"] = {"Number": DataValue(None)}
    with pytest.raises(UaError):
        await writer.generate_uadp_dataset(pds)

    # A value that does not match the declared field type.
    source.datasources["Raw rejects"] = {"Number": DataValue(Variant.from_python("abc"))}
    with pytest.raises(UaError):
        await writer.generate_uadp_dataset(pds)

    # A string longer than the declared maximum length.
    source.datasources["Raw rejects"] = {
        "Number": DataValue(Variant.from_python(Int32(1))),
        "Text": DataValue(Variant.from_python("abcdef")),
    }
    with pytest.raises(UaError):
        await writer.generate_uadp_dataset(pds)


async def test_raw_encoding_rejects_oversized_arrays() -> None:
    dataset = DataSetMeta.Create(String("Raw oversized"))
    dataset.add_field(pubsub.DataSetField.CreateArray(String("Numbers"), VariantType.Int32, array_dimensions=[2]))
    pds = pubsub.PublishedDataSet.Create(String("Raw oversized"), dataset)
    pds.get_source().datasources["Raw oversized"] = {
        "Numbers": DataValue(Variant.from_python([Int32(1), Int32(2), Int32(3)]))
    }
    writer = DataSetWriter.new_uadp(String("Oversized writer"), String("Raw oversized"), UInt16(1), raw=True)

    with pytest.raises(UaError):
        await writer.generate_uadp_dataset(pds)


async def test_raw_encoding_rejects_unsupported_field_types() -> None:
    dataset = DataSetMeta.Create(String("Raw unsupported"))
    field = pubsub.DataSetField.CreateArray(String("Names"), VariantType.String, array_dimensions=[2])
    field._meta.MaxStringLength = UInt32(4)
    dataset.add_field(field)
    pds = pubsub.PublishedDataSet.Create(String("Raw unsupported"), dataset)
    pds.get_source().datasources["Raw unsupported"] = {"Names": DataValue(Variant.from_python(["a", "b"]))}
    writer = DataSetWriter.new_uadp(String("Unsupported writer"), String("Raw unsupported"), UInt16(1), raw=True)

    with pytest.raises(UaError):
        await writer.generate_uadp_dataset(pds)


async def test_raw_encoding_marks_messages_with_invalid_metadata() -> None:
    dataset = DataSetMeta.Create(String("Raw invalid meta"))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("Text"), VariantType.String))
    dataset.add_field(pubsub.DataSetField.CreateArray(String("Numbers"), VariantType.Int32))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("Id"), VariantType.NodeId))
    pds = pubsub.PublishedDataSet.Create(String("Raw invalid meta"), dataset)
    writer = DataSetWriter.new_uadp(String("Invalid meta writer"), String("Raw invalid meta"), UInt16(1), raw=True)

    msg = await writer.generate_uadp_dataset(pds)

    # 7.2.4.5.11: fields without MaxStringLength/ArrayDimensions or with a forbidden
    # BuiltInType make the message invalid; it must not carry a misleading payload.
    assert isinstance(msg, UadpDataSetRaw)
    assert not msg.Header.Valid
    assert msg.Data == b""


@pytest.mark.parametrize("array_dimensions", [[0], [2, 0], [0, 2]])
async def test_raw_encoding_marks_messages_with_zero_array_dimension(array_dimensions: list[int]) -> None:
    dataset = DataSetMeta.Create(String("Raw zero dimension"))
    dataset.add_field(
        pubsub.DataSetField.CreateArray(String("Numbers"), VariantType.Int32, array_dimensions=array_dimensions)
    )
    pds = pubsub.PublishedDataSet.Create(String("Raw zero dimension"), dataset)
    pds.get_source().datasources["Raw zero dimension"] = {"Numbers": DataValue(Variant.from_python([Int32(1)]))}
    writer = DataSetWriter.new_uadp(String("Zero dimension writer"), String("Raw zero dimension"), UInt16(1), raw=True)

    msg = await writer.generate_uadp_dataset(pds)

    assert isinstance(msg, UadpDataSetRaw)
    assert not msg.Header.Valid
    assert msg.Data == b""


async def test_raw_header_status_aggregates_field_statuses() -> None:
    dataset = DataSetMeta.Create(String("Raw status"))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("A"), VariantType.Int32))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("B"), VariantType.Int32))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("C"), VariantType.Int32))
    pds = pubsub.PublishedDataSet.Create(String("Raw status"), dataset)
    source = pds.get_source()
    writer = DataSetWriter.new_uadp(String("Raw status writer"), String("Raw status"), UInt16(1), raw=True)

    def set_statuses(*statuses: int) -> None:
        source.datasources["Raw status"] = {
            field_name: DataValue(Variant.from_python(Int32(index + 1)), StatusCode(UInt32(status)))
            for index, (field_name, status) in enumerate(zip(("A", "B", "C"), statuses))
        }

    set_statuses(StatusCodes.Good, StatusCodes.Good, StatusCodes.Good)
    msg = await writer.generate_uadp_dataset(pds)
    assert msg.Header.Status == UInt16(0x0000)
    assert msg.Data == struct.pack("<iii", 1, 2, 3)

    # Table 34 note (d): one or more uncertain fields make the header Uncertain.
    set_statuses(StatusCodes.Uncertain, StatusCodes.Good, StatusCodes.Good)
    msg = await writer.generate_uadp_dataset(pds)
    assert msg.Header.Status == UInt16(0x4000)
    assert msg.Data == struct.pack("<iii", 1, 2, 3)

    # Table 34 note (e): some fields bad -> Uncertain_SubNormal, and bad fields
    # carry the default value of their DataType.
    set_statuses(StatusCodes.BadNodeIdUnknown, StatusCodes.Good, StatusCodes.Uncertain)
    msg = await writer.generate_uadp_dataset(pds)
    assert msg.Header.Status == UInt16(0x4095)
    assert msg.Data == struct.pack("<iii", 0, 2, 3)

    set_statuses(StatusCodes.Bad, StatusCodes.Bad, StatusCodes.Bad)
    msg = await writer.generate_uadp_dataset(pds)
    assert msg.Header.Status == UInt16(0x8000)
    assert msg.Data == struct.pack("<iii", 0, 0, 0)


async def test_raw_decoding_promotes_the_header_status() -> None:
    dataset = DataSetMeta.Create(String("Raw promote"))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("Val"), VariantType.Int32))
    capture = _FieldCapture()
    reader = DataSetReader.new(
        publisherId=Variant.from_python(UInt16(1)),
        writer_group_id=UInt16(1),
        dataset_writer_id=UInt16(1),
        meta=dataset,
        subscribed=capture,
    )
    header = UadpDataSetMessageHeader(Valid=True, Status=UInt16(0x4095))

    await reader.handle_dataset(UadpDataSetRaw(header, struct.pack("<i", 7)))

    value = capture.fields[0].Value
    assert value.Value.Value == 7
    assert value.StatusCode.value == StatusCodes.UncertainSubNormal


def _udp_connection(name: str) -> PubSubConnection:
    return PubSubConnection.udp_uadp(name, UInt16(1), UdpSettings(Url="opc.udp://239.0.0.1:4840"))


async def test_get_node_value_returns_the_value(server: Server) -> None:
    ps = pubsub.PubSub(server=server)
    await ps.init_information_model()

    assert await ps.get_node_value("0:Status/0:State") == await ps.get_state()


async def test_init_information_model_inits_each_connection_once(server: Server) -> None:
    ps = pubsub.PubSub(server=server)
    con = _udp_connection("Connection without datasets")
    await ps.add_connection(con)

    await ps.init_information_model()

    assert con._node is not None
    await server.delete_nodes([con._node], recursive=True)


async def test_remove_connection_forgets_the_connection_and_deletes_its_node(server: Server) -> None:
    ps = pubsub.PubSub(server=server)
    await ps.init_information_model()
    con = _udp_connection("Removed connection")
    await ps.add_connection(con)
    assert con._node is not None

    await ps.remove_connection(String("Removed connection"))

    assert ps.get_connection(String("Removed connection")) is None
    with pytest.raises(UaStatusCodeError):
        await con._node.read_browse_name()
    await server.nodes.server.get_child_from_string("0:PublishSubscribe")


async def test_remove_published_dataset_forgets_the_dataset(server: Server) -> None:
    ps = pubsub.PubSub()
    await ps.add_published_dataset(
        PublishedDataSet.Create(String("Removed dataset"), DataSetMeta.Create(String("Meta")))
    )

    await ps.remove_published_dataset(String("Removed dataset"))

    assert ps.get_published_dataset(String("Removed dataset")) is None


def test_reader_group_keeps_its_configuration() -> None:
    group = ReaderGroup(ua.ReaderGroupDataType(Name="Configured group", Enabled=True))

    assert group.get_name() == "Configured group"
    assert group._cfg.Enabled


async def test_add_reader_group_method_adds_a_reader_group(server: Server) -> None:
    ps = pubsub.PubSub(server=server)
    await ps.init_information_model()
    con = _udp_connection("Connection with method calls")
    await ps.add_connection(con)
    assert con._node is not None
    method = await con._node.get_child_from_string("0:AddReaderGroup")

    [nodeid] = await con._node.call_method(method.nodeid, ua.ReaderGroupDataType(Name="Added by method"))

    group = con.get_reader_group(String("Added by method"))
    assert group is not None
    assert group._node is not None
    assert group._node.nodeid == nodeid
    await ps.remove_connection(String("Connection with method calls"))


async def test_add_writer_group_method_adds_a_writer_group(server: Server) -> None:
    ps = pubsub.PubSub(server=server)
    await ps.init_information_model()
    con = _udp_connection("Connection with a writer group method call")
    await ps.add_connection(con)
    assert con._node is not None
    method = await con._node.get_child_from_string("0:AddWriterGroup")
    cfg = ua.WriterGroupDataType(Name="Writer added by method", MessageSettings=ua.UadpWriterGroupMessageDataType())

    [nodeid] = await con._node.call_method(method.nodeid, cfg)

    group = con.get_writer_group(String("Writer added by method"))
    assert group is not None
    assert group._node is not None
    assert group._node.nodeid == nodeid
    assert con.get_reader_group(String("Writer added by method")) is None
    await ps.remove_connection(String("Connection with a writer group method call"))


async def test_remove_reader_group_deletes_its_node(server: Server) -> None:
    ps = pubsub.PubSub(server=server)
    await ps.init_information_model()
    con = _udp_connection("Connection with a removed reader group")
    await ps.add_connection(con)
    group = ReaderGroup.new(name="Removed reader group")
    await con.add_reader_group(group)
    assert group._node is not None

    await con.remove_reader_group(String("Removed reader group"))

    with pytest.raises(UaStatusCodeError):
        await group._node.read_browse_name()
    await ps.remove_connection(String("Connection with a removed reader group"))


async def test_remove_group_method_deletes_the_group_node(server: Server) -> None:
    ps = pubsub.PubSub(server=server)
    await ps.init_information_model()
    con = _udp_connection("Connection with a remove group method call")
    await ps.add_connection(con)
    group = ReaderGroup.new(name="Reader group removed by method")
    await con.add_reader_group(group)
    assert con._node is not None
    assert group._node is not None
    method = await con._node.get_child_from_string("0:RemoveGroup")

    await con._node.call_method(method.nodeid, group._node.nodeid)

    with pytest.raises(UaStatusCodeError):
        await group._node.read_browse_name()
    await ps.remove_connection(String("Connection with a remove group method call"))


def test_pubsub_new_registers_itself_on_its_connections() -> None:
    con = _udp_connection("Connection of a standalone pubsub")

    ps = pubsub.PubSub.new(connections=[con])

    assert con._app is ps


def test_pubsub_from_configuration_registers_itself_on_its_connections() -> None:
    cfg = ua.PubSubConfigurationDataType(Connections=[_udp_connection("Configured connection").get_config()])

    ps = pubsub.PubSub(cfg)

    assert ps._con[0]._app is ps


async def test_add_writer_links_the_writer_to_its_dataset(server: Server) -> None:
    ps = pubsub.PubSub(server=server)
    await ps.init_information_model()
    pds = PublishedDataSet.Create(String("Linked dataset"), DataSetMeta.Create(String("Linked meta")))
    await ps.add_published_dataset(pds)
    con = _udp_connection("Connection with a linked writer")
    await ps.add_connection(con)
    group = pubsub.WriterGroup.new_uadp(name=String("Linked writer group"), writer_group_id=UInt16(7))
    await con.add_writer_group(group)
    writer = DataSetWriter.new_uadp(String("Linked writer"), String("Linked dataset"), UInt16(8))

    await group.add_writer(writer)

    assert pds._node is not None
    linked = await pds._node.get_referenced_nodes(refs=NodeId(ObjectIds.DataSetToWriter))
    assert writer._node in linked
    await ps.remove_connection(String("Connection with a linked writer"))
    await ps.remove_published_dataset(String("Linked dataset"))


async def test_dataset_writer_sends_only_the_fields_of_its_content_mask() -> None:
    writer = DataSetWriter.new_uadp(String("Masked writer"), String("Masked"), UInt16(1), datavalue=True)
    writer._cfg.DataSetFieldContentMask = ua.DataSetFieldContentMask.StatusCode
    dataset = DataSetMeta.Create(String("Masked"))
    dataset.add_scalar(String("Val"), VariantType.Int32)
    pds = pubsub.PublishedDataSet.Create(String("Masked"), dataset)
    now = DateTime.now(UTC)
    source_dv = DataValue(Variant.from_python(Int32(1)), SourceTimestamp=now, ServerTimestamp=now)
    pds.get_source().datasources["Masked"] = {"Val": source_dv}

    msg = await writer.generate_uadp_dataset(pds)

    assert isinstance(msg, UadpDataSetDataValue)
    assert msg.Data[0].StatusCode is not None
    assert msg.Data[0].SourceTimestamp is None
    assert msg.Data[0].ServerTimestamp is None
    # Masking fields must not mutate the caller's DataValue; for a server-backed
    # data source these are live references into the address space.
    assert source_dv.SourceTimestamp == now
    assert source_dv.ServerTimestamp == now


async def test_get_value_copies_and_does_not_mutate_source_datavalues() -> None:
    # Regression: masking fields must copy the source DataValues, never mutate
    # them. A server-backed data source hands out live address-space objects, so
    # mutating them would corrupt the value for every other client.
    dataset = DataSetMeta.Create(String("Source integrity"))
    dataset.add_scalar(String("Val"), VariantType.Int32)
    pds = pubsub.PublishedDataSet.Create(String("Source integrity"), dataset)
    source = pds.get_source()
    now = DateTime.now(UTC)
    source_dv = DataValue(
        Variant.from_python(Int32(7)),
        StatusCode=StatusCode(UInt32(StatusCodes.Good)),
        SourceTimestamp=now,
        ServerTimestamp=now,
    )
    source.datasources["Source integrity"] = {"Val": source_dv}

    masked = await source.get_value(status=True, server_timestamp=False, source_timestamp=False)

    # The returned DataValue is a masked copy, not the source object.
    assert masked[0] is not source_dv
    assert masked[0].SourceTimestamp is None
    assert masked[0].ServerTimestamp is None
    assert masked[0].StatusCode is not None
    # The source object is left untouched.
    assert source_dv.SourceTimestamp == now
    assert source_dv.ServerTimestamp == now
    assert source_dv.StatusCode is not None


class _StateRecorder:
    def __init__(self) -> None:
        self.metas: list[DataSetMeta] = []

    async def on_dataset_received(self, meta: DataSetMeta, fields: list[pubsub.DataSetValue]) -> None:
        pass

    async def on_state_change(self, meta: DataSetMeta, state: ua.PubSubState) -> None:
        self.metas.append(meta)


async def test_dataset_reader_reports_its_metadata_on_state_change() -> None:
    recorder = _StateRecorder()
    meta = DataSetMeta.Create(String("Reader meta"))
    reader = DataSetReader.new(
        Variant.from_python(UInt16(1)), UInt16(1), UInt16(1), meta=meta, subscribed=recorder, enabled=True
    )

    await reader.start()
    await asyncio.sleep(0.01)
    reader._task.cancel()

    assert recorder.metas == [meta]


async def test_subscribed_dataset_mirror_creates_a_variable_per_field(server: Server) -> None:
    meta = DataSetMeta.Create(String("Mirrored"))
    meta.add_array(String("MirroredArray"), VariantType.Int16)
    cfg = ua.SubscribedDataSetMirrorDataType(ParentNodeName="Mirror")
    mirror = pubsub.SubscribedDataSetMirror(cfg, server.nodes.objects)

    await mirror.on_state_change(meta, ua.PubSubState.Operational)

    assert mirror._node is not None
    [variable] = await mirror._node.get_children()
    assert await variable.read_value_rank() == 1
    await server.delete_nodes([mirror._node], recursive=True)


async def test_subscribed_dataset_mirror_writes_received_values(server: Server) -> None:
    meta = DataSetMeta.Create(String("Mirrored values"))
    meta.add_scalar(String("MirroredInt32"), VariantType.Int32)
    mirror = pubsub.SubscribedDataSetMirror(
        ua.SubscribedDataSetMirrorDataType(ParentNodeName="Mirror of values"), server.nodes.objects
    )
    await mirror.on_state_change(meta, ua.PubSubState.Operational)
    field = meta._fields[0]

    await mirror.on_dataset_received(
        meta, [pubsub.DataSetValue(field.Name, DataValue(Variant(Int32(42), VariantType.Int32)), field)]
    )

    assert mirror._node is not None
    [variable] = await mirror._node.get_children()
    assert await variable.read_value() == 42
    await server.delete_nodes([mirror._node], recursive=True)


async def test_target_variables_write_the_override_value_on_bad_status(server: Server) -> None:
    meta = DataSetMeta.Create(String("Overridden"))
    meta.add_scalar(String("OverriddenInt32"), VariantType.Int32)
    field = meta._fields[0]
    target = await server.nodes.objects.add_variable(1, "OverrideTarget", Int32(0))
    target_cfg = ua.FieldTargetDataType(
        DataSetFieldId=field.DataSetFieldId,
        TargetNodeId=target.nodeid,
        AttributeId=ua.AttributeIds.Value,
        OverrideValueHandling=ua.OverrideValueHandling.OverrideValue,
        OverrideValue=Variant(Int32(7), VariantType.Int32),
    )
    targets = pubsub.SubScribedTargetVariables(server, [pubsub.FieldTargets(target_cfg)])
    await targets.on_state_change(meta, ua.PubSubState.Operational)
    bad = DataValue(Variant(Int32(1), VariantType.Int32), StatusCode(UInt32(StatusCodes.BadNoDataAvailable)))

    await targets.on_dataset_received(meta, [pubsub.DataSetValue(field.Name, bad, field)])

    assert await target.read_value() == 7
    await server.delete_nodes([target])


async def test_published_data_items_describes_each_variable_as_field_metadata(server: Server) -> None:
    variables = [pubsub.TargetVariable(String("Described"), NodeId(1), DataType=NodeId(ObjectIds.Int32))]

    items = await pubsub.PublishedDataItems.Create(String("Described items"), server, variables)

    [field] = items.dataset._fields
    assert isinstance(field.get_config(), ua.FieldMetaData)
    assert field.Name == "Described"


async def test_published_data_items_flags_only_promoted_variables(server: Server) -> None:
    variables = [
        pubsub.TargetVariable(String("Promoted"), NodeId(1), DataType=NodeId(ObjectIds.Int32), Promoted=True),
        pubsub.TargetVariable(String("Plain"), NodeId(2), DataType=NodeId(ObjectIds.Int32)),
    ]

    items = await pubsub.PublishedDataItems.Create(String("Promotion"), server, variables)

    promoted, plain = items.dataset._fields
    assert promoted.get_promoted()
    assert not plain.get_promoted()


async def test_published_dataset_node_holds_its_metadata(server: Server) -> None:
    ps = pubsub.PubSub(server=server)
    await ps.init_information_model()
    pds = PublishedDataSet.Create(String("Dataset with metadata"), DataSetMeta.Create(String("Node meta")))

    await ps.add_published_dataset(pds)

    assert await pds.get_node_value("0:DataSetMetaData") == pds.dataset.get_config()
    await ps.remove_published_dataset(String("Dataset with metadata"))


async def test_published_dataset_node_has_one_dataset_class_id(server: Server) -> None:
    ps = pubsub.PubSub(server=server)
    await ps.init_information_model()
    pds = PublishedDataSet.Create(String("Dataset with a class id"), DataSetMeta.Create(String("Class id meta")))

    await ps.add_published_dataset(pds)

    assert pds._node is not None
    names = [await child.read_browse_name() for child in await pds._node.get_children()]
    assert names.count(ua.QualifiedName("DataSetClassId", 0)) == 1
    await ps.remove_published_dataset(String("Dataset with a class id"))


def test_uadp_chunk_roundtrip() -> None:
    chunk = UadpChunk(UInt16(1), UInt32(0), UInt32(3), b"abc")

    assert UadpChunk.from_binary(Buffer(chunk.to_binary())) == chunk


def test_uadp_network_message_without_payload_encodes() -> None:
    msg = UadpNetworkMessage()

    assert msg.to_binary() == UadpNetworkMessage(Payload=[]).to_binary()


async def test_json_writer_group_gets_a_node(server: Server) -> None:
    ps = pubsub.PubSub(server=server)
    await ps.init_information_model()
    con = _udp_connection("Connection with a json writer group")
    await ps.add_connection(con)
    group = pubsub.WriterGroup(
        ua.WriterGroupDataType(Name="Json writer group", MessageSettings=ua.JsonWriterGroupMessageDataType())
    )

    await con.add_writer_group(group)

    assert group._node is not None
    await ps.remove_connection(String("Connection with a json writer group"))


async def test_dataset_reader_stops_its_timeout_task() -> None:
    reader = DataSetReader.new(Variant.from_python(UInt16(1)), UInt16(1), UInt16(1), enabled=True)
    await reader.start()

    await reader.stop()

    assert reader._task is not None
    assert reader._task.cancelled()
    assert await reader.get_state() == ua.PubSubState.Disabled


async def test_connection_stop_closes_the_transport_of_running_writers() -> None:
    group = pubsub.WriterGroup.new_uadp(name=String("Stopped writer group"), writer_group_id=UInt16(9))
    con = PubSubConnection.udp_uadp(
        "Stopped connection", UInt16(1), UdpSettings(Url="opc.udp://127.0.0.1:4842"), writer_groups=[group]
    )
    pubsub.PubSub.new(connections=[con])
    await con.start()

    await con.stop()

    assert con._transport is None
    assert await con.get_state() == ua.PubSubState.Disabled


async def test_failed_writer_does_not_prevent_connection_cleanup() -> None:
    con = _udp_connection("failed writer")
    ps = pubsub.PubSub.new(connections=[con])
    ps._running = True
    con._transport = Mock()
    transport = con._transport
    con._writer_tasks = asyncio.get_running_loop().create_future()
    con._writer_tasks.set_exception(RuntimeError("writer failed"))

    await ps.stop()

    transport.close.assert_called_once()
    assert con._transport is None
    assert not ps._running


async def test_failed_reader_stop_still_closes_the_connection_transport() -> None:
    con = _udp_connection("reader stop fails")
    con._transport = Mock()
    transport = con._transport

    class FailingReaderGroup:
        async def stop(self) -> None:
            raise RuntimeError("reader stop failed")

    con._reader_groups = [FailingReaderGroup()]

    await con.stop()

    transport.close.assert_called_once()
    assert con._transport is None
    assert await con.get_state() == ua.PubSubState.Disabled


async def test_reader_timeout_event_is_cleared_after_keepalive() -> None:
    reader = DataSetReader.new_json(Variant.from_python("publisher"), UInt16(1))
    reader._cfg.MessageReceiveTimeout = 100
    await reader.start()
    try:
        assert reader.timeout_ev is not None
        reader.timeout_ev.set()
        await asyncio.sleep(0.01)
        assert not reader.timeout_ev.is_set()
        await asyncio.sleep(0.15)
        assert await reader.get_state() == ua.PubSubState.Error
    finally:
        await reader.stop()


async def test_connection_rejects_mismatched_message_encoding() -> None:
    con = _udp_connection("wrong encoding")
    await con.add_writer_group(pubsub.WriterGroup.new_json("json", UInt16(1)))
    with pytest.raises(ua.UaError, match="encoding does not match"):
        await con.start()


@pytest.mark.parametrize("mode", [ua.MessageSecurityMode.Sign, ua.MessageSecurityMode.SignAndEncrypt])
async def test_uadp_rejects_unsupported_security_modes_before_starting(mode: ua.MessageSecurityMode) -> None:
    group = WriterGroup.new_uadp(String("Writer"), UInt16(1))
    group._cfg.SecurityMode = mode
    con = PubSubConnection.udp_uadp(
        "Unsupported security", UInt16(1), UdpSettings(Url="opc.udp://127.0.0.1:4842"), writer_groups=[group]
    )
    with pytest.raises(ua.UaError, match="security"):
        await con.start()

    assert con._transport is None
    assert con._protocol is None
    assert con._writer_tasks is None


@pytest.mark.parametrize("mode", [ua.MessageSecurityMode.Invalid, ua.MessageSecurityMode.None_])
async def test_uadp_accepts_unsecured_configuration(mode: ua.MessageSecurityMode) -> None:
    group = WriterGroup.new_uadp(String("Writer"), UInt16(1))
    group._cfg.SecurityMode = mode
    con = PubSubConnection.udp_uadp(
        "Unsecured", UInt16(1), UdpSettings(Url="opc.udp://127.0.0.1:4842"), writer_groups=[group]
    )
    pubsub.PubSub.new(connections=[con])
    try:
        await con.start()
        assert await con.get_state() == ua.PubSubState.Operational
    finally:
        await con.stop()

    assert con._transport is None
    assert await con.get_state() == ua.PubSubState.Disabled


def test_dataset_reader_takes_the_configuration_of_its_subscribed_dataset() -> None:
    cfg = ua.SubscribedDataSetMirrorDataType(ParentNodeName="Configured mirror")
    mirror = pubsub.SubscribedDataSetMirror(cfg, Node(None, NodeId(1)))

    reader = DataSetReader(subscribed=mirror)

    assert reader._cfg.SubscribedDataSet is cfg


async def test_pubsub_config_includes_published_data_items(server: Server) -> None:
    variables = [pubsub.TargetVariable(String("Configured item"), NodeId(1), DataType=NodeId(ObjectIds.Int32))]
    items = await pubsub.PublishedDataItems.Create(String("Configured items"), server, variables)
    ps = pubsub.PubSub()
    await ps.add_published_dataset(items)

    assert ps.get_config().PublishedDataSets == [items.get_config()]


async def test_dict_source_publishes_a_status_variant_for_a_missing_value():
    meta = DataSetMeta.Create("Missing", dataset_fields=[pubsub.DataSetField.CreateScalar("Value", VariantType.Int32)])
    source = pubsub.PubSubDataSourceDict(meta)
    source.datasources["Missing"] = {}
    variants, status, _ = await source.get_variant()
    # Table 34 note (c): a bad field transfers its StatusCode instead of the value,
    # and the header status of the Variant representation stays Good.
    assert variants == [Variant(StatusCode(UInt32(StatusCodes.BadNoDataAvailable)), VariantType.StatusCode)]
    assert status.value == StatusCodes.Good


def test_dataset_meta_remove_field():
    meta = DataSetMeta.Create(
        "Fields",
        dataset_fields=[
            pubsub.DataSetField.CreateScalar("Kept", VariantType.Int32),
            pubsub.DataSetField.CreateScalar("Removed", VariantType.Int32),
        ],
    )
    meta.remove_field("Removed")
    assert meta.get_field("Removed") is None
    assert [f.Name for f in meta.get_config().Fields] == ["Kept"]


def test_uadp_keepalive_message_roundtrip() -> None:
    msg = UadpNetworkMessage(
        UadpHeader(UInt16(16)),
        GroupHeader=UadpGroupHeader(UInt16(2), NetworkMessageNo=UInt16(3), SequenceNo=UInt16(5)),
        DataSetPayloadHeader=[UInt16(5)],
        Payload=[UadpDataSetKeepAlive(UadpDataSetMessageHeader(SequenceNo=UInt16(7)))],
    )
    decoded = UadpNetworkMessage.from_binary(Buffer(msg.to_binary()))
    assert isinstance(decoded.Payload, list)
    assert len(decoded.Payload) == 1
    keepalive = decoded.Payload[0]
    assert isinstance(keepalive, UadpDataSetKeepAlive)
    assert keepalive.Header.SequenceNo == UInt16(7)


async def test_uadp_reader_accepts_keepalive_without_updating_data() -> None:
    received: list[list[pubsub.DataSetValue]] = []

    class RecordingSubscribed:
        async def on_dataset_received(self, meta: DataSetMeta, fields: list[pubsub.DataSetValue]) -> None:
            received.append(fields)

        async def on_state_change(self, meta: DataSetMeta, state: ua.PubSubState) -> None:
            pass

    reader = DataSetReader.new(
        Variant.from_python(UInt16(1)),
        UInt16(0),
        UInt16(1),
        enabled=True,
        subscribed=RecordingSubscribed(),
    )
    reader._cfg.MessageReceiveTimeout = 100
    await reader.start()
    try:
        assert reader.timeout_ev is not None
        await reader.handle_dataset(UadpDataSetKeepAlive(UadpDataSetMessageHeader(SequenceNo=UInt16(1))))
        assert not received
        assert reader.timeout_ev.is_set()
    finally:
        await reader.stop()


async def test_uadp_reader_recovers_from_message_timeout_on_keepalive() -> None:
    timed_out = asyncio.Event()
    recovered = asyncio.Event()

    class StateObserver:
        async def on_dataset_received(self, meta: DataSetMeta, fields: list[pubsub.DataSetValue]) -> None:
            pass

        async def on_state_change(self, meta: DataSetMeta, state: ua.PubSubState) -> None:
            if state == ua.PubSubState.Error:
                timed_out.set()
            elif state == ua.PubSubState.Operational:
                recovered.set()

    reader = DataSetReader.new(
        Variant.from_python(UInt16(1)),
        UInt16(0),
        UInt16(1),
        enabled=True,
        subscribed=StateObserver(),
    )
    reader._cfg.MessageReceiveTimeout = 100
    await reader.start()
    try:
        await asyncio.wait_for(timed_out.wait(), 1)
        assert await reader.get_state() == ua.PubSubState.Error
        recovered.clear()
        await reader.handle_dataset(UadpDataSetKeepAlive(UadpDataSetMessageHeader(SequenceNo=UInt16(1))))
        await asyncio.wait_for(recovered.wait(), 1)
        assert await reader.get_state() == ua.PubSubState.Operational
    finally:
        await reader.stop()


async def test_failing_reader_does_not_block_other_readers() -> None:
    meta = DataSetMeta.Create("Isolated", dataset_fields=[pubsub.DataSetField.CreateScalar("Value", VariantType.Int32)])

    class FailingSubscribed:
        async def on_dataset_received(self, meta: DataSetMeta, fields: list[pubsub.DataSetValue]) -> None:
            raise RuntimeError("handler failed")

    received: list[list[pubsub.DataSetValue]] = []

    class RecordingSubscribed:
        async def on_dataset_received(self, meta: DataSetMeta, fields: list[pubsub.DataSetValue]) -> None:
            received.append(fields)

    group = ReaderGroup.new(
        name="Isolated readers",
        reader=[
            DataSetReader.new(
                Variant.from_python(UInt16(1)),
                UInt16(0),
                UInt16(5),
                meta=meta,
                enabled=True,
                subscribed=FailingSubscribed(),
            ),
            DataSetReader.new(
                Variant.from_python(UInt16(1)),
                UInt16(0),
                UInt16(5),
                meta=meta,
                enabled=True,
                subscribed=RecordingSubscribed(),
            ),
        ],
        enable=True,
    )
    msg = UadpNetworkMessage(
        UadpHeader(UInt16(1)),
        DataSetPayloadHeader=[UInt16(5)],
        Payload=[UadpDataSetVariant(UadpDataSetMessageHeader(), [Variant.from_python(42)])],
    )
    await group.handle_msg(msg)
    assert len(received) == 1


async def test_failing_reader_group_does_not_block_other_reader_groups() -> None:
    con = _udp_connection("Isolated reader groups")

    class FailingReaderGroup:
        async def handle_msg(self, msg: UadpNetworkMessage) -> None:
            raise RuntimeError("group failed")

        def get_name(self) -> String | None:
            return "Failing"

    received: list[UadpNetworkMessage] = []

    class RecordingReaderGroup:
        async def handle_msg(self, msg: UadpNetworkMessage) -> None:
            received.append(msg)

        def get_name(self) -> String | None:
            return "Recording"

    con._reader_groups = [FailingReaderGroup(), RecordingReaderGroup()]
    msg = _get_test_msg()
    await con.got_uadp(msg)
    assert received == [msg]


def test_uadp_writer_group_warns_on_keepalive_time(caplog: pytest.LogCaptureFixture) -> None:
    group = pubsub.WriterGroup.new_uadp(
        name=String("G"),
        writer_group_id=UInt16(1),
        publishing_interval=ua.Duration(1000),
        keep_alive_time=ua.Duration(5000),
    )
    assert group._cfg.KeepAliveTime == 5000
    assert "KeepAliveTime" not in caplog.text
    group = pubsub.WriterGroup.new_uadp(
        name=String("G"),
        writer_group_id=UInt16(1),
        publishing_interval=ua.Duration(10000),
    )
    assert group._cfg.PublishingInterval == 10000
    assert "exceeds KeepAliveTime" in caplog.text


async def test_uadp_connection_start_warns_on_keepalive(caplog: pytest.LogCaptureFixture) -> None:
    cfg = ua.WriterGroupDataType(
        Name="G",
        PublishingInterval=ua.Duration(1000),
        KeepAliveTime=ua.Duration(500),
        MessageSettings=ua.UadpWriterGroupMessageDataType(),
    )
    group = pubsub.WriterGroup(cfg)
    con = PubSubConnection.udp_uadp(
        "Long publishing interval", UInt16(1), UdpSettings(Url="opc.udp://127.0.0.1:4842"), writer_groups=[group]
    )
    pubsub.PubSub.new(connections=[con])
    await con.start()
    try:
        assert "exceeds KeepAliveTime" in caplog.text
    finally:
        await con.stop()


def _enabled_flag_publisher(*writer_enabled: bool) -> tuple[WriterGroup, Mock, Mock]:
    dataset = DataSetMeta.Create(String("Enabled flags"))
    pds = pubsub.PublishedDataSet.Create(String("Enabled flags"), dataset)
    writers = [
        DataSetWriter.new_uadp(String(f"Writer {index}"), String("Enabled flags"), UInt16(index), enabled=enabled)
        for index, enabled in enumerate(writer_enabled, start=1)
    ]
    group = WriterGroup.new_uadp(String("Enabled flags group"), UInt16(1), writer=writers)
    sender = Mock()
    sender.get_publisher_id.return_value = UInt16(1)
    app = Mock()
    app.get_published_dataset.return_value = pds
    return group, sender, app


async def test_uadp_writer_group_skips_disabled_dataset_writers() -> None:
    group, sender, app = _enabled_flag_publisher(True, False, True)

    await group._generate_uadp(sender, app)

    [msgs] = sender.send_uadp.call_args.args
    [msg] = msgs
    assert msg.DataSetPayloadHeader == [1, 3]
    assert len(msg.Payload) == 2


async def test_uadp_writer_group_sends_nothing_without_enabled_dataset_writers() -> None:
    group, sender, app = _enabled_flag_publisher(False, False)

    await group._generate_uadp(sender, app)

    sender.send_uadp.assert_not_called()


async def test_disabled_writer_group_does_not_publish_until_it_is_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    group, sender, app = _enabled_flag_publisher(True)
    group._cfg.Enabled = False
    cycles = 0
    states: list[ua.PubSubState] = []
    sends_while_disabled: list[int] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay: float) -> None:
        nonlocal cycles
        cycles += 1
        states.append(await group.get_state())
        if cycles == 2:
            sends_while_disabled.append(sender.send_uadp.call_count)
            group._cfg.Enabled = True
        if cycles == 4:
            raise asyncio.CancelledError
        await real_sleep(0)

    monkeypatch.setattr("asyncua.pubsub.writer.asyncio.sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await group.run(sender, app)

    assert sends_while_disabled == [0]
    assert sender.send_uadp.call_count == 2
    assert states == [
        ua.PubSubState.Disabled,
        ua.PubSubState.Disabled,
        ua.PubSubState.Operational,
        ua.PubSubState.Operational,
    ]


def test_uadp_dataset_message_header_roundtrips_the_valid_flag() -> None:
    for valid in (True, False):
        encoded = UadpDataSetMessageHeader(Valid=valid, SequenceNo=UInt16(3)).to_binary(MessageDataSetFlags(0))
        _, decoded = UadpDataSetMessageHeader.from_binary(Buffer(encoded))
        assert decoded.Valid is valid
        assert decoded.SequenceNo == 3


async def test_uadp_reader_skips_invalid_dataset_messages() -> None:
    received: list[list[pubsub.DataSetValue]] = []

    class RecordingSubscribed:
        async def on_dataset_received(self, meta: DataSetMeta, fields: list[pubsub.DataSetValue]) -> None:
            received.append(fields)

        async def on_state_change(self, meta: DataSetMeta, state: ua.PubSubState) -> None:
            pass

    meta = DataSetMeta.Create("Invalid", dataset_fields=[pubsub.DataSetField.CreateScalar("Value", VariantType.Int32)])
    reader = DataSetReader.new(
        Variant.from_python(UInt16(1)), UInt16(0), UInt16(5), meta=meta, enabled=True, subscribed=RecordingSubscribed()
    )
    reader._cfg.MessageReceiveTimeout = 100
    await reader.start()
    try:
        assert reader.timeout_ev is not None
        await reader.handle_dataset(UadpDataSetVariant(UadpDataSetMessageHeader(Valid=False), [Variant.from_python(1)]))
        assert not received
        assert reader.timeout_ev.is_set()
        await reader.handle_dataset(UadpDataSetVariant(UadpDataSetMessageHeader(Valid=True), [Variant.from_python(2)]))
        assert len(received) == 1
    finally:
        await reader.stop()


async def test_uadp_reader_group_delivers_invalid_wire_message_to_no_reader() -> None:
    received: list[list[pubsub.DataSetValue]] = []

    class RecordingSubscribed:
        async def on_dataset_received(self, meta: DataSetMeta, fields: list[pubsub.DataSetValue]) -> None:
            received.append(fields)

        async def on_state_change(self, meta: DataSetMeta, state: ua.PubSubState) -> None:
            pass

    meta = DataSetMeta.Create("Wire", dataset_fields=[pubsub.DataSetField.CreateScalar("Value", VariantType.Int32)])
    group = ReaderGroup.new(
        name="Wire invalid",
        reader=[
            DataSetReader.new(
                Variant.from_python(UInt16(1)),
                UInt16(0),
                UInt16(5),
                meta=meta,
                enabled=True,
                subscribed=RecordingSubscribed(),
            )
        ],
        enable=True,
    )
    sent = UadpNetworkMessage(
        UadpHeader(UInt16(1)),
        DataSetPayloadHeader=[UInt16(5)],
        Payload=[UadpDataSetVariant(UadpDataSetMessageHeader(Valid=False), [Variant.from_python(42)])],
    )
    decoded = UadpNetworkMessage.from_binary(Buffer(sent.to_binary()))

    await group.handle_msg(decoded)

    assert not received


class _UadpDeliverySink:
    def __init__(self) -> None:
        self.deliveries = 0

    async def on_dataset_received(self, meta: DataSetMeta, fields: list[pubsub.DataSetValue]) -> None:
        self.deliveries += 1

    async def on_state_change(self, meta: DataSetMeta, state: ua.PubSubState) -> None:
        pass


def _uadp_seq_reader(
    dataset_writer_id: UInt16 = UInt16(1),
) -> tuple[DataSetReader, _UadpDeliverySink]:
    sink = _UadpDeliverySink()
    dataset = DataSetMeta.Create(String("SeqDedup"))
    dataset.add_field(pubsub.DataSetField.CreateScalar(String("Int32"), VariantType.Int32))
    reader = DataSetReader.new(
        publisherId=Variant.from_python(UInt16(16)),
        writer_group_id=UInt16(0),
        dataset_writer_id=dataset_writer_id,
        meta=dataset,
        subscribed=sink,
        enabled=True,
    )
    return reader, sink


def _uadp_payload(sequence: int | None) -> UadpDataSetVariant:
    return UadpDataSetVariant(
        Header=UadpDataSetMessageHeader(SequenceNo=UInt16(sequence) if sequence is not None else None),
        Data=[Variant.from_python(Int32(1))],
    )


def _uadp_seq_msg(
    writer_ids: list[UInt16] | None,
    payloads: list[UadpDataSetMessage],
) -> UadpNetworkMessage:
    return UadpNetworkMessage(
        UadpHeader(PublisherId=UInt16(16)),
        GroupHeader=UadpGroupHeader(WriterGroupId=UInt16(1)),
        DataSetPayloadHeader=writer_ids if writer_ids is not None else [],
        Payload=payloads,
    )


async def _uadp_seq_group(reader: DataSetReader) -> ReaderGroup:
    return ReaderGroup.new(name="SeqDedup", reader=[reader], enable=True)


async def test_uadp_reader_drops_duplicate_network_messages() -> None:
    reader, sink = _uadp_seq_reader()
    group = await _uadp_seq_group(reader)
    await group.handle_msg(_uadp_seq_msg([UInt16(1)], [_uadp_payload(0)]))
    await group.handle_msg(_uadp_seq_msg([UInt16(1)], [_uadp_payload(0)]))
    await group.handle_msg(_uadp_seq_msg([UInt16(1)], [_uadp_payload(1)]))
    assert sink.deliveries == 2


async def test_uadp_reader_drops_stale_messages_after_a_gap() -> None:
    reader, sink = _uadp_seq_reader()
    group = await _uadp_seq_group(reader)
    for sequence in (0, 2, 1, 3):
        await group.handle_msg(_uadp_seq_msg([UInt16(1)], [_uadp_payload(sequence)]))
    assert sink.deliveries == 3


async def test_uadp_reader_accepts_uint16_sequence_rollover() -> None:
    reader, sink = _uadp_seq_reader()
    group = await _uadp_seq_group(reader)
    for sequence in (0xFFFE, 0xFFFF, 0, 0xFFFF):
        await group.handle_msg(_uadp_seq_msg([UInt16(1)], [_uadp_payload(sequence)]))
    assert sink.deliveries == 3


async def test_uadp_reader_tracks_dataset_writers_in_one_message_separately() -> None:
    reader, sink = _uadp_seq_reader(dataset_writer_id=UInt16(0))
    group = await _uadp_seq_group(reader)
    msg = _uadp_seq_msg([UInt16(1), UInt16(2)], [_uadp_payload(0), _uadp_payload(0)])
    await group.handle_msg(msg)
    await group.handle_msg(msg)
    await group.handle_msg(_uadp_seq_msg([UInt16(1), UInt16(2)], [_uadp_payload(1), _uadp_payload(1)]))
    assert sink.deliveries == 4


async def test_uadp_reader_passes_through_fixed_layout_without_payload_header() -> None:
    reader, sink = _uadp_seq_reader(dataset_writer_id=UInt16(0))
    group = await _uadp_seq_group(reader)
    msg = _uadp_seq_msg(None, [_uadp_payload(0), _uadp_payload(0)])
    await group.handle_msg(msg)
    await group.handle_msg(msg)
    assert sink.deliveries == 4


async def test_uadp_reader_skips_keepalives_without_tracking_them() -> None:
    reader, sink = _uadp_seq_reader()
    group = await _uadp_seq_group(reader)
    keepalive = UadpDataSetKeepAlive(Header=UadpDataSetMessageHeader(SequenceNo=UInt16(1)))
    await group.handle_msg(_uadp_seq_msg([UInt16(1)], [_uadp_payload(0)]))
    await group.handle_msg(_uadp_seq_msg([UInt16(1)], [keepalive]))
    await group.handle_msg(_uadp_seq_msg([UInt16(1)], [keepalive]))
    await group.handle_msg(_uadp_seq_msg([UInt16(1)], [_uadp_payload(1)]))
    assert sink.deliveries == 2


async def test_uadp_keepalives_keep_the_reader_alive(caplog: pytest.LogCaptureFixture) -> None:
    reader, sink = _uadp_seq_reader()
    group = await _uadp_seq_group(reader)
    reader._cfg.MessageReceiveTimeout = 100
    await reader.start()
    try:
        keepalive = UadpDataSetKeepAlive(Header=UadpDataSetMessageHeader(SequenceNo=UInt16(1)))
        with caplog.at_level(logging.INFO, logger="asyncua.pubsub.reader"):
            await group.handle_msg(_uadp_seq_msg([UInt16(1)], [keepalive]))
        assert reader.timeout_ev is not None
        assert reader.timeout_ev.is_set()
        assert sink.deliveries == 0
        assert "no matching reader" not in caplog.text
        # keep-alives do not enter the sequence state, the next message is new
        await group.handle_msg(_uadp_seq_msg([UInt16(1)], [_uadp_payload(1)]))
        assert sink.deliveries == 1
    finally:
        await reader.stop()


async def test_uadp_reader_resyncs_the_sequence_record_on_an_invalid_message() -> None:
    reader, sink = _uadp_seq_reader()
    group = await _uadp_seq_group(reader)
    await group.handle_msg(_uadp_seq_msg([UInt16(1)], [_uadp_payload(5)]))
    # beyond the newness window but inside the modulus: invalid (Table 152)
    await group.handle_msg(_uadp_seq_msg([UInt16(1)], [_uadp_payload(5 + 2**14 + 1)]))
    assert sink.deliveries == 1
    # the record was discarded, so the repeated sequence number is accepted again
    await group.handle_msg(_uadp_seq_msg([UInt16(1)], [_uadp_payload(5)]))
    assert sink.deliveries == 2


async def test_uadp_reader_start_resets_sequence_state() -> None:
    reader, sink = _uadp_seq_reader()
    group = await _uadp_seq_group(reader)
    await group.handle_msg(_uadp_seq_msg([UInt16(1)], [_uadp_payload(0)]))
    await reader.start()
    try:
        await group.handle_msg(_uadp_seq_msg([UInt16(1)], [_uadp_payload(0)]))
        assert sink.deliveries == 2
    finally:
        await reader.stop()


async def test_uadp_keepalive_does_not_mask_the_data_frame_it_announces() -> None:
    reader, sink = _uadp_seq_reader()
    group = await _uadp_seq_group(reader)
    # Part 14 7.2.4.5.8: the keep-alive sequence number is the next expected
    # sequence number, so the keep-alive and the following data frame share it;
    # the keep-alive must not enter the sequence state and drop the data frame
    await group.handle_msg(_uadp_seq_msg([UInt16(1)], [_uadp_payload(7)]))
    keepalive = UadpDataSetKeepAlive(Header=UadpDataSetMessageHeader(SequenceNo=UInt16(8)))
    await group.handle_msg(_uadp_seq_msg([UInt16(1)], [keepalive]))
    await group.handle_msg(_uadp_seq_msg([UInt16(1)], [_uadp_payload(8)]))
    assert sink.deliveries == 2


async def test_uadp_reader_resets_the_sequence_record_after_repeated_rejects() -> None:
    reader, sink = _uadp_seq_reader()
    group = await _uadp_seq_group(reader)
    await group.handle_msg(_uadp_seq_msg([UInt16(1)], [_uadp_payload(100)]))
    # a restarted publisher that restarts below the stale record is dropped until the
    # consecutive-reject heuristic resets the record
    for sequence in range(16):
        await group.handle_msg(_uadp_seq_msg([UInt16(1)], [_uadp_payload(sequence)]))
    assert sink.deliveries == 1
    # the record was discarded, so the next message is accepted again
    await group.handle_msg(_uadp_seq_msg([UInt16(1)], [_uadp_payload(16)]))
    assert sink.deliveries == 2


async def test_uadp_reader_skips_non_list_payload(caplog: pytest.LogCaptureFixture) -> None:
    reader, sink = _uadp_seq_reader()
    group = await _uadp_seq_group(reader)
    msg = _uadp_seq_msg([UInt16(1)], [_uadp_payload(0)])
    msg.Payload = ua.Variant.from_python(42)
    # discovery probes and announcements reach the reader group as non-list payloads;
    # they are skipped with a debug log instead of raising a traceback per message
    with caplog.at_level(logging.DEBUG, logger="asyncua.pubsub.reader"):
        await group.handle_msg(msg)
    assert sink.deliveries == 0
    assert "Skipping UadpNetworkMessage" in caplog.text


def test_discovery_announcement_connection_config_wire_format() -> None:
    """Hand-built wire vector for a PubSubConnection configuration announcement
    (Part 14 §7.2.4.6.3 Table 168, §7.2.4.6.8 Table 174): AnnouncementType 4,
    SequenceNumber, then the connections as an array with an Int32 element count."""
    conn_cfg = ua.PubSubConnectionDataType(
        Name=String("Announced"),
        Enabled=True,
        PublisherId=Variant.from_python(UInt16(7)),
        TransportProfileUri=String("http://opcfoundation.org/UA-Profile/Transport/pubsub-udp-uadp"),
        Address=ua.NetworkAddressUrlDataType(NetworkInterface="", Url="opc.udp://127.0.0.1:4840"),
        WriterGroups=[ua.WriterGroupDataType(Name=String("WG"), Enabled=True, WriterGroupId=UInt16(1))],
        ReaderGroups=[],
    )
    msg = UadpNetworkMessage(
        Header=UadpHeader(PublisherId=UInt16(7)),
        Payload=UadpDiscoveryAnnouncement(AnnouncementType=Byte(4), SequenceNumber=UInt16(9), Connections=[conn_cfg]),
    )
    expected = (
        bytes([0x91, 0x81, 0x08])  # UADP version + PublisherId + ExtendedFlags1, type 010 in ExtendedFlags2
        + Primitives.UInt16.pack(UInt16(7))
        + bytes([0x04])
        + Primitives.UInt16.pack(UInt16(9))
        + Primitives.Int32.pack(1)
        + to_binary(ua.PubSubConnectionDataType, conn_cfg)
    )
    assert msg.to_binary() == expected
    parsed = UadpNetworkMessage.from_binary(Buffer(expected))
    assert isinstance(parsed.Payload, UadpDiscoveryAnnouncement)
    assert parsed.Payload.AnnouncementType == Byte(4)
    assert parsed.Payload.SequenceNumber == UInt16(9)
    assert len(parsed.Payload.Connections) == 1
    announced = parsed.Payload.Connections[0]
    assert announced.Name == String("Announced")
    assert [w.Name for w in announced.WriterGroups] == [String("WG")]
    assert announced.ReaderGroups == []


def test_discovery_announcement_reserved_type_is_rejected() -> None:
    # Part 14 Table 168: announcement types 0 and values above 7 are reserved.
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(bytes([0x81, 0x80, 0x08, 0x00, 0x00, 0x00])))
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(bytes([0x81, 0x80, 0x08, 0x08, 0x00, 0x00])))


def test_discovery_announcement_type_action_metadata_is_accepted() -> None:
    # Part 14 Table 168: announcement type 7 is the ActionMetaData announce
    # message (§7.2.4.6.11); its payload beyond the header is not parsed yet.
    msg = UadpNetworkMessage.from_binary(Buffer(bytes([0x81, 0x80, 0x08, 0x07, 0x2A, 0x00])))
    assert isinstance(msg.Payload, UadpDiscoveryAnnouncement)
    assert msg.Payload.AnnouncementType == Byte(7)
    assert msg.Payload.SequenceNumber == UInt16(42)


def test_udp_settings_discovery_settings_roundtrip() -> None:
    """Discovery announcement settings survive a configuration roundtrip through
    the connection key-value properties; the default disables announcements."""
    settings = UdpSettings(Url="opc.udp://127.0.0.1:4841", DiscoveryRate=30, DiscoveryAddr=("224.0.2.14", 4840))
    restored = UdpSettings(Addr=("127.0.0.1", 4841))
    restored.set_key_value(settings.get_key_value())
    assert restored.DiscoveryRate == 30
    assert restored.DiscoveryAddr == ("224.0.2.14", 4840)
    default = UdpSettings(Url="opc.udp://127.0.0.1:4841")
    assert default.DiscoveryRate == 0
    assert default.discovery_address() == ("224.0.2.14", 4840)


async def test_uadp_connection_sends_connection_config_announcements() -> None:
    """The announcement is a type 4 message with the connection configuration
    (Table 174: empty ReaderGroups) and the sequence number increments by one
    per announcement in the scope of the PublisherId (Table 168)."""
    con = PubSubConnection.udp_uadp(
        "Announcing",
        UInt16(7),
        UdpSettings(Url="opc.udp://127.0.0.1:4841", DiscoveryRate=60, DiscoveryAddr=("127.0.0.1", 4999)),
        writer_groups=[WriterGroup.new_uadp(String("WG"), UInt16(1))],
    )
    protocol = Mock()
    protocol.get_publisher_id.return_value = UInt16(7)
    con._protocol = protocol

    con._send_discovery_announcement(("127.0.0.1", 4999))
    con._send_discovery_announcement(("127.0.0.1", 4999))

    assert protocol.send_uadp_to.call_count == 2
    addr, msg = protocol.send_uadp_to.call_args[0]
    assert addr == ("127.0.0.1", 4999)
    assert msg.Header.PublisherId == UInt16(7)
    assert isinstance(msg.Payload, UadpDiscoveryAnnouncement)
    assert msg.Payload.AnnouncementType == Byte(4)
    assert msg.Payload.SequenceNumber == UInt16(1)
    announced = msg.Payload.Connections[0]
    assert announced.Name == String("Announcing")
    assert announced.ReaderGroups == []
    assert [w.Name for w in announced.WriterGroups] == [String("WG")]


async def test_uadp_connection_announces_on_start_and_stops_on_stop() -> None:
    """A connection with a discovery announce rate sends its first announcement
    right after starting and cancels the announcement task on stop."""
    queue: asyncio.Queue[UadpNetworkMessage] = asyncio.Queue()

    class Listener(asyncio.DatagramProtocol):
        def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
            queue.put_nowait(UadpNetworkMessage.from_binary(Buffer(data)))

    loop = asyncio.get_running_loop()
    listener_transport, _ = await loop.create_datagram_endpoint(lambda: Listener(), local_addr=("127.0.0.1", 0))
    try:
        port = int(listener_transport.get_extra_info("sockname")[1])
        con = PubSubConnection.udp_uadp(
            "Announcer",
            UInt16(7),
            UdpSettings(Url="opc.udp://127.0.0.1:0", DiscoveryRate=3600, DiscoveryAddr=("127.0.0.1", port)),
        )
        pubsub.PubSub.new(connections=[con])
        await con.start()
        try:
            msg = await asyncio.wait_for(queue.get(), 5)
        finally:
            await con.stop()
        assert isinstance(msg.Payload, UadpDiscoveryAnnouncement)
        assert msg.Payload.AnnouncementType == Byte(4)
        assert msg.Payload.SequenceNumber == UInt16(0)
        assert msg.Payload.Connections[0].Name == String("Announcer")
        assert con._announcement_task is None
    finally:
        listener_transport.close()


def test_discovery_probe_publisher_info_wire_format() -> None:
    """Hand-built wire vector for a Publisher information probe (Part 14
    §7.2.4.6.12.3 Table 178, §7.2.4.6.12.4 Tables 179/182): ProbeType 1,
    InformationType 5, TransportProfileUris array, IncludeWriterGroups and
    IncludeDataSetWriters flags."""
    uri = "opc.udp://224.0.2.14:4840"
    expected = (
        bytes([0x81, 0x80, 0x04])  # UADP version, ExtendedFlags1, type 001 in ExtendedFlags2
        + bytes([0x01, 0x05])
        + Primitives.Int32.pack(1)
        + Primitives.String.pack(uri)
        + bytes([0x01, 0x00])
    )
    msg = UadpNetworkMessage.from_binary(Buffer(expected))
    assert isinstance(msg.Payload, UadpDiscoveryProbe)
    assert msg.Payload.ProbeType == Byte(1)
    assert msg.Payload.InformationType == Byte(5)
    assert msg.Payload.TransportProfileUris == [String(uri)]
    assert msg.Payload.IncludeWriterGroups is True
    assert msg.Payload.IncludeDataSetWriters is False


def test_discovery_probe_roundtrip_publisher_info() -> None:
    writers = UadpDiscoveryProbe(ProbeType=Byte(1), InformationType=Byte(3), DataSetWriterIds=[UInt16(5), UInt16(6)])
    group = UadpDiscoveryProbe(
        ProbeType=Byte(1), InformationType=Byte(4), WriterGroupId=UInt16(2), IncludeDataSetWriters=False
    )
    connections = UadpDiscoveryProbe(
        ProbeType=Byte(1),
        InformationType=Byte(5),
        TransportProfileUris=[String("opc.udp://127.0.0.1:4840")],
        IncludeWriterGroups=False,
        IncludeDataSetWriters=False,
    )
    for probe in (writers, group, connections):
        msg = UadpNetworkMessage(Payload=probe)
        assert UadpNetworkMessage.from_binary(Buffer(msg.to_binary())).Payload == probe


def test_discovery_probe_reserved_types_rejected() -> None:
    # Part 14 Table 178: probe type 0 and values above 2 are reserved;
    # Table 179: information type 0 is reserved.
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(bytes([0x81, 0x80, 0x04, 0x00])))
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(bytes([0x81, 0x80, 0x04, 0x03])))
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(bytes([0x81, 0x80, 0x04, 0x01, 0x00])))


async def test_uadp_connection_answers_connection_config_probe() -> None:
    """A Publisher information probe (Part 14 §7.2.4.6.12.4 InformationType 5)
    is answered with a connection configuration announcement (type 4) sent to
    the discovery address (§7.2.4.6.2), not to the probe source; duplicate
    probes within 500 ms are discarded (§7.2.4.6.12.2)."""
    con = PubSubConnection.udp_uadp(
        "Answerer",
        UInt16(7),
        UdpSettings(Url="opc.udp://127.0.0.1:4841", DiscoveryAddr=("127.0.0.1", 4999)),
        writer_groups=[WriterGroup.new_uadp(String("WG"), UInt16(1))],
    )
    protocol = Mock()
    protocol.get_publisher_id.return_value = UInt16(7)
    con._protocol = protocol
    probe = UadpNetworkMessage(
        Payload=UadpDiscoveryProbe(
            ProbeType=Byte(1),
            InformationType=Byte(5),
            TransportProfileUris=[String("http://opcfoundation.org/UA-Profile/Transport/pubsub-udp-uadp")],
        )
    )
    await con.got_uadp(probe)
    await con.got_uadp(probe)

    protocol.send_uadp_to.assert_called_once()
    addr, msg = protocol.send_uadp_to.call_args[0]
    assert addr == ("127.0.0.1", 4999)
    assert isinstance(msg.Payload, UadpDiscoveryAnnouncement)
    assert msg.Payload.AnnouncementType == Byte(4)
    assert msg.Payload.SequenceNumber == UInt16(0)
    announced = msg.Payload.Connections[0]
    assert announced.Name == String("Answerer")
    assert [w.Name for w in announced.WriterGroups] == [String("WG")]


async def test_uadp_connection_aggregates_probes_for_different_data_set_writers() -> None:
    """Discovery probes for different DataSetWriters in one WriterGroup are
    answered with a single aggregated announcement instead of one per probe
    (Part 14 §7.2.4.6.12.2 Traffic reduction)."""
    writer1 = DataSetWriter.new_uadp(String("DW1"), String("DS1"), UInt16(5))
    writer2 = DataSetWriter.new_uadp(String("DW2"), String("DS2"), UInt16(6))
    con = PubSubConnection.udp_uadp(
        "Aggregator",
        UInt16(7),
        UdpSettings(Url="opc.udp://127.0.0.1:4841"),
        writer_groups=[WriterGroup.new_uadp(String("WG"), UInt16(1), writer=[writer1, writer2])],
    )
    protocol = Mock()
    protocol.get_publisher_id.return_value = UInt16(7)
    con._protocol = protocol

    def probe(writer_id: int) -> UadpNetworkMessage:
        return UadpNetworkMessage(
            Payload=UadpDiscoveryProbe(
                ProbeType=Byte(1),
                InformationType=Byte(5),
                WriterGroupId=UInt16(1),
                DataSetWriterIds=[UInt16(writer_id)],
            )
        )

    await con.got_uadp(probe(5))
    await con.got_uadp(probe(6))

    protocol.send_uadp_to.assert_called_once()
    msg = protocol.send_uadp_to.call_args[0][1]
    assert isinstance(msg.Payload, UadpDiscoveryAnnouncement)
    announced = msg.Payload.Connections[0]
    assert [w.Name for w in announced.WriterGroups] == [String("WG")]
    assert [dw.Name for dw in announced.WriterGroups[0].DataSetWriters] == [String("DW1"), String("DW2")]


async def test_uadp_connection_probe_answer_respects_include_flags() -> None:
    """The probe flags IncludeWriterGroups and IncludeDataSetWriters control the
    content of the PubSubConnection configuration announcement (Table 182)."""
    writer = DataSetWriter.new_uadp(String("DW"), String("DS"), UInt16(5))

    def connection() -> PubSubConnection:
        con = PubSubConnection.udp_uadp(
            "Answerer",
            UInt16(7),
            UdpSettings(Url="opc.udp://127.0.0.1:4841"),
            writer_groups=[WriterGroup.new_uadp(String("WG"), UInt16(1), writer=[writer])],
        )
        protocol = Mock()
        protocol.get_publisher_id.return_value = UInt16(7)
        con._protocol = protocol
        return con

    def probe(**kwargs: Any) -> UadpNetworkMessage:
        return UadpNetworkMessage(Payload=UadpDiscoveryProbe(ProbeType=Byte(1), InformationType=Byte(5), **kwargs))

    con = connection()
    await con.got_uadp(probe(IncludeWriterGroups=False))
    assert con._protocol.send_uadp_to.call_args[0][1].Payload.Connections[0].WriterGroups == []

    con = connection()
    await con.got_uadp(probe(IncludeDataSetWriters=False))
    announced = con._protocol.send_uadp_to.call_args[0][1].Payload.Connections[0]
    assert [w.Name for w in announced.WriterGroups] == [String("WG")]
    assert announced.WriterGroups[0].DataSetWriters == []

    con = connection()
    await con.got_uadp(probe())
    announced = con._protocol.send_uadp_to.call_args[0][1].Payload.Connections[0]
    assert [w.Name for w in announced.WriterGroups[0].DataSetWriters] == [String("DW")]


async def test_uadp_connection_ignores_probes_it_cannot_answer() -> None:
    """Probes filtered by TransportProfileUris, FindApplications probes (they
    need the application information announcement, Table 169) and probes for
    announcement types that are not implemented yet are not answered."""
    con = PubSubConnection.udp_uadp("Answerer", UInt16(7), UdpSettings(Url="opc.udp://127.0.0.1:4841"))
    protocol = Mock()
    protocol.get_publisher_id.return_value = UInt16(7)
    con._protocol = protocol

    await con.got_uadp(
        UadpNetworkMessage(
            Payload=UadpDiscoveryProbe(
                ProbeType=Byte(1),
                InformationType=Byte(5),
                TransportProfileUris=[String("http://example.org/other-profile")],
            )
        )
    )
    await con.got_uadp(UadpNetworkMessage(Payload=UadpDiscoveryProbe(ProbeType=Byte(2))))
    await con.got_uadp(UadpNetworkMessage(Payload=UadpDiscoveryProbe(ProbeType=Byte(1), InformationType=Byte(1))))
    protocol.send_uadp_to.assert_not_called()


async def test_uadp_connection_answers_probe_over_udp() -> None:
    """A probe datagram arriving at a running connection's data address is
    answered even with DiscoveryRate 0 (Part 14 §6.4.1.2.3: rate 0 answers
    probes only); the answer goes to the connection's discovery address
    (§7.2.4.6.2)."""
    loop = asyncio.get_running_loop()
    discovery_port = _free_udp_port()
    con = PubSubConnection.udp_uadp(
        "Probed",
        UInt16(7),
        UdpSettings(Url="opc.udp://127.0.0.1:0", DiscoveryAddr=("127.0.0.1", discovery_port)),
    )
    pubsub.PubSub.new(connections=[con])
    await con.start()
    sender_transport, _ = await loop.create_datagram_endpoint(
        lambda: asyncio.DatagramProtocol(), local_addr=("127.0.0.1", 0)
    )
    try:
        assert con._discovery_transport is not None
        protocol = Mock()
        protocol.get_publisher_id.return_value = UInt16(7)
        answered: asyncio.Future[tuple[tuple[str, int], UadpNetworkMessage]] = loop.create_future()

        def record(addr: tuple[str, int], msg: UadpNetworkMessage) -> None:
            if not answered.done():
                answered.set_result((addr, msg))

        protocol.send_uadp_to.side_effect = record
        con._protocol = protocol
        port = int(con._transport.get_extra_info("sockname")[1])
        probe = UadpNetworkMessage(Payload=UadpDiscoveryProbe(ProbeType=Byte(1), InformationType=Byte(5)))
        sender_transport.sendto(probe.to_binary(), ("127.0.0.1", port))
        addr, msg = await asyncio.wait_for(answered, 5)
        assert addr == ("127.0.0.1", discovery_port)
        assert isinstance(msg.Payload, UadpDiscoveryAnnouncement)
        assert msg.Payload.AnnouncementType == Byte(4)
        assert msg.Payload.Connections[0].Name == String("Probed")
    finally:
        sender_transport.close()
        await con.stop()


async def test_uadp_connection_answers_probe_on_discovery_address() -> None:
    """A probe sent to the connection's discovery address (not its data address)
    is answered, because the connection listens on the discovery address even
    with DiscoveryRate 0 (Part 14 §6.4.1.2.3, §7.3.2.1, §9.3.1.1); the answer
    goes to the discovery address (§7.2.4.6.2)."""
    loop = asyncio.get_running_loop()
    discovery_port = _free_udp_port()
    con = PubSubConnection.udp_uadp(
        "DiscProbed",
        UInt16(7),
        UdpSettings(Url="opc.udp://127.0.0.1:0", DiscoveryAddr=("127.0.0.1", discovery_port)),
    )
    pubsub.PubSub.new(connections=[con])
    await con.start()
    sender_transport, _ = await loop.create_datagram_endpoint(
        lambda: asyncio.DatagramProtocol(), local_addr=("127.0.0.1", 0)
    )
    try:
        assert con._discovery_transport is not None
        protocol = Mock()
        protocol.get_publisher_id.return_value = UInt16(7)
        answered: asyncio.Future[tuple[tuple[str, int], UadpNetworkMessage]] = loop.create_future()

        def record(addr: tuple[str, int], msg: UadpNetworkMessage) -> None:
            if not answered.done():
                answered.set_result((addr, msg))

        protocol.send_uadp_to.side_effect = record
        con._protocol = protocol
        probe = UadpNetworkMessage(Payload=UadpDiscoveryProbe(ProbeType=Byte(1), InformationType=Byte(5)))
        sender_transport.sendto(probe.to_binary(), ("127.0.0.1", discovery_port))
        addr, msg = await asyncio.wait_for(answered, 5)
        assert addr == ("127.0.0.1", discovery_port)
        assert isinstance(msg.Payload, UadpDiscoveryAnnouncement)
        assert msg.Payload.AnnouncementType == Byte(4)
        assert msg.Payload.Connections[0].Name == String("DiscProbed")
    finally:
        sender_transport.close()
        await con.stop()


async def test_uadp_connection_discovery_listener_binds_discovery_address() -> None:
    """The discovery listener binds to the discovery address itself and not the
    wildcard address: a second wildcard socket on the same port would receive
    the connection's unicast datagrams instead of the data socket (Linux
    delivers them to the most recently bound socket when both have
    SO_REUSEADDR set)."""
    discovery_port = _free_udp_port()
    con = PubSubConnection.udp_uadp(
        "BindChecker",
        UInt16(7),
        UdpSettings(Url="opc.udp://127.0.0.1:0", DiscoveryAddr=("127.0.0.1", discovery_port)),
    )
    pubsub.PubSub.new(connections=[con])
    await con.start()
    try:
        assert con._discovery_transport is not None
        assert con._discovery_transport.get_extra_info("sockname") == ("127.0.0.1", discovery_port)
    finally:
        await con.stop()


async def test_uadp_connection_joins_discovery_group_on_data_socket_when_ports_match() -> None:
    """A multicast discovery address on the data port is joined on the data
    socket instead of listened to on a second socket: a socket cannot bind to
    the multicast group address, and a second socket on the shared port would
    shadow the data socket's unicast datagrams."""
    port = _free_udp_port()
    con = PubSubConnection.udp_uadp(
        "SharedPort",
        UInt16(7),
        UdpSettings(Url=f"opc.udp://127.0.0.1:{port}", DiscoveryAddr=("224.0.2.14", port)),
    )
    pubsub.PubSub.new(connections=[con])
    joins: list[tuple[socket.socket, str]] = []
    real_join = UdpSettings.join_multicast_group

    def record_join(self: UdpSettings, sock: socket.socket, group: str, interface: str | None = None) -> None:
        joins.append((sock, group))
        real_join(self, sock, group, interface)

    with patch.object(UdpSettings, "join_multicast_group", record_join):
        await con.start()
    try:
        assert con._discovery_transport is None
        assert [group for _, group in joins] == ["224.0.2.14"]
        assert joins[0][0].getsockname() == con._transport.get_extra_info("sockname")
    finally:
        await con.stop()


async def test_uadp_discovery_loop_survives_announcement_failures() -> None:
    """A failing announcement send is logged without killing the periodic
    announcement task; the next announcement is still attempted."""
    con = PubSubConnection.udp_uadp(
        "FlakyAnnouncer",
        UInt16(7),
        UdpSettings(Url="opc.udp://127.0.0.1:0", DiscoveryRate=1, DiscoveryAddr=("127.0.0.1", _free_udp_port())),
    )
    pubsub.PubSub.new(connections=[con])
    protocol = Mock()
    protocol.get_publisher_id.return_value = UInt16(7)
    second_attempt = asyncio.Event()
    sends = 0

    def flaky_send(addr: tuple[str, int], msg: UadpNetworkMessage) -> None:
        nonlocal sends
        sends += 1
        if sends == 2:
            second_attempt.set()
        raise OSError("send failed")

    protocol.send_uadp_to.side_effect = flaky_send
    await con.start()
    con._protocol = protocol
    try:
        assert con._announcement_task is not None
        # The first loop iteration failed; a second attempt proves the task
        # kept running after the failure.
        await asyncio.wait_for(second_attempt.wait(), 5)
        assert not con._announcement_task.done()
    finally:
        await con.stop()


def _chunk_test_data_value(i: int) -> DataValue:
    return DataValue(Variant.from_python(Int32(i)), StatusCode(UInt32(StatusCodes.Good)), None, None)


def _chunk_test_pds(name: String, field_count: int) -> pubsub.PublishedDataSet:
    meta = DataSetMeta.Create(
        name,
        dataset_fields=[
            pubsub.DataSetField.CreateScalar(String(f"F{i}"), VariantType.Int32) for i in range(field_count)
        ],
    )
    pds = pubsub.PublishedDataSet.Create(name, meta)
    pds.get_source().datasources[str(name)] = {f"F{i}": _chunk_test_data_value(i) for i in range(field_count)}
    return pds


async def test_uadp_writer_chunks_dataset_messages_that_exceed_max_network_message_size() -> None:
    """A DataSetMessage that does not fit into a single NetworkMessage must be
    split into chunks (Part 14 7.2.4.4.4, Tables 158/159): every NetworkMessage
    carries one UadpChunk whose payload header references the DataSetWriter."""
    sender = Mock()
    sender.get_publisher_id.return_value = UInt16(7)
    group = WriterGroup.new_uadp(
        name=String("Chunking group"),
        writer_group_id=UInt16(1),
        max_network_message_size=UInt32(48),
        writer=[DataSetWriter.new_uadp(String("CW"), String("Chunked"), UInt16(1), datavalue=True)],
    )
    pds = _chunk_test_pds(String("Chunked"), 4)
    ps = Mock()
    ps.get_published_dataset.return_value = pds

    await group._generate_uadp(sender, ps)

    msgs: list[UadpNetworkMessage] = sender.send_uadp.call_args[0][0]
    assert len(msgs) > 1
    chunks: list[tuple[int, bytes]] = []
    total_size: int | None = None
    message_numbers: list[int] = []
    for msg in msgs:
        assert isinstance(msg.Payload, UadpChunk)
        assert msg.DataSetPayloadHeader == [UInt16(1)]
        assert len(msg.to_binary()) <= 48
        assert msg.GroupHeader is not None
        assert msg.GroupHeader.NetworkMessageNo is not None
        message_numbers.append(int(msg.GroupHeader.NetworkMessageNo))
        if total_size is None:
            total_size = int(msg.Payload.TotalSize)
        else:
            assert int(msg.Payload.TotalSize) == total_size
        chunks.append((int(msg.Payload.ChunkOffset), msg.Payload.ChunkData))
    # NetworkMessageNumbers increment within the PublishingInterval (6.3.1.3.4)
    assert message_numbers == sorted(message_numbers)
    assert message_numbers[0] == 1
    # All chunks except the last one have the same size (Table 159)
    sizes = {len(data) for _, data in chunks[:-1]}
    assert len(sizes) == 1
    chunks.sort()
    offsets = [offset for offset, _ in chunks]
    size = len(chunks[0][1])
    # Offsets are the cumulative byte offsets of the fixed-size chunks
    assert offsets == [i * size for i in range(len(chunks))]
    data = b"".join(chunk for _, chunk in chunks)
    assert len(data) == total_size
    payload = _unpack_payload(Buffer(data), 1)
    assert isinstance(payload[0], UadpDataSetDataValue)
    assert [d.Value.Value for d in payload[0].Data] == [Int32(i) for i in range(4)]


def test_uadp_writer_splits_dataset_messages_across_network_messages() -> None:
    """DataSetMessages are packed into NetworkMessages up to
    MaxNetworkMessageSize; a message that does not fit into the current
    NetworkMessage starts the next one (Part 14 6.2.5.5)."""
    group = WriterGroup.new_uadp(name=String("Split group"), writer_group_id=UInt16(1))
    sender = Mock()
    sender.get_publisher_id.return_value = UInt16(7)
    msg_cfg = group.get_msg_cfg()
    assert isinstance(msg_cfg, ua.UadpWriterGroupMessageDataType)
    big = UadpDataSetDataValue(UadpDataSetMessageHeader(), [_chunk_test_data_value(i) for i in range(8)])
    small = UadpDataSetDataValue(UadpDataSetMessageHeader(), [_chunk_test_data_value(1)])
    # Measure the NetworkMessage overhead so that "big" fits into an empty
    # NetworkMessage but "big" + "small" provably does not.
    probe, _, _ = group._init_msg(sender, msg_cfg, 1)
    probe.Payload = [big]
    probe.DataSetPayloadHeader = [UInt16(1)]
    overhead = len(probe.to_binary()) - len(big.message_to_binary())
    group._cfg.MaxNetworkMessageSize = UInt32(overhead + len(big.message_to_binary()) + len(small.message_to_binary()))

    msgs = group._pack_uadp_messages(sender, msg_cfg, 1, [(UInt16(1), big), (UInt16(2), small)], False)

    assert len(msgs) == 2
    assert msgs[0].Payload == [big]
    assert msgs[1].Payload == [small]
    assert msgs[0].DataSetPayloadHeader == [UInt16(1)]
    assert msgs[1].DataSetPayloadHeader == [UInt16(2)]
    assert msgs[0].GroupHeader.NetworkMessageNo == UInt16(1)
    assert msgs[1].GroupHeader.NetworkMessageNo == UInt16(2)
    for msg in msgs:
        assert len(msg.to_binary()) <= int(group._cfg.MaxNetworkMessageSize)


def test_uadp_chunk_network_message_wire_format() -> None:
    """Hand-built wire vector for a chunked NetworkMessage (Part 14 Table 158,
    Table 159): the payload header is a single DataSetWriterId without the
    Count byte of the DataSetMessage payload header (Table 156); the chunk
    payload is MessageSequenceNumber, ChunkOffset, TotalSize, ChunkData."""
    msg = UadpNetworkMessage(
        Header=UadpHeader(PublisherId=UInt16(7)),
        DataSetPayloadHeader=[UInt16(3)],
        Payload=UadpChunk(
            MessageSequenceNo=UInt16(2),
            ChunkOffset=UInt32(4),
            TotalSize=UInt32(16),
            ChunkData=b"\xaa\xbb",
        ),
    )
    data = msg.to_binary()
    assert data == bytes.fromhex("d1 81 01 07 00 03 00 02 00 04 00 00 00 10 00 00 00 aa bb".replace(" ", ""))
    parsed = UadpNetworkMessage.from_binary(Buffer(data))
    assert isinstance(parsed.Payload, UadpChunk)
    assert parsed.Payload.MessageSequenceNo == UInt16(2)
    assert parsed.Payload.ChunkOffset == UInt32(4)
    assert parsed.Payload.TotalSize == UInt32(16)
    assert parsed.Payload.ChunkData == b"\xaa\xbb"
    assert parsed.DataSetPayloadHeader == [UInt16(3)]
    assert parsed.Header.PublisherId == UInt16(7)


async def test_uadp_reader_reassembles_chunked_dataset_messages() -> None:
    """A reader must reassemble chunks received across multiple NetworkMessages,
    possibly out of order, and discard an incomplete payload when the next
    MessageSequenceNumber arrives (Part 14 Table 159)."""

    class Recorder:
        values: ClassVar[list[pubsub.DataSetValue]] = []

        async def on_dataset_received(self, meta, fields):
            Recorder.values = fields

        async def on_state_change(self, meta, state):
            pass

    writer = DataSetWriter.new_uadp(String("Chunk source"), String("Chunked source"), UInt16(1), datavalue=True)
    pds = _chunk_test_pds(String("Chunked source"), 2)
    ds = await writer.generate_uadp_dataset(pds)
    assert isinstance(ds, UadpDataSetDataValue)
    payload = ds.message_to_binary()
    split = len(payload) // 2
    reader = DataSetReader.new(
        publisherId=Variant.from_python(UInt16(7)),
        writer_group_id=UInt16(1),
        dataset_writer_id=UInt16(1),
        meta=pds.dataset,
        subscribed=Recorder(),
        enabled=True,
    )
    group = ReaderGroup.new(name="Chunk reader group", reader=[reader])

    def chunk_msg(offset: int, data: bytes, total: int, sequence: int = 0) -> UadpNetworkMessage:
        return UadpNetworkMessage(
            Header=UadpHeader(PublisherId=UInt16(7)),
            GroupHeader=UadpGroupHeader(WriterGroupId=UInt16(1)),
            DataSetPayloadHeader=[UInt16(1)],
            Payload=UadpChunk(
                MessageSequenceNo=UInt16(sequence),
                ChunkOffset=UInt32(offset),
                TotalSize=UInt32(total),
                ChunkData=data,
            ),
        )

    # The second chunk arrives first and must not be dispatched on its own.
    second = UadpNetworkMessage.from_binary(Buffer(chunk_msg(split, payload[split:], len(payload)).to_binary()))
    await group.handle_msg(second)
    assert Recorder.values == []
    first = UadpNetworkMessage.from_binary(Buffer(chunk_msg(0, payload[:split], len(payload)).to_binary()))
    await group.handle_msg(first)
    assert [f.Value.Value.Value for f in Recorder.values] == [Int32(0), Int32(1)]

    # A new MessageSequenceNumber discards an incomplete previous payload.
    await group.handle_msg(chunk_msg(0, b"\x01\x02", 10))
    await group.handle_msg(chunk_msg(0, payload[:split], len(payload), sequence=1))
    assert len(Recorder.values) == 2  # no new dispatch, payload still incomplete
    await group.handle_msg(chunk_msg(split, payload[split:], len(payload), sequence=1))
    assert [f.Value.Value.Value for f in Recorder.values] == [Int32(0), Int32(1)]


def _chunk_group(subscribed_writer_id: int = 1) -> tuple[ReaderGroup, list[pubsub.DataSetValue]]:
    received: list[pubsub.DataSetValue] = []

    class Recorder:
        async def on_dataset_received(self, meta, fields):
            received.extend(fields)

        async def on_state_change(self, meta, state):
            pass

    reader = DataSetReader.new(
        publisherId=Variant.from_python(UInt16(7)),
        writer_group_id=UInt16(1),
        dataset_writer_id=UInt16(subscribed_writer_id),
        meta=DataSetMeta.Create(String("Chunk bounds")),
        subscribed=Recorder(),
        enabled=True,
    )
    group = ReaderGroup.new(name="Chunk bounds group", reader=[reader])
    return group, received


def _bounds_chunk_msg(
    offset: int, data: bytes, total: int, writer_id: int = 1, sequence: int = 0
) -> UadpNetworkMessage:
    return UadpNetworkMessage(
        Header=UadpHeader(PublisherId=UInt16(7)),
        GroupHeader=UadpGroupHeader(WriterGroupId=UInt16(1)),
        DataSetPayloadHeader=[UInt16(writer_id)],
        Payload=UadpChunk(
            MessageSequenceNo=UInt16(sequence),
            ChunkOffset=UInt32(offset),
            TotalSize=UInt32(total),
            ChunkData=data,
        ),
    )


async def test_uadp_reader_ignores_chunks_of_unsubscribed_dataset_writer() -> None:
    group, _ = _chunk_group()
    await group.handle_msg(_bounds_chunk_msg(0, b"\x01\x02", 10, writer_id=2))
    assert group._chunk_buffers == {}


async def test_uadp_reader_discards_chunk_with_invalid_total_size() -> None:
    group, _ = _chunk_group()
    await group.handle_msg(_bounds_chunk_msg(0, b"\x01\x02", 0))
    await group.handle_msg(_bounds_chunk_msg(0, b"\x01\x02", _CHUNK_TOTAL_SIZE_LIMIT + 1))
    assert group._chunk_buffers == {}


async def test_uadp_reader_discards_chunk_beyond_announced_total_size() -> None:
    group, _ = _chunk_group()
    await group.handle_msg(_bounds_chunk_msg(8, b"\x01\x02\x03\x04", 10))
    assert group._chunk_buffers == {}


async def test_uadp_reader_restarts_reassembly_when_total_size_changes() -> None:
    group, _ = _chunk_group()
    await group.handle_msg(_bounds_chunk_msg(0, b"\x01\x02", 10))
    await group.handle_msg(_bounds_chunk_msg(2, b"\x03\x04", 12))
    pending = next(iter(group._chunk_buffers.values()))
    assert pending.total_size == 12
    assert pending.parts == {2: b"\x03\x04"}


async def test_uadp_reader_bounds_pending_chunk_sets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("asyncua.pubsub.reader._CHUNK_PENDING_LIMIT", 2)
    group, _ = _chunk_group(0)
    for writer_id in range(1, 6):
        await group.handle_msg(_bounds_chunk_msg(0, b"\x01\x02", 10, writer_id=writer_id))
    assert len(group._chunk_buffers) == 2
    assert max(group._chunk_buffers, key=lambda key: key[2])[2] == UInt16(5)


async def test_uadp_reader_drops_incomplete_chunk_set_after_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("asyncua.pubsub.reader._CHUNK_TIMEOUT", 30.0)
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    group, _ = _chunk_group()
    await group.handle_msg(_bounds_chunk_msg(0, b"\x01\x02", 10))
    assert len(group._chunk_buffers) == 1
    clock[0] += 31.0
    await group.handle_msg(_bounds_chunk_msg(2, b"\x03\x04", 10))
    pending = next(iter(group._chunk_buffers.values()))
    assert pending.parts == {2: b"\x03\x04"}


async def test_uadp_chunks_carry_writer_id_without_group_payload_header() -> None:
    """A chunk NetworkMessage must reference the DataSetWriter in its payload
    header even when the group does not send payload headers (Part 14 Table
    158); a reader drops chunks without a payload header, so nothing would be
    delivered otherwise."""
    sender = Mock()
    sender.get_publisher_id.return_value = UInt16(7)
    group = WriterGroup.new_uadp(
        name=String("NoPayloadHeader group"),
        writer_group_id=UInt16(1),
        max_network_message_size=UInt32(48),
        writer=[DataSetWriter.new_uadp(String("CW"), String("Chunked"), UInt16(1), datavalue=True)],
        payload_header=False,
    )
    pds = _chunk_test_pds(String("Chunked"), 4)
    ps = Mock()
    ps.get_published_dataset.return_value = pds

    await group._generate_uadp(sender, ps)

    msgs: list[UadpNetworkMessage] = sender.send_uadp.call_args[0][0]
    assert len(msgs) > 1
    received: list[pubsub.DataSetValue] = []

    class Recorder:
        async def on_dataset_received(self, meta, fields):
            received.extend(fields)

        async def on_state_change(self, meta, state):
            pass

    reader = DataSetReader.new(
        publisherId=Variant.from_python(UInt16(7)),
        writer_group_id=UInt16(1),
        dataset_writer_id=UInt16(1),
        meta=pds.dataset,
        subscribed=Recorder(),
        enabled=True,
    )
    reader_group = ReaderGroup.new(name="NoPayloadHeader reader group", reader=[reader])
    for msg in msgs:
        assert msg.DataSetPayloadHeader == [UInt16(1)]
        await reader_group.handle_msg(UadpNetworkMessage.from_binary(Buffer(msg.to_binary())))
    assert [f.Value.Value.Value for f in received] == [Int32(i) for i in range(4)]


async def test_uadp_chunked_publish_replaces_stale_chunks_without_message_sequence_number() -> None:
    """Without a SequenceNumber in the DataSetMessage content mask, the writer
    must still give each publish its own chunk MessageSequenceNumber (Part 14
    Table 159); otherwise an incomplete first publish of the same size mixes
    with the second one and the subscriber receives stale values."""
    sender = Mock()
    sender.get_publisher_id.return_value = UInt16(7)
    writer = DataSetWriter.new_uadp(String("CW"), String("Chunked"), UInt16(1), datavalue=True)
    msg_settings = writer._cfg.MessageSettings
    assert isinstance(msg_settings, ua.UadpDataSetWriterMessageDataType)
    msg_settings.DataSetMessageContentMask &= ~ua.UadpDataSetMessageContentMask.SequenceNumber
    group = WriterGroup.new_uadp(
        name=String("NoSeqNo group"),
        writer_group_id=UInt16(1),
        max_network_message_size=UInt32(48),
        writer=[writer],
    )
    pds = _chunk_test_pds(String("Chunked"), 4)
    ps = Mock()
    ps.get_published_dataset.return_value = pds
    received: list[pubsub.DataSetValue] = []

    class Recorder:
        async def on_dataset_received(self, meta, fields):
            received.extend(fields)

        async def on_state_change(self, meta, state):
            pass

    reader = DataSetReader.new(
        publisherId=Variant.from_python(UInt16(7)),
        writer_group_id=UInt16(1),
        dataset_writer_id=UInt16(1),
        meta=pds.dataset,
        subscribed=Recorder(),
        enabled=True,
    )
    reader_group = ReaderGroup.new(name="NoSeqNo reader group", reader=[reader])

    await group._generate_uadp(sender, ps)
    msgs: list[UadpNetworkMessage] = sender.send_uadp.call_args[0][0]
    assert len(msgs) > 1
    # Lose the last chunk of the first publish.
    for msg in msgs[:-1]:
        await reader_group.handle_msg(UadpNetworkMessage.from_binary(Buffer(msg.to_binary())))
    assert received == []

    # A second publish of the same size delivers all of its chunks.
    pds.get_source().datasources["Chunked"] = {f"F{i}": _chunk_test_data_value(100 + i) for i in range(4)}
    await group._generate_uadp(sender, ps)
    msgs = sender.send_uadp.call_args[0][0]
    assert len(msgs) > 1
    for msg in msgs:
        await reader_group.handle_msg(UadpNetworkMessage.from_binary(Buffer(msg.to_binary())))
    assert [f.Value.Value.Value for f in received] == [Int32(100 + i) for i in range(4)]


async def test_uadp_reader_stop_clears_pending_chunks() -> None:
    group, _ = _chunk_group()
    await group.handle_msg(_bounds_chunk_msg(0, b"\x01\x02", 10))
    assert len(group._chunk_buffers) == 1
    await group.stop()
    assert group._chunk_buffers == {}
