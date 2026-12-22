"""
Implements Uadp Network Encoding defined in Part14 7.2
    Missing: RawDeltaFrame read
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import IntFlag
from typing import Protocol

from ..common.utils import Buffer
from ..ua import VariantType
from ..ua.ua_binary import (
    Primitives,
    pack_uatype,
    pack_uatype_array,
    struct_from_binary,
    struct_to_binary,
    to_binary,
    unpack_uatype,
    unpack_uatype_array,
)
from ..ua.uaerrors import UaError
from ..ua.uaprotocol_auto import PubSubConnectionDataType, VersionTime
from ..ua.uatypes import (
    Byte,
    Bytes,
    DataValue,
    DateTime,
    Guid,
    String,
    UInt16,
    UInt32,
    UInt64,
    Variant,
)

logger = logging.getLogger(__name__)


class MessageHeaderFlags(IntFlag):
    """
    Uadp Message flags See OPC Unified Architecture, Part 14 7.2.2.2.2
    """

    NONE = 0
    UADP_VERSION_BIT0 = 0b1  # 1.04 and 1.05 only define version 1.
    PUBLISHER_ID = (
        0b00010000  # If the PublisherId is enabled, the type of PublisherId is indicated in the ExtendedFlags1 field.
    )
    GROUP_HEADER = 0b00100000
    PAYLOAD_HEADER = 0b01000000
    EXTENDED_FLAGS_1 = 0b10000000
    # FlagsExtend1, bits 0-2 select the PublisherId type (Part 14 Table 154):
    # 000 Byte (the default when ExtendedFlags1 is omitted), 001 UInt16,
    # 010 UInt32, 011 UInt64, 100 String, 101-111 reserved.
    PUBLISHER_ID_TYPE_MASK = 0b0000011100000000
    PUBLISHER_ID_UINT16 = 0b0000000100000000
    PUBLISHER_ID_UINT32 = 0b0000001000000000
    PUBLISHER_ID_UINT64 = 0b0000001100000000
    PUBLISHER_ID_STRING = 0b0000010000000000
    DATACLASS_SET = 0b0000100000000000
    SECURITY_MODE = 0b0001000000000000
    TIMESTAMP = 0b0010000000000000
    PICO_SECONDS = 0b0100000000000000
    EXTENDED_FLAGS_2 = 0b1000000000000000
    # FlagsExtend2 (Part 14 Table 154): bit 0 Chunk, bit 1 PromotedFields,
    # bits 2-4 UADP NetworkMessage type, bit 5 ActionHeader, bits 6-7 reserved.
    CHUNK = 0b000010000000000000000
    PROMOTEDFIELDS = 0b000100000000000000000  # Promoted fields can only be sent if the NetworkMessage contains only one DataSetMessage.
    NETWORK_MESSAGE_TYPE_MASK = 0x1C0000  # bits 2-4 of ExtendedFlags2
    ACTION_HEADER = 0x200000  # bit 5 of ExtendedFlags2
    RESERVED_EXT_FLAGS_2 = 0xC00000  # bits 6-7 of ExtendedFlags2


# Values of the 3-bit UADP NetworkMessage type field (Part 14 Table 154).
UADP_NETWORK_MESSAGE_TYPE_DATASET = 0
UADP_NETWORK_MESSAGE_TYPE_DISCOVERY_PROBE = 1
UADP_NETWORK_MESSAGE_TYPE_DISCOVERY_ANNOUNCEMENT = 2
# Shift of the type field within the flag word (bits 2-4 of ExtendedFlags2).
UADP_NETWORK_MESSAGE_TYPE_SHIFT = 18

# Discovery announcement types defined in Part 14 Table 168; 0 and values
# above 6 are reserved and must be rejected.
UADP_ANNOUNCEMENT_TYPES = frozenset(range(1, 7))
UADP_ANNOUNCEMENT_TYPE_CONNECTION_CONFIG = 4


class MessageGroupHeaderFlags(IntFlag):
    """
    Uadp group header flags See OPC Unified Architecture, Part 14 7.2.2.2.2
    """

    WRITER_GROUP_ID = 0b0001
    GROUP_VERSION = 0b0010
    NETWORK_MESSAGE_NUMBER = 0b0100
    SEQUENCE_NUMBER = 0b1000


class MessageDataSetFlags(IntFlag):
    """
    Uadp dataset header flags See OPC Unified Architecture, Part 14 7.2.2.3.2
    """

    # Byte 1
    VALID = 0b00000001
    RAW_DATA = 0b00000010
    DATA_VALUE = 0b00000100
    SEQUENCE_NUMBER = 0b00001000
    STATUS = 0b00010000
    CFG_MAJOR_VERSION = 0b00100000
    CFG_MINOR_VERSION = 0b01000000
    FLAGS2 = 0b10000000
    # EncodingFlags bits 1-2 (Part 14 Table 162): 00 Variant, 01 RawData,
    # 10 DataValue, 11 reserved.
    FIELD_ENCODING_RESERVED = 0b00000110
    # Byte 2
    # DataSetFlags2 bits 0-3 select the DataSetMessage type (Part 14 Table 163):
    # 0000 KeyFrame, 0001 DeltaFrame, 0010 Event, 0011 KeepAlive, 0101/0110
    # Action, all other values reserved. Bits 6-7 are reserved.
    DATA_SET_MESSAGE_TYPE_MASK = 0b0000111100000000
    DATA_SET_FLAGS_2_RESERVED = 0b1100000000000000
    DATA_SET_MESSAGE_TYPE_KEY_FRAME = 0b0000000000000000
    DATA_SET_MESSAGE_TYPE_DELTA = 0b0000000100000000
    DATA_SET_MESSAGE_TYPE_EVENT = 0b0000001000000000
    DELTA_FRAME = 0b0000000100000000
    EVENT = 0b0000001000000000
    KEEP_ALIVE = 0b0000001100000000
    TIMESTAMP = 0b0001000000000000
    PICOSECONDS = 0b0010000000000000


@dataclass
class UadpHeader:
    """
    Header of an Uadp  Message
    """

    PublisherId: Byte | UInt16 | UInt32 | UInt64 | String | None = None
    DataSetClassId: Guid | None = None

    def to_binary(self, flags: MessageHeaderFlags) -> bytes:
        b = []
        if self.PublisherId is not None:
            flags |= MessageHeaderFlags.PUBLISHER_ID
            if isinstance(self.PublisherId, UInt16):
                flags |= MessageHeaderFlags.PUBLISHER_ID_UINT16
            elif isinstance(self.PublisherId, UInt32):
                flags |= MessageHeaderFlags.PUBLISHER_ID_UINT32
            elif isinstance(self.PublisherId, UInt64):
                flags |= MessageHeaderFlags.PUBLISHER_ID_UINT64
            elif isinstance(self.PublisherId, String):
                flags |= MessageHeaderFlags.PUBLISHER_ID_STRING
        if self.DataSetClassId is not None:
            flags |= MessageHeaderFlags.DATACLASS_SET
        if flags > 0xFF:
            flags |= MessageHeaderFlags.EXTENDED_FLAGS_1
            if flags > 0xFFFF:
                flags |= MessageHeaderFlags.EXTENDED_FLAGS_2
                b.append(Primitives.UInt16.pack(flags & 0xFFFF))
                b.append(Primitives.Byte.pack(flags >> 16))
            else:
                b.append(Primitives.UInt16.pack(flags))
        else:
            b.append(Primitives.Byte.pack(flags))
        if self.PublisherId is not None:
            if isinstance(self.PublisherId, UInt16):
                b.append(Primitives.UInt16.pack(self.PublisherId))
            elif isinstance(self.PublisherId, UInt32):
                b.append(Primitives.UInt32.pack(self.PublisherId))
            elif isinstance(self.PublisherId, UInt64):
                b.append(Primitives.UInt64.pack(self.PublisherId))
            elif isinstance(self.PublisherId, String):
                b.append(Primitives.String.pack(self.PublisherId))
            else:
                b.append(Primitives.Byte.pack(self.PublisherId))
        if self.DataSetClassId is not None:
            b.append(Primitives.Guid.pack(self.DataSetClassId))
        return b"".join(b)

    @staticmethod
    def from_binary(data: Buffer) -> tuple[MessageHeaderFlags, UadpHeader]:
        header = UadpHeader()
        flags = MessageHeaderFlags(Primitives.Byte.unpack(data))
        if MessageHeaderFlags.EXTENDED_FLAGS_1 in flags:
            flags |= MessageHeaderFlags(Primitives.Byte.unpack(data) << 8)
            if MessageHeaderFlags.EXTENDED_FLAGS_2 in flags:
                flags |= MessageHeaderFlags(Primitives.Byte.unpack(data) << 16)
        if MessageHeaderFlags.PUBLISHER_ID in flags:
            # Decode the complete 3-bit type field of ExtendedFlags1 (Part 14
            # Table 154); testing single bits would overlap the type values.
            publisher_id_type = (int(flags) & MessageHeaderFlags.PUBLISHER_ID_TYPE_MASK) >> 8
            if publisher_id_type == 0b001:
                header.PublisherId = UInt16(Primitives.UInt16.unpack(data))
            elif publisher_id_type == 0b010:
                header.PublisherId = UInt32(Primitives.UInt32.unpack(data))
            elif publisher_id_type == 0b011:
                header.PublisherId = UInt64(Primitives.UInt64.unpack(data))
            elif publisher_id_type == 0b100:
                # Wrap in String so the decoded id keeps its type and can be
                # re-encoded; a plain str would not match the type-flag checks.
                header.PublisherId = String(Primitives.String.unpack(data))
            elif publisher_id_type > 0b100:
                # Reserved type values: the receiver shall skip the message.
                raise UaError(f"Reserved UADP PublisherId type 0b{publisher_id_type:03b} in NetworkMessage header")
            else:
                header.PublisherId = Byte(Primitives.Byte.unpack(data))
        if MessageHeaderFlags.DATACLASS_SET in flags:
            header.DataSetClassId = Primitives.Guid.unpack(data)
        return flags, header


@dataclass
class UadpChunk:
    MessageSequenceNo: UInt16 = field(default_factory=lambda: UInt16(0))
    ChunkOffset: UInt32 = field(default_factory=lambda: UInt32(0))
    TotalSize: UInt32 = field(default_factory=lambda: UInt32(0))
    ChunkData: Bytes = field(default_factory=lambda: Bytes(b""))

    def to_binary(self) -> bytes:
        b: list[bytes] = []
        b.append(Primitives.UInt16.pack(self.MessageSequenceNo))
        b.append(Primitives.UInt32.pack(self.ChunkOffset))
        b.append(Primitives.UInt32.pack(self.TotalSize))
        b.append(self.ChunkData)
        return b"".join(b)

    @staticmethod
    def from_binary(data: Buffer) -> UadpChunk:
        chunk = UadpChunk()
        chunk.MessageSequenceNo = Primitives.UInt16.unpack(data)
        chunk.ChunkOffset = Primitives.UInt32.unpack(data)
        chunk.TotalSize = Primitives.UInt32.unpack(data)
        chunk.ChunkData = data.read(len(data))
        return chunk


@dataclass
class UadpGroupHeader:
    """
    Header of group part of an uadp message
    """

    WriterGroupId: UInt16 | None = None
    GroupVersion: VersionTime | None = None
    NetworkMessageNo: UInt16 | None = None
    SequenceNo: UInt16 | None = None

    def to_bytes(self) -> bytes:
        flags = MessageGroupHeaderFlags(0)
        if self.WriterGroupId is not None:
            flags |= MessageGroupHeaderFlags.WRITER_GROUP_ID
        if self.GroupVersion is not None:
            flags |= MessageGroupHeaderFlags.GROUP_VERSION
        if self.NetworkMessageNo is not None:
            flags |= MessageGroupHeaderFlags.NETWORK_MESSAGE_NUMBER
        if self.SequenceNo is not None:
            flags |= MessageGroupHeaderFlags.SEQUENCE_NUMBER
        b = []
        b.append(Primitives.Byte.pack(flags))
        if self.WriterGroupId is not None:
            b.append(Primitives.UInt16.pack(self.WriterGroupId))
        if self.GroupVersion is not None:
            b.append(Primitives.UInt32.pack(self.GroupVersion))
        if self.NetworkMessageNo is not None:
            b.append(Primitives.UInt16.pack(self.NetworkMessageNo))
        if self.SequenceNo is not None:
            b.append(Primitives.UInt16.pack(self.SequenceNo))
        return b"".join(b)

    @staticmethod
    def from_binary(data: Buffer) -> UadpGroupHeader:
        gp = UadpGroupHeader()
        flags = MessageGroupHeaderFlags(Primitives.Byte.unpack(data))
        if MessageGroupHeaderFlags.WRITER_GROUP_ID in flags:
            gp.WriterGroupId = Primitives.UInt16.unpack(data)
        if MessageGroupHeaderFlags.GROUP_VERSION in flags:
            gp.GroupVersion = Primitives.UInt32.unpack(data)
        if MessageGroupHeaderFlags.NETWORK_MESSAGE_NUMBER in flags:
            gp.NetworkMessageNo = Primitives.UInt16.unpack(data)
        if MessageGroupHeaderFlags.SEQUENCE_NUMBER in flags:
            gp.SequenceNo = Primitives.UInt16.unpack(data)
        return gp


@dataclass
class UadpDataSetMessageHeader:
    Valid: bool = True
    SequenceNo: UInt16 | None = None
    Timestamp: DateTime | None = None
    PicoSeconds: UInt16 | None = None
    Status: UInt16 | None = None
    CfgMajorVersion: VersionTime | None = None
    CfgMinorVersion: VersionTime | None = None

    def to_binary(self, flags: MessageDataSetFlags) -> bytes:
        if self.Valid:
            flags |= MessageDataSetFlags.VALID
        if self.SequenceNo is not None:
            flags |= MessageDataSetFlags.SEQUENCE_NUMBER
        if self.Timestamp is not None:
            flags |= MessageDataSetFlags.TIMESTAMP
        if self.PicoSeconds is not None:
            flags |= MessageDataSetFlags.PICOSECONDS
        if self.Status is not None:
            flags |= MessageDataSetFlags.STATUS
        if self.CfgMajorVersion is not None:
            flags |= MessageDataSetFlags.CFG_MAJOR_VERSION
        if self.CfgMinorVersion is not None:
            flags |= MessageDataSetFlags.CFG_MINOR_VERSION
        b = []
        if flags > 0xFF:
            flags |= MessageDataSetFlags.FLAGS2
            b.append(Primitives.UInt16.pack(flags))
        else:
            b.append(Primitives.Byte.pack(flags))
        if self.SequenceNo is not None:
            b.append(Primitives.UInt16.pack(self.SequenceNo))
        if self.Timestamp is not None:
            b.append(Primitives.DateTime.pack(self.Timestamp))
        if self.PicoSeconds is not None:
            b.append(Primitives.UInt16.pack(self.PicoSeconds))
        if self.Status is not None:
            b.append(Primitives.UInt16.pack(self.Status))
        if self.CfgMajorVersion is not None:
            b.append(Primitives.UInt32.pack(self.CfgMajorVersion))
        if self.CfgMinorVersion is not None:
            b.append(Primitives.UInt32.pack(self.CfgMinorVersion))
        return b"".join(b)

    @staticmethod
    def from_binary(data: Buffer) -> tuple[MessageDataSetFlags, UadpDataSetMessageHeader]:
        header = UadpDataSetMessageHeader()
        flags = MessageDataSetFlags(Primitives.Byte.unpack(data))
        if MessageDataSetFlags.FLAGS2 in flags:
            flags |= MessageDataSetFlags(Primitives.Byte.unpack(data) << 8)
        if MessageDataSetFlags.VALID in flags:
            header.Valid = True
        if MessageDataSetFlags.SEQUENCE_NUMBER in flags:
            header.SequenceNo = Primitives.UInt16.unpack(data)
        if MessageDataSetFlags.TIMESTAMP in flags:
            d = Primitives.DateTime.unpack(data)
            header.Timestamp = DateTime(
                d.year, d.month, d.day, d.hour, d.minute, d.second, d.microsecond, d.tzinfo, fold=d.fold
            )
        if MessageDataSetFlags.PICOSECONDS in flags:
            header.PicoSeconds = Primitives.UInt16.unpack(data)
        if MessageDataSetFlags.STATUS in flags:
            header.Status = Primitives.UInt16.unpack(data)
        if MessageDataSetFlags.CFG_MAJOR_VERSION in flags:
            header.CfgMajorVersion = Primitives.UInt32.unpack(data)
        if MessageDataSetFlags.CFG_MINOR_VERSION in flags:
            header.CfgMinorVersion = Primitives.UInt32.unpack(data)
        return flags, header


@dataclass
class UadpDiscoveryProbe:
    """UADP Discovery Probe NetworkMessage payload (Part 14 §7.2.4.6.12, Tables 178-182)."""

    ProbeType: Byte = field(default_factory=lambda: Byte(1))
    InformationType: Byte | None = None
    DataSetWriterIds: list[UInt16] = field(default_factory=list)
    WriterGroupId: UInt16 = field(default_factory=lambda: UInt16(0))
    IncludeWriterGroups: bool = True
    IncludeDataSetWriters: bool = True
    TransportProfileUris: list[String] = field(default_factory=list)

    def to_binary(self) -> bytes:
        probe_type = int(self.ProbeType)
        if probe_type not in (1, 2):
            raise UaError(f"Reserved UADP Discovery probe type {probe_type}")
        b = [Primitives.Byte.pack(self.ProbeType)]
        if probe_type == 2:
            # FindApplications carries no additional fields (Table 178).
            return b"".join(b)
        info = self.InformationType
        if info is None or int(info) not in range(1, 6):
            raise UaError(f"Missing or reserved UADP publisher information type {info}")
        b.append(Primitives.Byte.pack(info))
        if int(info) in (2, 3):
            b.append(pack_uatype_array(VariantType.UInt16, [int(i) for i in self.DataSetWriterIds]))
        elif int(info) == 4:
            b.append(Primitives.UInt16.pack(self.WriterGroupId))
            b.append(Primitives.Boolean.pack(self.IncludeDataSetWriters))
        elif int(info) == 5:
            b.append(pack_uatype_array(VariantType.String, [str(u) for u in self.TransportProfileUris]))
            b.append(Primitives.Boolean.pack(self.IncludeWriterGroups))
            b.append(Primitives.Boolean.pack(self.IncludeDataSetWriters))
        return b"".join(b)

    @staticmethod
    def from_binary(data: Buffer) -> UadpDiscoveryProbe:
        probe = UadpDiscoveryProbe()
        probe.ProbeType = Byte(Primitives.Byte.unpack(data))
        probe_type = int(probe.ProbeType)
        if probe_type == 2:
            return probe
        if probe_type != 1:
            # Table 178: probe type 0 and values above 2 are reserved.
            raise UaError(f"Reserved UADP Discovery probe type {probe_type}")
        probe.InformationType = Byte(Primitives.Byte.unpack(data))
        info = int(probe.InformationType)
        if info not in range(1, 6):
            # Table 179: information type 0 is reserved, values above 5 undefined.
            raise UaError(f"Reserved UADP publisher information type {info}")
        if info in (2, 3):
            ids = unpack_uatype_array(VariantType.UInt16, data)
            probe.DataSetWriterIds = [UInt16(i) for i in ids or ()]
        elif info == 4:
            probe.WriterGroupId = UInt16(Primitives.UInt16.unpack(data))
            probe.IncludeDataSetWriters = bool(Primitives.Boolean.unpack(data))
        elif info == 5:
            uris = unpack_uatype_array(VariantType.String, data)
            probe.TransportProfileUris = [String(u) for u in uris or ()]
            probe.IncludeWriterGroups = bool(Primitives.Boolean.unpack(data))
            probe.IncludeDataSetWriters = bool(Primitives.Boolean.unpack(data))
        return probe


@dataclass
class UadpDiscoveryAnnouncement:
    """UADP Discovery Announcement NetworkMessage payload (Part 14 §7.2.4.6.3, Table 168)."""

    AnnouncementType: Byte = field(default_factory=lambda: Byte(1))
    SequenceNumber: UInt16 = field(default_factory=lambda: UInt16(0))
    Connections: list[PubSubConnectionDataType] = field(default_factory=list)


@dataclass
class DeltaVariant:
    No: UInt16 = field(default_factory=lambda: UInt16(0))
    Value: Variant = field(default_factory=Variant)


@dataclass
class DeltaDataValue:
    No: UInt16 = field(default_factory=lambda: UInt16(0))
    Value: DataValue = field(default_factory=DataValue)


@dataclass
class DeltaRaw:
    No: UInt16 = field(default_factory=lambda: UInt16(0))
    Value: bytes = b""


@dataclass
class UadpDataSetDeltaVariant:
    Header: UadpDataSetMessageHeader = field(default_factory=UadpDataSetMessageHeader)
    Data: list[DeltaVariant] = field(default_factory=list)

    def message_to_binary(self) -> bytes:
        b = []
        b.append(self.Header.to_binary(MessageDataSetFlags.DELTA_FRAME))
        b.append(Primitives.UInt16.pack(len(self.Data)))
        for value in self.Data:
            b.append(struct_to_binary(value))
        return b"".join(b)

    @staticmethod
    def message_from_binary(header: UadpDataSetMessageHeader, data: Buffer, size: int) -> UadpDataSetMessage:
        Data = [struct_from_binary(DeltaVariant, data) for _ in range(Primitives.UInt16.unpack(data))]
        return UadpDataSetDeltaVariant(header, Data)


@dataclass
class UadpDataSetDeltaDataValue:
    Header: UadpDataSetMessageHeader = field(default_factory=UadpDataSetMessageHeader)
    Data: list[DeltaDataValue] = field(default_factory=list)

    def message_to_binary(self) -> bytes:
        b = []
        b.append(self.Header.to_binary(MessageDataSetFlags.DELTA_FRAME | MessageDataSetFlags.DATA_VALUE))
        b.append(Primitives.UInt16.pack(len(self.Data)))
        for value in self.Data:
            b.append(struct_to_binary(value))
        return b"".join(b)

    @staticmethod
    def message_from_binary(header: UadpDataSetMessageHeader, data: Buffer, size: int) -> UadpDataSetMessage:
        Data = [struct_from_binary(DeltaDataValue, data) for _ in range(Primitives.UInt16.unpack(data))]
        return UadpDataSetDeltaDataValue(header, Data)


@dataclass
class UadpDataSetDeltaRaw:
    Header: UadpDataSetMessageHeader = field(default_factory=UadpDataSetMessageHeader)
    Data: list[DeltaRaw] = field(default_factory=list)

    def message_to_binary(self) -> bytes:
        raise UaError("UADP DeltaFrames with RawData encoding are not supported")

    @staticmethod
    def message_from_binary(header: UadpDataSetMessageHeader, data: Buffer, size: int) -> UadpDataSetMessage:
        raise UaError("UADP DeltaFrames with RawData encoding are not supported")


@dataclass
class UadpDataSetVariant:
    Header: UadpDataSetMessageHeader = field(default_factory=UadpDataSetMessageHeader)
    Data: list[Variant] = field(default_factory=list)

    def message_to_binary(self) -> bytes:
        b = []
        b.append(self.Header.to_binary(MessageDataSetFlags(0)))
        b.append(Primitives.UInt16.pack(len(self.Data)))
        for value in self.Data:
            b.append(pack_uatype(VariantType.Variant, value))
        return b"".join(b)

    @staticmethod
    def message_from_binary(header: UadpDataSetMessageHeader, data: Buffer, size: int) -> UadpDataSetMessage:
        Data = [unpack_uatype(VariantType.Variant, data) for _ in range(Primitives.UInt16.unpack(data))]
        return UadpDataSetVariant(header, Data)


@dataclass
class UadpDataSetDataValue:
    Header: UadpDataSetMessageHeader = field(default_factory=UadpDataSetMessageHeader)
    Data: list[DataValue] = field(default_factory=list)

    def message_to_binary(self) -> bytes:
        b = []
        b.append(self.Header.to_binary(MessageDataSetFlags.DATA_VALUE))
        b.append(Primitives.UInt16.pack(len(self.Data)))
        for value in self.Data:
            b.append(to_binary(DataValue, value))
        return b"".join(b)

    @staticmethod
    def message_from_binary(header: UadpDataSetMessageHeader, data: Buffer, size: int) -> UadpDataSetMessage:
        Data = [struct_from_binary(DataValue, data) for _ in range(Primitives.UInt16.unpack(data))]
        return UadpDataSetDataValue(header, Data)


@dataclass
class UadpDataSetRaw:
    Header: UadpDataSetMessageHeader = field(default_factory=UadpDataSetMessageHeader)
    Data: bytes = b""  # NOTE: could use field(default_factory=list) if we knew the field layout

    def message_to_binary(self) -> bytes:
        return b"".join([self.Header.to_binary(MessageDataSetFlags.RAW_DATA), self.Data])

    @staticmethod
    def message_from_binary(header: UadpDataSetMessageHeader, data: Buffer, size: int) -> UadpDataSetMessage:
        return UadpDataSetRaw(header, data.read(size))


@dataclass
class UadpDataSetKeepAlive:
    Header: UadpDataSetMessageHeader = field(default_factory=UadpDataSetMessageHeader)

    def message_to_binary(self) -> bytes:
        return self.Header.to_binary(MessageDataSetFlags.KEEP_ALIVE)

    @staticmethod
    def message_from_binary(header: UadpDataSetMessageHeader, data: Buffer, size: int) -> UadpDataSetMessage:
        return UadpDataSetKeepAlive(header)


# @dataclass
class UadpDataSetMessage(Protocol):
    Header: UadpDataSetMessageHeader

    def message_to_binary(self) -> bytes:
        raise NotImplementedError("UadpDataSetMessage is a abstract class")

    @staticmethod
    def message_from_binary(header: UadpDataSetMessageHeader, data: Buffer, size: int) -> UadpDataSetMessage:
        raise NotImplementedError("UadpDataSetMessage is a abstract class")


@dataclass
class UadpDataSetSkipped:
    """
    Placeholder for a DataSetMessage skipped while decoding, e.g. an unsupported
    Event message. It keeps the DataSetWriterId and size positions aligned with
    the other DataSetMessages of the NetworkMessage (Part 14 Table 154); the
    skipped content is discarded, so it cannot be re-encoded.
    """

    Header: UadpDataSetMessageHeader = field(default_factory=UadpDataSetMessageHeader)

    def message_to_binary(self) -> bytes:
        raise UaError("A skipped DataSetMessage cannot be re-encoded")

    @staticmethod
    def message_from_binary(header: UadpDataSetMessageHeader, data: Buffer, size: int) -> UadpDataSetMessage:
        raise UaError("A skipped DataSetMessage cannot be decoded")


def _pack_payload(msgs: list[UadpDataSetMessage], has_payload_header: bool) -> bytes:
    b = []
    for msg in msgs:
        b.append(msg.message_to_binary())
    if has_payload_header and len(msgs) > 1:
        # Sizes is omitted if count is 1 *OR* payload header was omitted.
        sizes = [len(m.message_to_binary()) for m in msgs]
        b_sizes = [Primitives.UInt16.pack(sz) for sz in sizes]
        b = b_sizes + b
    return b"".join(b)


def _unpack_payload(data: Buffer, payload_header_count: int | None) -> list[UadpDataSetMessage]:
    """
    Unpack (at least one) DataSet payload.

    Unsupported DataSetMessages are skipped; their positions are kept as
    UadpDataSetSkipped placeholders so the DataSetWriterId alignment is
    preserved.
    """
    sizes: list[int] = []
    payload: list[UadpDataSetMessage] = []
    if payload_header_count and payload_header_count > 1:
        # Sizes is omitted if count is 1 *OR* payload header was omitted.
        for _ in range(payload_header_count):
            sizes.append(Primitives.UInt16.unpack(data))
    else:
        # FIXME: For now, we assume one DataSetMessage if payload header was omitted.
        sizes.append(len(data))
    for size in sizes:
        header_len = len(data)
        flags, header = UadpDataSetMessageHeader.from_binary(data)
        header_len -= len(data)
        # HACK because RawData-encoded Data Key frames are not self-describing
        # This is only required for UadpDataSetRaw (I think), but we do it for all for the Protocol
        data_size = size - header_len
        if data_size < 0:
            raise UaError(f"UADP DataSetMessage declares size {size}, smaller than its {header_len}-byte header")
        if (int(flags) & int(MessageDataSetFlags.FIELD_ENCODING_RESERVED)) == int(
            MessageDataSetFlags.FIELD_ENCODING_RESERVED
        ):
            raise UaError("Reserved field encoding in UADP DataSetMessage header")
        if int(flags) & int(MessageDataSetFlags.DATA_SET_FLAGS_2_RESERVED):
            raise UaError("Reserved bits set in UADP DataSetFlags2")
        message_type = int(flags) & int(MessageDataSetFlags.DATA_SET_MESSAGE_TYPE_MASK)
        if message_type == int(MessageDataSetFlags.KEEP_ALIVE):
            payload.append(UadpDataSetKeepAlive.message_from_binary(header, data, data_size))
        elif message_type == int(MessageDataSetFlags.DATA_SET_MESSAGE_TYPE_EVENT):
            logger.warning("UADP Event messages are not supported, skipping DataSetMessage")
            data.skip(data_size)
            payload.append(UadpDataSetSkipped(Header=header))
            continue
        elif message_type in (
            int(MessageDataSetFlags.DATA_SET_MESSAGE_TYPE_KEY_FRAME),
            int(MessageDataSetFlags.DATA_SET_MESSAGE_TYPE_DELTA),
        ):
            if MessageDataSetFlags.RAW_DATA in flags:
                if MessageDataSetFlags.DELTA_FRAME in flags:
                    payload.append(UadpDataSetDeltaRaw.message_from_binary(header, data, data_size))
                else:
                    payload.append(UadpDataSetRaw.message_from_binary(header, data, data_size))
            elif MessageDataSetFlags.DATA_VALUE in flags:
                if MessageDataSetFlags.DELTA_FRAME in flags:
                    payload.append(UadpDataSetDeltaDataValue.message_from_binary(header, data, data_size))
                else:
                    payload.append(UadpDataSetDataValue.message_from_binary(header, data, data_size))
            else:
                if MessageDataSetFlags.DELTA_FRAME in flags:
                    payload.append(UadpDataSetDeltaVariant.message_from_binary(header, data, data_size))
                else:
                    payload.append(UadpDataSetVariant.message_from_binary(header, data, data_size))
        else:
            raise UaError(f"Reserved UADP DataSetMessage type 0b{message_type:04b} in DataSetMessage header")
    return payload


@dataclass
class UadpNetworkMessage:
    """
    Network Message for UADP
    """

    Header: UadpHeader = field(default_factory=UadpHeader)
    GroupHeader: UadpGroupHeader | None = None
    DataSetPayloadHeader: list[UInt16] = field(default_factory=list)
    Timestamp: DateTime | None = None
    PicoSeconds: UInt16 | None = None
    PromotedFields: list[Variant] = field(default_factory=list)
    Payload: list[UadpDataSetMessage] | UadpDiscoveryProbe | UadpDiscoveryAnnouncement | UadpChunk = field(
        default_factory=list
    )

    def to_binary(self) -> bytes:
        flags = MessageHeaderFlags.NONE
        flags |= MessageHeaderFlags.UADP_VERSION_BIT0
        if self.GroupHeader is not None:
            flags |= MessageHeaderFlags.GROUP_HEADER
        if self.DataSetPayloadHeader:
            flags |= MessageHeaderFlags.PAYLOAD_HEADER
        if self.Timestamp is not None:
            flags |= MessageHeaderFlags.TIMESTAMP
        if self.PicoSeconds is not None:
            flags |= MessageHeaderFlags.PICO_SECONDS
        if self.PromotedFields:
            flags |= MessageHeaderFlags.PROMOTEDFIELDS
        if isinstance(self.Payload, UadpDiscoveryProbe):
            flags |= MessageHeaderFlags(UADP_NETWORK_MESSAGE_TYPE_DISCOVERY_PROBE << UADP_NETWORK_MESSAGE_TYPE_SHIFT)
        elif isinstance(self.Payload, UadpDiscoveryAnnouncement):
            flags |= MessageHeaderFlags(
                UADP_NETWORK_MESSAGE_TYPE_DISCOVERY_ANNOUNCEMENT << UADP_NETWORK_MESSAGE_TYPE_SHIFT
            )
        elif isinstance(self.Payload, UadpChunk):
            flags |= MessageHeaderFlags.CHUNK
        b = []
        b.append(self.Header.to_binary(flags))
        if self.GroupHeader is not None:
            b.append(self.GroupHeader.to_bytes())
        if self.DataSetPayloadHeader:
            b.append(Primitives.Byte.pack(len(self.DataSetPayloadHeader)))
            for ds in self.DataSetPayloadHeader:
                b.append(Primitives.UInt16.pack(ds))
        if self.Timestamp is not None:
            b.append(Primitives.DateTime.pack(self.Timestamp))
        if self.PicoSeconds is not None:
            b.append(Primitives.UInt16.pack(self.PicoSeconds))
        if self.PromotedFields:
            b.append(Primitives.UInt16.pack(len(self.PromotedFields)))
            for promoted in self.PromotedFields:
                b.append(pack_uatype(VariantType.Variant, promoted))
        if isinstance(self.Payload, UadpDiscoveryProbe):
            b.append(self.Payload.to_binary())
        elif isinstance(self.Payload, UadpDiscoveryAnnouncement):
            b.append(Primitives.Byte.pack(self.Payload.AnnouncementType))
            b.append(Primitives.UInt16.pack(self.Payload.SequenceNumber))
            if int(self.Payload.AnnouncementType) == UADP_ANNOUNCEMENT_TYPE_CONNECTION_CONFIG:
                # Table 174: the PubSubConnections are encoded as an Array with
                # the number of elements as Int32.
                b.append(Primitives.Int32.pack(len(self.Payload.Connections)))
                for conn in self.Payload.Connections:
                    b.append(struct_to_binary(conn))
        elif isinstance(self.Payload, UadpChunk):
            b.append(self.Payload.to_binary())
        else:
            b.append(_pack_payload(self.Payload, bool(self.DataSetPayloadHeader)))
        return b"".join(b)

    @staticmethod
    def from_binary(data: Buffer) -> UadpNetworkMessage:
        msg = UadpNetworkMessage()
        flags, msg.Header = UadpHeader.from_binary(data)
        if MessageHeaderFlags.SECURITY_MODE in flags:
            raise UaError("UADP messages with a SecurityHeader are not supported")
        if MessageHeaderFlags.ACTION_HEADER in flags:
            raise UaError("UADP messages with an ActionHeader are not supported")
        if int(flags) & int(MessageHeaderFlags.RESERVED_EXT_FLAGS_2):
            raise UaError("Reserved bits set in UADP ExtendedFlags2")
        message_type = (
            int(flags) & int(MessageHeaderFlags.NETWORK_MESSAGE_TYPE_MASK)
        ) >> UADP_NETWORK_MESSAGE_TYPE_SHIFT
        if message_type == UADP_NETWORK_MESSAGE_TYPE_DISCOVERY_PROBE:
            msg.Payload = UadpDiscoveryProbe.from_binary(data)
            return msg
        if message_type == UADP_NETWORK_MESSAGE_TYPE_DISCOVERY_ANNOUNCEMENT:
            announcement_type = Primitives.Byte.unpack(data)
            if announcement_type not in UADP_ANNOUNCEMENT_TYPES:
                # Table 168: announcement types 0 and values above 6 are reserved.
                raise UaError(f"Reserved UADP Discovery announcement type {announcement_type}")
            msg.Payload = UadpDiscoveryAnnouncement(
                AnnouncementType=Byte(announcement_type),
                SequenceNumber=UInt16(Primitives.UInt16.unpack(data)),
            )
            if announcement_type == UADP_ANNOUNCEMENT_TYPE_CONNECTION_CONFIG:
                count = Primitives.Int32.unpack(data)
                msg.Payload.Connections = [struct_from_binary(PubSubConnectionDataType, data) for _ in range(count)]
            return msg
        if message_type != UADP_NETWORK_MESSAGE_TYPE_DATASET:
            raise UaError(f"Reserved UADP NetworkMessage type 0b{message_type:03b}")
        if MessageHeaderFlags.GROUP_HEADER in flags:
            msg.GroupHeader = UadpGroupHeader.from_binary(data)
        if MessageHeaderFlags.PAYLOAD_HEADER in flags:
            sz = Primitives.Byte.unpack(data)
            msg.DataSetPayloadHeader = [Primitives.UInt16.unpack(data) for _ in range(sz)]
        if MessageHeaderFlags.TIMESTAMP in flags:
            d = Primitives.DateTime.unpack(data)
            msg.Timestamp = DateTime(
                d.year, d.month, d.day, d.hour, d.minute, d.second, d.microsecond, d.tzinfo, fold=d.fold
            )
        if MessageHeaderFlags.PICO_SECONDS in flags:
            msg.PicoSeconds = Primitives.UInt16.unpack(data)
        if MessageHeaderFlags.PROMOTEDFIELDS in flags:
            # Table 154 encodes the PromotedFields size in bytes; the exact
            # layout depends on the promoted field structure, so skip such
            # messages instead of misparsing them.
            raise UaError("UADP messages with PromotedFields are not supported")
        if MessageHeaderFlags.CHUNK in flags:
            msg.Payload = UadpChunk.from_binary(data)
        else:
            # NetworkMessage type defaults to DataSetMessage payload.
            # Per OPC Unified Architecture, Part 14 7.2.2.3.2, field Count,
            # such a "NetworkMessage shall contain at least one DataSetMessages."
            count = len(msg.DataSetPayloadHeader)
            # But, if there was no payload header, the subscriber must know the count and sizes
            # from the DataSetReader configuration; the GroupHeader is the default way
            # to reference that configuration (via WriterGroupId/NetworkMessageNumber).
            # We do not support this yet, and assume count=1.
            msg.Payload = _unpack_payload(data, count)
        return msg
