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
    # FlagsExtend2
    CHUNK = 0b000010000000000000000
    PROMOTEDFIELDS = 0b000100000000000000000  # Promoted fields can only be sent if the NetworkMessage contains only one DataSetMessage.
    NETWORK_MESSAGE_TYPE_MASK = 0x1C0000
    ACTION_HEADER = 0x200000
    RESERVED_EXT_FLAGS_2 = 0xC00000


UADP_NETWORK_MESSAGE_TYPE_DATASET = 0
UADP_NETWORK_MESSAGE_TYPE_DISCOVERY_PROBE = 1
UADP_NETWORK_MESSAGE_TYPE_DISCOVERY_ANNOUNCEMENT = 2
UADP_NETWORK_MESSAGE_TYPE_SHIFT = 18

UADP_ANNOUNCEMENT_TYPES = frozenset(range(1, 8))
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
    FIELD_ENCODING_RESERVED = 0b00000110
    # Byte 2
    DATA_SET_MESSAGE_TYPE_MASK = 0b0000111100000000
    DATA_SET_FLAGS_2_RESERVED = 0b1100000000000000
    DELTA_FRAME = 0b0000000100000000
    EVENT = 0b0000001000000000
    KEEP_ALIVE = 0b0000001100000000
    TIMESTAMP = 0b0001000000000000
    PICOSECONDS = 0b0010000000000000


class UadpSecurityFlags(IntFlag):
    """
    Uadp SecurityHeader flags See OPC Unified Architecture, Part 14 Table 154
    """

    NONE = 0
    SIGNED = 0b00000001  # Bit 0: NetworkMessage is signed.
    ENCRYPTED = 0b00000010  # Bit 1: NetworkMessage is encrypted; bit 0 shall be true if bit 1 is true.
    SECURITY_FOOTER = 0b00000100  # Bit 2: SecurityFooter is present.
    FORCE_KEY_RESET = 0b00001000  # Bit 3: all keys are invalid until a new key is used.
    RESERVED_MASK = 0b11110000  # Bit range 4-7: reserved, shall be 0.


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
class UadpSecurityHeader:
    """
    SecurityHeader of an UADP NetworkMessage See OPC Unified Architecture,
    Part 14 7.2.4.4.2 Table 154. The SecurityFooter and the Signature follow
    the Payload and are fields of UadpNetworkMessage.
    """

    SecurityFlags: UadpSecurityFlags = UadpSecurityFlags.NONE
    SecurityTokenId: UInt32 = field(default_factory=lambda: UInt32(0))
    NonceLength: Byte = field(default_factory=lambda: Byte(0))
    MessageNonce: bytes = b""
    SecurityFooterSize: UInt16 | None = None  # omitted on the wire when SECURITY_FOOTER is not set

    def to_binary(self) -> bytes:
        if len(self.MessageNonce) != int(self.NonceLength):
            raise UaError("UADP SecurityHeader MessageNonce length does not match NonceLength")
        if UadpSecurityFlags.SECURITY_FOOTER in self.SecurityFlags and self.SecurityFooterSize is None:
            raise UaError("UADP SecurityHeader SECURITY_FOOTER flag set without SecurityFooterSize")
        b = [
            Primitives.Byte.pack(int(self.SecurityFlags)),
            Primitives.UInt32.pack(self.SecurityTokenId),
            Primitives.Byte.pack(self.NonceLength),
            self.MessageNonce,
        ]
        if self.SecurityFooterSize is not None:
            b.append(Primitives.UInt16.pack(self.SecurityFooterSize))
        return b"".join(b)

    @staticmethod
    def from_binary(data: Buffer) -> UadpSecurityHeader:
        flags = UadpSecurityFlags(Primitives.Byte.unpack(data))
        if flags & UadpSecurityFlags.RESERVED_MASK:
            raise UaError("Reserved bits set in UADP SecurityFlags")
        if UadpSecurityFlags.ENCRYPTED in flags and UadpSecurityFlags.SIGNED not in flags:
            raise UaError("UADP SecurityHeader of an encrypted but unsigned NetworkMessage")
        header = UadpSecurityHeader(SecurityFlags=flags)
        header.SecurityTokenId = UInt32(Primitives.UInt32.unpack(data))
        header.NonceLength = Byte(Primitives.Byte.unpack(data))
        if UadpSecurityFlags.ENCRYPTED in flags and int(header.NonceLength) == 0:
            raise UaError("UADP SecurityHeader of an encrypted NetworkMessage without MessageNonce")
        header.MessageNonce = data.read(int(header.NonceLength))
        if UadpSecurityFlags.SECURITY_FOOTER in flags:
            header.SecurityFooterSize = UInt16(Primitives.UInt16.unpack(data))
        return header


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
        header.Valid = MessageDataSetFlags.VALID in flags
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
            raise UaError(f"Reserved UADP Discovery probe type {probe_type}")
        probe.InformationType = Byte(Primitives.Byte.unpack(data))
        info = int(probe.InformationType)
        if info not in range(1, 6):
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


_FIELD_ENCODING_MASK = MessageDataSetFlags.RAW_DATA | MessageDataSetFlags.DATA_VALUE

_DATA_SET_MESSAGE_CLASSES: dict[tuple[int, int], type[UadpDataSetMessage]] = {
    (0, 0): UadpDataSetVariant,
    (0, MessageDataSetFlags.DELTA_FRAME): UadpDataSetDeltaVariant,
    (MessageDataSetFlags.RAW_DATA, 0): UadpDataSetRaw,
    (MessageDataSetFlags.RAW_DATA, MessageDataSetFlags.DELTA_FRAME): UadpDataSetDeltaRaw,
    (MessageDataSetFlags.DATA_VALUE, 0): UadpDataSetDataValue,
    (MessageDataSetFlags.DATA_VALUE, MessageDataSetFlags.DELTA_FRAME): UadpDataSetDeltaDataValue,
}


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
        if MessageDataSetFlags.FIELD_ENCODING_RESERVED in flags:
            raise UaError("Reserved field encoding in UADP DataSetMessage header")
        if flags & MessageDataSetFlags.DATA_SET_FLAGS_2_RESERVED:
            raise UaError("Reserved bits set in UADP DataSetFlags2")
        message_type = flags & MessageDataSetFlags.DATA_SET_MESSAGE_TYPE_MASK
        if message_type == MessageDataSetFlags.KEEP_ALIVE:
            payload.append(UadpDataSetKeepAlive.message_from_binary(header, data, data_size))
        elif message_type == MessageDataSetFlags.EVENT:
            logger.warning("UADP Event messages are not supported, skipping DataSetMessage")
            data.skip(data_size)
            payload.append(UadpDataSetSkipped(Header=header))
        else:
            encoding = flags & _FIELD_ENCODING_MASK
            message_cls = _DATA_SET_MESSAGE_CLASSES.get((encoding, message_type))
            if message_cls is None:
                raise UaError(f"Reserved UADP DataSetMessage type 0b{message_type:04b} in DataSetMessage header")
            payload.append(message_cls.message_from_binary(header, data, data_size))
    return payload


class UadpUnprotect(Protocol):
    """
    Verifies and decrypts the secured region of an UADP NetworkMessage.

    UadpNetworkMessage.from_binary calls the hook after the SecurityHeader
    has been parsed and before any payload is processed. ``data`` is
    positioned at the first byte after the SecurityHeader and still contains
    the (possibly encrypted) payload, the optional SecurityFooter and the
    trailing Signature. Part 14 7.2.4.4.3.2: the signature covers every byte
    from the start of the NetworkMessage up to, but excluding, the trailing
    Signature; the bytes consumed so far are available via ``data.consumed()``.
    The hook must verify the signature (raising UaError on any failure so the
    message is dropped), decrypt the payload and SecurityFooter, set
    SecurityFooter and Signature on ``msg`` and return a Buffer holding the
    decrypted payload only.
    """

    def __call__(self, msg: UadpNetworkMessage, data: Buffer) -> Buffer: ...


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
    SecurityHeader: UadpSecurityHeader | None = None
    SecurityFooter: bytes = b""
    Signature: bytes = b""
    Payload: list[UadpDataSetMessage] | UadpDiscoveryProbe | UadpDiscoveryAnnouncement | UadpChunk = field(
        default_factory=list
    )
    Sealed: bytes = field(default=b"", compare=False, repr=False)

    def _pack_prefix(self) -> bytes:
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
        if self.SecurityHeader is not None:
            flags |= MessageHeaderFlags.SECURITY_MODE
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
        if self.SecurityHeader is not None:
            b.append(self.SecurityHeader.to_binary())
        return b"".join(b)

    def _pack_payload_bytes(self) -> bytes:
        if isinstance(self.Payload, UadpDiscoveryProbe):
            return self.Payload.to_binary()
        if isinstance(self.Payload, UadpDiscoveryAnnouncement):
            b = [
                Primitives.Byte.pack(self.Payload.AnnouncementType),
                Primitives.UInt16.pack(self.Payload.SequenceNumber),
            ]
            if int(self.Payload.AnnouncementType) == UADP_ANNOUNCEMENT_TYPE_CONNECTION_CONFIG:
                b.append(Primitives.Int32.pack(len(self.Payload.Connections)))
                for conn in self.Payload.Connections:
                    b.append(struct_to_binary(conn))
            return b"".join(b)
        if isinstance(self.Payload, UadpChunk):
            return self.Payload.to_binary()
        return _pack_payload(self.Payload, bool(self.DataSetPayloadHeader))

    def to_binary(self) -> bytes:
        if self.Sealed:
            return self.Sealed
        b = [self._pack_prefix(), self._pack_payload_bytes()]
        if self.SecurityHeader is not None:
            if UadpSecurityFlags.SECURITY_FOOTER in self.SecurityHeader.SecurityFlags:
                footer_size = self.SecurityHeader.SecurityFooterSize
                if footer_size is None or len(self.SecurityFooter) != int(footer_size):
                    raise UaError("UADP SecurityFooter does not match SecurityFooterSize")
                b.append(self.SecurityFooter)
            if UadpSecurityFlags.SIGNED in self.SecurityHeader.SecurityFlags:
                b.append(self.Signature)
        return b"".join(b)

    @staticmethod
    def from_binary(data: Buffer, unprotect: UadpUnprotect | None = None) -> UadpNetworkMessage:
        msg = UadpNetworkMessage()
        flags, msg.Header = UadpHeader.from_binary(data)
        if MessageHeaderFlags.ACTION_HEADER in flags:
            raise UaError("UADP messages with an ActionHeader are not supported")
        if flags & MessageHeaderFlags.RESERVED_EXT_FLAGS_2:
            raise UaError("Reserved bits set in UADP ExtendedFlags2")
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
            raise UaError("UADP messages with PromotedFields are not supported")
        # Part 14 Table 154: the SecurityHeader follows the promoted fields and
        # precedes the Payload; the SecurityFooter and the Signature follow it.
        if MessageHeaderFlags.SECURITY_MODE in flags:
            msg.SecurityHeader = UadpSecurityHeader.from_binary(data)
        if msg.SecurityHeader is not None and unprotect is not None:
            # Verify and decrypt the secured region before any of its content
            # is processed; raises UaError when verification fails.
            data = unprotect(msg, data)
        message_type = (flags & MessageHeaderFlags.NETWORK_MESSAGE_TYPE_MASK) >> UADP_NETWORK_MESSAGE_TYPE_SHIFT
        if message_type == UADP_NETWORK_MESSAGE_TYPE_DISCOVERY_PROBE:
            msg.Payload = UadpDiscoveryProbe.from_binary(data)
        elif message_type == UADP_NETWORK_MESSAGE_TYPE_DISCOVERY_ANNOUNCEMENT:
            announcement_type = Primitives.Byte.unpack(data)
            if announcement_type not in UADP_ANNOUNCEMENT_TYPES:
                raise UaError(f"Reserved UADP Discovery announcement type {announcement_type}")
            msg.Payload = UadpDiscoveryAnnouncement(
                AnnouncementType=Byte(announcement_type),
                SequenceNumber=UInt16(Primitives.UInt16.unpack(data)),
            )
            if announcement_type == UADP_ANNOUNCEMENT_TYPE_CONNECTION_CONFIG:
                count = Primitives.Int32.unpack(data)
                msg.Payload.Connections = [struct_from_binary(PubSubConnectionDataType, data) for _ in range(count)]
        elif message_type != UADP_NETWORK_MESSAGE_TYPE_DATASET:
            raise UaError(f"Reserved UADP NetworkMessage type 0b{message_type:03b}")
        elif MessageHeaderFlags.CHUNK in flags:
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
        if msg.SecurityHeader is not None and unprotect is None:
            # With an unprotect hook the SecurityFooter and the Signature were
            # already consumed and set while the secured region was verified.
            if UadpSecurityFlags.SECURITY_FOOTER in msg.SecurityHeader.SecurityFlags:
                footer_size = msg.SecurityHeader.SecurityFooterSize
                if footer_size is not None:
                    msg.SecurityFooter = data.read(int(footer_size))
            if UadpSecurityFlags.SIGNED in msg.SecurityHeader.SecurityFlags:
                msg.Signature = data.read(len(data))
        return msg
