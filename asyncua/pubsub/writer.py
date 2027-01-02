"""
missing features:
    Uadp: - implement a lot of specs correct  (timing, publishing)
          - DeltaFrames with RawData encoding
          - ConfiguredSize padding
          - PromotedFields
    JsonEncoding: all
    DataSetWriter: implement state
"""

from __future__ import annotations

import asyncio
import copy
import logging
import time
from datetime import UTC
from typing import TYPE_CHECKING, Any, Self, cast

from ..common import instantiate_util
from ..common.events import Event
from ..common.node import Node
from ..ua import WriterGroupDataType, status_codes
from ..ua.node_ids import NodeIds
from ..ua.object_ids import ObjectIds
from ..ua.ua_json import JsonEncoding
from ..ua.uaerrors import UaError
from ..ua.uaprotocol_auto import (
    BrokerDataSetWriterTransportDataType,
    BrokerTransportQualityOfService,
    BrokerWriterGroupTransportDataType,
    DataSetFieldContentMask,
    DataSetFieldFlags,
    DataSetOrderingType,
    DataSetWriterDataType,
    Duration,
    JsonDataSetMessageContentMask,
    JsonDataSetWriterMessageDataType,
    JsonNetworkMessageContentMask,
    JsonWriterGroupMessageDataType,
    PubSubState,
    UadpDataSetMessageContentMask,
    UadpDataSetWriterMessageDataType,
    UadpNetworkMessageContentMask,
    UadpWriterGroupMessageDataType,
    Variant,
    VersionTime,
)
from ..ua.uatypes import (
    Bytes,
    DataValue,
    DateTime,
    Int16,
    Int32,
    LocalizedText,
    NodeId,
    QualifiedName,
    StatusCode,
    String,
    UInt16,
    UInt32,
    VariantType,
)
from .dataset import PublishedDataItems, PublishedDataSet, PublishedEvents, pack_raw_fields
from .information_model import PubSubInformationModel
from .json_message import (
    DATASET_DELTAFRAME,
    DATASET_EVENT,
    DATASET_KEEPALIVE,
    DATASET_KEYFRAME,
    JsonDataSetMsg,
    JsonMetaDataMsg,
    JsonNetworkMsg,
    encode_network_message,
    mask_for_encoding,
)
from .protocols import IPubSub, JsonPubSubSender, PubSubSender, UadpPubSubSender
from .uadp import (
    DeltaDataValue,
    DeltaVariant,
    UadpChunk,
    UadpDataSetDataValue,
    UadpDataSetDeltaDataValue,
    UadpDataSetDeltaVariant,
    UadpDataSetKeepAlive,
    UadpDataSetMessage,
    UadpDataSetMessageHeader,
    UadpDataSetRaw,
    UadpDataSetVariant,
    UadpGroupHeader,
    UadpNetworkMessage,
)
from .utils import browse_name

if TYPE_CHECKING:
    from ..server.server import Server

logger = logging.getLogger(__name__)


_DATA_VALUE_FIELD_MASK = (
    DataSetFieldContentMask.StatusCode
    | DataSetFieldContentMask.SourceTimestamp
    | DataSetFieldContentMask.ServerTimestamp
    | DataSetFieldContentMask.SourcePicoSeconds
    | DataSetFieldContentMask.ServerPicoSeconds
)


def _variant_comparable(v: Variant) -> Any:
    return (v.VariantType, copy.deepcopy(v.Value), copy.deepcopy(v.Dimensions), v.is_array)


def _comparable(dv: DataValue, mask: DataSetFieldContentMask) -> Any:
    return (
        _variant_comparable(dv.Value) if dv.Value is not None else None,
        dv.StatusCode if DataSetFieldContentMask.StatusCode in mask else None,
        dv.SourceTimestamp if DataSetFieldContentMask.SourceTimestamp in mask else None,
        dv.ServerTimestamp if DataSetFieldContentMask.ServerTimestamp in mask else None,
        dv.SourcePicoseconds if DataSetFieldContentMask.SourcePicoSeconds in mask else None,
        dv.ServerPicoseconds if DataSetFieldContentMask.ServerPicoSeconds in mask else None,
    )


class DataSetWriter(PubSubInformationModel):
    """
    Write of an Dataset
    """

    _node: Node | None = None

    def __init__(self, cfg: DataSetWriterDataType | None) -> None:
        if cfg is None:
            self._cfg = DataSetWriterDataType()
        else:
            self._cfg = cfg
        self._seq_no = 0
        self._json_count = 0
        self._last_metadata_sent = 0.0
        self._last_json_values: dict[str, Any] = {}
        self._uadp_message_count = 0
        self._last_uadp_values: list[Any] | None = None
        self._uadp_baseline_signature: tuple[Any, ...] | None = None
        self._last_uadp_message_time: float | None = None
        super().__init__()

    def _metadata_due(self, now: float) -> bool:
        transport = self._cfg.TransportSettings
        interval = getattr(transport, "MetaDataUpdateTime", 0) or 0
        return interval > 0 and (now - self._last_metadata_sent) * 1000 >= interval

    def get_id(self) -> UInt16:
        return self._cfg.DataSetWriterId

    def get_name(self) -> String | None:
        return self._cfg.Name

    @classmethod
    def new_uadp(
        cls,
        name: String,
        dataset_name: String,
        dataset_writer_id: UInt16,
        datavalue: bool | None = False,
        raw: bool | None = False,
        enabled: bool | None = True,
        *,
        message_timestamp: bool | None = None,
        message_status: bool | None = None,
        key_frame_count: int = 1,
    ) -> Self:
        """
        Create a DataSetWriter for UADP with sane defaults
        name: Name of the DataSetWriter
        dataset_name: Name of the Dataset this is used to get a PublishedDataSet
        dataset_writer_id: Id for the subscriber to identify the DataSetWriter
        enabled: if not enabled no msg are generated
        datavalue: each value sends ServerTimestamp, SourceTimestamp and StatusCode otherwise only a variant is send or binary data (raw flag).
        raw: sends raw value. data either datavalue or raw can be used
        message_timestamp: whether the timestamp is added to message header
        message_status: whether the overall status is added to message header
        key_frame_count: a keyframe is sent every n-th message, in between delta
            frames (not with RawData encoding) are sent; when nothing changed a
            keep-alive is sent once the WriterGroup's KeepAliveTime elapsed
        """
        message_mask = UadpDataSetMessageContentMask.SequenceNumber
        mask: DataSetFieldContentMask
        if datavalue:
            if message_status:
                message_mask |= UadpDataSetMessageContentMask.Status
            if message_timestamp:  # Default to no timestamp for datavalue
                message_mask |= UadpDataSetMessageContentMask.Timestamp
            mask = (
                DataSetFieldContentMask.ServerTimestamp
                | DataSetFieldContentMask.StatusCode
                | DataSetFieldContentMask.SourceTimestamp
            )
        else:
            if message_status is None or message_status:  # Default to status for variant/raw
                message_mask |= UadpDataSetMessageContentMask.Status
            if message_timestamp is None or message_timestamp:  # Default to timestamp for variant/raw
                message_mask |= UadpDataSetMessageContentMask.Timestamp
            if raw:
                mask = DataSetFieldContentMask.RawData
            else:  # Variant encoding
                mask = DataSetFieldContentMask(0)
        message_settings = UadpDataSetWriterMessageDataType(DataSetMessageContentMask=message_mask)
        dsw_cfg = DataSetWriterDataType(
            Name=name,
            Enabled=bool(enabled),
            DataSetWriterId=dataset_writer_id,
            DataSetName=dataset_name,
            KeyFrameCount=UInt32(key_frame_count),
            MessageSettings=message_settings,
            DataSetFieldContentMask=mask,
        )
        return cls(dsw_cfg)

    @classmethod
    def new_json(
        cls,
        name: String,
        dataset_name: String,
        dataset_writer_id: UInt16,
        encoding: JsonEncoding = JsonEncoding.COMPACT,
        datavalue: bool | None = False,
        raw: bool | None = False,
        enabled: bool | None = True,
        *,
        message_mask: JsonDataSetMessageContentMask | None = None,
        queue_name: String | None = None,
        metadata_queue_name: String | None = None,
        qos: BrokerTransportQualityOfService = BrokerTransportQualityOfService.NotSpecified,
        key_frame_count: int = 1,
    ) -> Self:
        """
        Create a DataSetWriter for JSON with sane defaults
        key_frame_count: a keyframe is sent every n-th message, in between delta frames or keep-alives are sent
        name: Name of the DataSetWriter
        dataset_name: Name of the Dataset this is used to get a PublishedDataSet
        dataset_writer_id: Id for the subscriber to identify the DataSetWriter
        encoding: field encoding, publishers should use COMPACT or VERBOSE
        datavalue: each field is a DataValue with StatusCode, SourceTimestamp and ServerTimestamp otherwise a Variant
        raw: omit the type information of the fields (only for VERBOSE)
        message_mask: overrides the DataSetMessageContentMask, the field encoding bits are added from encoding
        queue_name: MQTT topic of the data messages of this writer
        metadata_queue_name: MQTT topic of the metadata messages of this writer
        """
        mask = message_mask
        if mask is None:
            mask = (
                JsonDataSetMessageContentMask.DataSetWriterId
                | JsonDataSetMessageContentMask.MetaDataVersion
                | JsonDataSetMessageContentMask.SequenceNumber
                | JsonDataSetMessageContentMask.Timestamp
                | JsonDataSetMessageContentMask.Status
                | JsonDataSetMessageContentMask.MessageType
            )
        if key_frame_count != 1:
            mask |= JsonDataSetMessageContentMask.MessageType
        field_encoding_bits = (
            JsonDataSetMessageContentMask.FieldEncoding1 | JsonDataSetMessageContentMask.FieldEncoding2
        )
        mask = (mask & ~field_encoding_bits) | mask_for_encoding(encoding)
        field_mask = DataSetFieldContentMask(0)
        if datavalue:
            field_mask = (
                DataSetFieldContentMask.ServerTimestamp
                | DataSetFieldContentMask.StatusCode
                | DataSetFieldContentMask.SourceTimestamp
            )
        if raw:
            field_mask |= DataSetFieldContentMask.RawData
        if qos != BrokerTransportQualityOfService.NotSpecified and not queue_name:
            raise UaError("A DataSetWriter QoS override requires a QueueName")
        transport = None
        if queue_name or metadata_queue_name or qos != BrokerTransportQualityOfService.NotSpecified:
            transport = BrokerDataSetWriterTransportDataType(
                QueueName=queue_name,
                MetaDataQueueName=metadata_queue_name,
                RequestedDeliveryGuarantee=qos,
            )
        dsw_cfg = DataSetWriterDataType(
            Name=name,
            Enabled=bool(enabled),
            DataSetWriterId=dataset_writer_id,
            DataSetName=dataset_name,
            KeyFrameCount=UInt32(key_frame_count),
            MessageSettings=JsonDataSetWriterMessageDataType(DataSetMessageContentMask=mask),
            DataSetFieldContentMask=field_mask,
        )
        if transport is not None:
            dsw_cfg.TransportSettings = transport
        return cls(dsw_cfg)

    def generate_promoted_fields(self) -> list[Variant]:
        return []

    def _uadp_baseline_identity(self, pds: PublishedDataSet | PublishedDataItems | PublishedEvents) -> tuple[Any, ...]:
        fields = tuple(
            (
                str(field.Name) if field.Name is not None else None,
                field.DataType,
                field.ValueRank,
                field.ArrayDimensions,
            )
            for field in pds.dataset._meta.Fields
        )
        version = pds.dataset._meta.ConfigurationVersion
        return (
            pds.dataset._meta.Name,
            version.MajorVersion,
            version.MinorVersion,
            fields,
            int(self._cfg.DataSetFieldContentMask),
            int(self._cfg.KeyFrameCount or 1),
        )

    async def generate_uadp_dataset(
        self,
        pds: PublishedDataSet | PublishedDataItems | PublishedEvents,
        keep_alive_time: Duration | None = None,
    ) -> UadpDataSetMessage | None:
        msg_cfg = self._cfg.MessageSettings
        if not isinstance(msg_cfg, UadpDataSetWriterMessageDataType):
            raise UaError(f"DataSetWriter {self._cfg.Name} needs UADP message settings, got {msg_cfg}")
        baseline_identity = self._uadp_baseline_identity(pds)
        if baseline_identity != self._uadp_baseline_signature:
            self._uadp_baseline_signature = baseline_identity
            self._uadp_message_count = 0
            self._last_uadp_values = None
        header = UadpDataSetMessageHeader(Valid=True)
        if UadpDataSetMessageContentMask.MajorVersion in msg_cfg.DataSetMessageContentMask:
            header.CfgMajorVersion = pds.dataset._meta.ConfigurationVersion.MajorVersion
        if UadpDataSetMessageContentMask.MinorVersion in msg_cfg.DataSetMessageContentMask:
            header.CfgMinorVersion = pds.dataset._meta.ConfigurationVersion.MinorVersion
        if UadpDataSetMessageContentMask.PicoSeconds in msg_cfg.DataSetMessageContentMask:
            header.PicoSeconds = UInt16(0)  # Not supported
        seq_in_mask = UadpDataSetMessageContentMask.SequenceNumber in msg_cfg.DataSetMessageContentMask
        if seq_in_mask:
            header.SequenceNo = UInt16(self._seq_no)
        now = time.monotonic()
        keep_alive_ms = float(keep_alive_time or 0)
        if DataSetFieldContentMask.RawData in self._cfg.DataSetFieldContentMask:
            values = await pds.get_source().get_value(True, False, False)
            raw, status, valid = pack_raw_fields(pds.dataset._fields, values)
            header.Valid = valid
            ds: UadpDataSetMessage | None = UadpDataSetRaw(header, raw)
            dt = DateTime.now(UTC)
        elif self._cfg.DataSetFieldContentMask == DataSetFieldContentMask(0):
            variants, status, dt = await pds.get_source().get_variant()
            comparable: list[Any] = [_variant_comparable(v) for v in variants]
            if UadpDataSetMessageContentMask.Status in msg_cfg.DataSetMessageContentMask:
                comparable = [(item, ((status.value >> 16) & 0xFFFF)) for item in comparable]
            ds = self._uadp_message_with_deltas(UadpDataSetVariant, variants, comparable, header, keep_alive_ms, now)
        else:
            mask = self._cfg.DataSetFieldContentMask
            values = await pds.get_source().get_value(
                DataSetFieldContentMask.StatusCode in mask,
                DataSetFieldContentMask.ServerTimestamp in mask,
                DataSetFieldContentMask.SourceTimestamp in mask,
            )
            ds = self._uadp_message_with_deltas(
                UadpDataSetDataValue,
                values,
                [_comparable(v, mask) for v in values],
                header,
                keep_alive_ms,
                now,
            )
            dt = DateTime.now(UTC)
            status = StatusCode(UInt32(status_codes.StatusCodes.Good))
        if ds is not None:
            if UadpDataSetMessageContentMask.Status in msg_cfg.DataSetMessageContentMask:
                # per OPC UA v1.05, 7.2.4.5.4, Header.Status is the high word of a StatusCode
                ds.Header.Status = UInt16((status.value >> 16) & 0xFFFF)
            if UadpDataSetMessageContentMask.Timestamp in msg_cfg.DataSetMessageContentMask:
                ds.Header.Timestamp = dt
            self._last_uadp_message_time = now
            if seq_in_mask and not isinstance(ds, UadpDataSetKeepAlive):
                self._seq_no = (self._seq_no + 1) % 0x10000
        return ds

    def _uadp_message_with_deltas(
        self,
        key_cls: type[UadpDataSetVariant] | type[UadpDataSetDataValue],
        variants: list[Any],
        comparable: list[Any],
        header: UadpDataSetMessageHeader,
        keep_alive_ms: float,
        now: float,
    ) -> UadpDataSetMessage | None:
        """Pick key frame, delta frame or keep-alive for a UADP DataSetMessage.

        A key frame is sent every KeyFrameCount messages (Part 14 6.2.6.2);
        in between only changed fields are sent as delta frame. When nothing
        changed a keep-alive is sent once KeepAliveTime elapsed without any
        DataSetMessage (Part 14 6.2.6.3); keep_alive_ms <= 0 keeps sending a
        keep-alive on every idle cycle. A delta frame is only sent when it is
        smaller than the key frame (Part 14 7.2.4.5.6). Returns None when
        nothing shall be sent this cycle.
        """
        key_frame_count = max(int(self._cfg.KeyFrameCount or 1), 1)
        key_frame = self._uadp_message_count % key_frame_count == 0
        self._uadp_message_count = (self._uadp_message_count + 1) % key_frame_count
        previous = self._last_uadp_values
        self._last_uadp_values = comparable
        key_msg = key_cls(header, variants)
        if key_frame or previous is None or len(previous) != len(variants):
            return key_msg
        changed = [i for i, (old, new) in enumerate(zip(previous, comparable)) if old != new]
        if not changed:
            if (
                keep_alive_ms > 0
                and self._last_uadp_message_time is not None
                and (now - self._last_uadp_message_time) * 1000 < keep_alive_ms
            ):
                return None
            return UadpDataSetKeepAlive(header)
        delta_msg: UadpDataSetMessage = (
            UadpDataSetDeltaVariant(header, [DeltaVariant(UInt16(i), variants[i]) for i in changed])
            if key_cls is UadpDataSetVariant
            else UadpDataSetDeltaDataValue(header, [DeltaDataValue(UInt16(i), variants[i]) for i in changed])
        )
        if len(delta_msg.message_to_binary()) >= len(key_msg.message_to_binary()):
            return key_msg
        return delta_msg

    async def generate_json_dataset(
        self, pds: PublishedDataSet | PublishedDataItems | PublishedEvents, publisher_id: str, group_name: str
    ) -> JsonDataSetMsg:
        msg_cfg = self._cfg.MessageSettings
        if not isinstance(msg_cfg, JsonDataSetWriterMessageDataType):
            raise UaError("Invalid message configuration type for JSON generation")
        seq_no: int | None = None
        if JsonDataSetMessageContentMask.SequenceNumber in msg_cfg.DataSetMessageContentMask:
            seq_no = self._seq_no
            self._seq_no = (self._seq_no + 1) % 0x100000000
        values = await pds.get_source().get_value(True, True, True)
        fields = pds.dataset._meta.Fields
        if len(values) != len(fields) or any(field.Name is None for field in fields):
            raise UaError(f"DataSet {pds.dataset._meta.Name} has inconsistent field metadata")
        names = [str(field.Name) for field in fields]
        status = StatusCode(UInt32(status_codes.StatusCodes.Good))
        if not (self._cfg.DataSetFieldContentMask & _DATA_VALUE_FIELD_MASK):
            status = next(
                (v.StatusCode for v in values if v.StatusCode is not None and not v.StatusCode.is_good()),
                status,
            )
        version = pds.dataset._meta.ConfigurationVersion
        key_frame_count = max(int(self._cfg.KeyFrameCount or 1), 1)
        keyframe = self._json_count % key_frame_count == 0
        self._json_count += 1
        payload = dict(zip(names, values))
        message_type = DATASET_KEYFRAME
        mask = self._cfg.DataSetFieldContentMask
        comparables = {n: _comparable(v, mask) for n, v in payload.items()}
        if keyframe:
            self._last_json_values = comparables
        else:
            changed = {n: v for n, v in payload.items() if self._last_json_values.get(n) != comparables[n]}
            self._last_json_values.update({n: comparables[n] for n in changed})
            message_type = DATASET_DELTAFRAME if changed else DATASET_KEEPALIVE
            payload = changed
        return JsonDataSetMsg(
            DataSetWriterId=self._cfg.DataSetWriterId,
            DataSetWriterName=self._cfg.Name,
            PublisherId=publisher_id,
            WriterGroupName=group_name,
            SequenceNumber=seq_no,
            MetaDataVersion=version,
            MinorVersion=version.MinorVersion,
            Timestamp=DateTime.now(UTC),
            Status=status,
            MessageType=message_type,
            Payload=payload if message_type != DATASET_KEEPALIVE else None,
            fields={str(f.Name): f for f in fields},
            promoted_fields={
                str(field.Name): (value.Value if value.Value is not None else Variant(), field)
                for field, value in zip(fields, values)
                if DataSetFieldFlags.PromotedField in field.FieldFlags
            },
            namespaces=tuple(pds.dataset._meta.Namespaces),
            content_mask=msg_cfg.DataSetMessageContentMask,
            field_mask=self._cfg.DataSetFieldContentMask,
        )

    async def generate_json_event_dataset(
        self, pds: PublishedEvents, event: Event, publisher_id: str, group_name: str
    ) -> JsonDataSetMsg:
        msg_cfg = self._cfg.MessageSettings
        if not isinstance(msg_cfg, JsonDataSetWriterMessageDataType):
            raise UaError("Invalid message configuration type for JSON event generation")
        if JsonDataSetMessageContentMask.MessageType not in msg_cfg.DataSetMessageContentMask:
            raise UaError("JSON Event DataSetMessages require the MessageType content mask")
        event_fields = event.event_fields or []
        metadata_fields = pds.dataset._meta.Fields
        if len(event_fields) != len(metadata_fields):
            raise UaError("Published event field count does not match DataSetMetaData")
        payload = {
            str(metadata.Name): DataValue(value)
            for metadata, value in zip(metadata_fields, event_fields, strict=True)
            if metadata.Name is not None
        }
        seq_no: int | None = None
        if JsonDataSetMessageContentMask.SequenceNumber in msg_cfg.DataSetMessageContentMask:
            seq_no = self._seq_no
            self._seq_no = (self._seq_no + 1) % 0x100000000
        return JsonDataSetMsg(
            DataSetWriterId=self._cfg.DataSetWriterId,
            DataSetWriterName=self._cfg.Name,
            PublisherId=publisher_id,
            WriterGroupName=group_name,
            SequenceNumber=seq_no,
            MetaDataVersion=pds.dataset._meta.ConfigurationVersion,
            MinorVersion=pds.dataset._meta.ConfigurationVersion.MinorVersion,
            Timestamp=DateTime.now(UTC),
            Status=StatusCode(UInt32(status_codes.StatusCodes.Good)),
            MessageType=DATASET_EVENT,
            Payload=payload,
            fields={str(field.Name): field for field in metadata_fields if field.Name is not None},
            promoted_fields={
                str(metadata.Name): (value, metadata)
                for metadata, value in zip(metadata_fields, event_fields, strict=True)
                if metadata.Name is not None and DataSetFieldFlags.PromotedField in metadata.FieldFlags
            },
            namespaces=tuple(pds.dataset._meta.Namespaces),
            content_mask=msg_cfg.DataSetMessageContentMask,
            field_mask=DataSetFieldContentMask(0),
        )

    async def _init_information_model(self, parent: Node, server: Server, pubsub: IPubSub | None) -> None:
        dsw_type = server.get_node(NodeId(Int32(ObjectIds.DataSetWriterType), Int16(0)))
        objs = await instantiate_util.instantiate(
            parent,
            dsw_type,
            ns=1,
            bname=browse_name(self._cfg.Name),
            instantiate_optional=False,
            dname=LocalizedText(self._cfg.Name, ""),
        )
        dsw_obj = objs[0]
        self._node = dsw_obj
        await self._init_node(dsw_obj, server)
        await parent.add_reference(dsw_obj.nodeid, NodeId(Int32(ObjectIds.HasDataSetWriter)))
        await parent.delete_reference(dsw_obj.nodeid, NodeIds.HasComponent)
        # Add Reference to Dataset
        if pubsub:
            ds = pubsub.get_published_dataset(self._cfg.DataSetName)
            if ds is not None:
                if ds._node is None:
                    raise RuntimeError(f"DataSet node for '{self._cfg.DataSetName}' is not initialized")
                await ds._node.add_reference(dsw_obj.nodeid, NodeId(Int32(ObjectIds.DataSetToWriter)))
        await self.set_node_value("0:DataSetFieldContentMask", self._cfg.DataSetFieldContentMask)

        await self._node.add_variable_with_id(
            NodeId(NamespaceIndex=Int16(1)),
            QualifiedName("KeyFrameCount", 0),
            Variant.from_python(self._cfg.KeyFrameCount),
        )

        await self.set_node_value(
            "0:DataSetWriterProperties",
            Variant(
                self._cfg.DataSetWriterProperties,
                is_array=True,
                VariantType=VariantType.ExtensionObject,
            ),
        )
        # @TODO await self.set_node_value("0:TransportSettings")
        #      await self.set_node_value("0:Enabled", self._cfg.Enabled)
        # UadpDataSetWriterMessageType

        msg_cfg = self._cfg.MessageSettings
        if isinstance(msg_cfg, UadpDataSetWriterMessageDataType):
            object_type_id = NodeId(Int32(ObjectIds.UadpDataSetWriterMessageType), Int16(0))
            nodes = await instantiate_util.instantiate(
                dsw_obj,
                server.get_node(object_type_id),
                ns=1,
                bname=QualifiedName("MessageSettings", 0),
                dname=LocalizedText("MessageSettings"),
            )
            msg_settings = nodes[0]
            n = await msg_settings.get_child_from_string("0:ConfiguredSize")
            await n.write_data_value(DataValue(Variant(msg_cfg.ConfiguredSize, VariantType.UInt16)))
            n = await msg_settings.get_child_from_string("0:DataSetMessageContentMask")
            await n.write_data_value(
                DataValue(Variant(msg_cfg.DataSetMessageContentMask, VariantType.UInt32))
            )  # FIXME: subtype
            n = await msg_settings.get_child_from_string("0:DataSetOffset")
            await n.write_data_value(DataValue(Variant(msg_cfg.DataSetOffset, VariantType.UInt16)))
            n = await msg_settings.get_child_from_string("0:NetworkMessageNumber")
            await n.write_data_value(DataValue(Variant(msg_cfg.NetworkMessageNumber, VariantType.UInt16)))
        elif isinstance(msg_cfg, JsonDataSetWriterMessageDataType):
            nodes = await instantiate_util.instantiate(
                dsw_obj,
                server.get_node(NodeId(Int32(ObjectIds.JsonDataSetWriterMessageType), Int16(0))),
                ns=1,
                bname=QualifiedName("MessageSettings", 0),
                dname=LocalizedText("MessageSettings"),
            )
            n = await nodes[0].get_child_from_string("0:DataSetMessageContentMask")
            await n.write_data_value(DataValue(Variant(msg_cfg.DataSetMessageContentMask, VariantType.UInt32)))


class WriterGroup(PubSubInformationModel):
    """
    Configures a group of datasets writer
    """

    uadp = True  # Currently only uadp is supported

    def __init__(self, cfg: WriterGroupDataType | None) -> None:
        super().__init__()
        if cfg is not None:
            self._cfg = cfg
            self._writer = [DataSetWriter(writer) for writer in self._cfg.DataSetWriters]
        else:
            self._cfg = WriterGroupDataType()
            self._writer = []
        self._status = PubSubState.Disabled
        self._ps: IPubSub | None = None
        self._sequence_number = 0  # UInt16
        self._chunk_seq_no: dict[UInt16, int] = {}

    @classmethod
    def new_uadp(
        cls,
        name: String,
        writer_group_id: UInt16,
        group_version: VersionTime = VersionTime(0),
        enabled: bool | None = True,
        publishing_interval: Duration | None = Duration(1000),
        keep_alive_time: Duration | None = Duration(5000),
        max_network_message_size: UInt32 | None = UInt32(1500),
        writer: list[DataSetWriter] | None = None,
        *,
        payload_header: bool | None = True,
    ) -> Self:
        """
        Create a WriterGroup for UADP with sane defaults
        name: Name of the WriterGroup
        writer_group_id: Id for the subscriber to identify the writer_group
        enabled: if not enabled no msg are generated
        publishing_interval: time between each publish
        keep_alive_time: a keep-alive DataSetMessage is sent when no DataSetMessage
            was sent within this period (Part 14 6.2.6.3); a warning is logged when
            PublishingInterval exceeds KeepAliveTime, 0 sends a keep-alive on every
            idle cycle and disables the check
        payload_header: add the count and list of DataSetWriterIds to the UADP header
        """
        WriterGroup._warn_keepalive(publishing_interval or Duration(0), keep_alive_time or Duration(0))
        mask = (
            UadpNetworkMessageContentMask.PublisherId
            | UadpNetworkMessageContentMask.GroupHeader
            | UadpNetworkMessageContentMask.WriterGroupId
            | UadpNetworkMessageContentMask.GroupVersion
            | UadpNetworkMessageContentMask.NetworkMessageNumber
            | UadpNetworkMessageContentMask.SequenceNumber
        )
        if payload_header:
            mask |= UadpNetworkMessageContentMask.PayloadHeader
        message_settings = UadpWriterGroupMessageDataType(
            GroupVersion=group_version,
            NetworkMessageContentMask=mask,
            DataSetOrdering=DataSetOrderingType.AscendingWriterId,
        )
        cfg = WriterGroupDataType(
            Name=name,
            Enabled=bool(enabled),
            WriterGroupId=writer_group_id,
            PublishingInterval=publishing_interval or Duration(0),
            KeepAliveTime=keep_alive_time or Duration(0),
            MaxNetworkMessageSize=max_network_message_size or UInt32(0),
            MessageSettings=message_settings,
        )
        o = cls(cfg)
        if writer:
            for wr in writer:
                o._writer.append(wr)
                o._cfg.DataSetWriters.append(wr._cfg)
        return o

    @classmethod
    def new_json(
        cls,
        name: String,
        writer_group_id: UInt16,
        enabled: bool | None = True,
        publishing_interval: Duration | None = Duration(1000),
        writer: list[DataSetWriter] | None = None,
        *,
        network_mask: JsonNetworkMessageContentMask | None = None,
        queue_name: String | None = None,
        qos: BrokerTransportQualityOfService = BrokerTransportQualityOfService.NotSpecified,
        header_layout_uri: String | None = None,
        keep_alive_time: Duration | None = None,
    ) -> Self:
        """
        Create a WriterGroup for JSON with sane defaults
        header_layout_uri: one of the JSON_LAYOUT_* constants of json_message, informational only
        name: Name of the WriterGroup, it is part of the MQTT topic
        writer_group_id: Id of the writer_group
        enabled: if not enabled no msg are generated
        publishing_interval: time between each publish
        network_mask: JsonNetworkMessageContentMask, default is NetworkMessageHeader, DataSetMessageHeader,
            PublisherId and WriterGroupName. Add SingleDataSetMessage to publish one message per DataSetWriter.
        queue_name: MQTT topic of the data messages, overrides the default topic
        keep_alive_time: keep-alive messages are sent at least every KeepAliveTime (5.4.3.4.2);
            PublishingInterval must not exceed it. 0 disables the check.
        """
        WriterGroup._validate_keepalive(publishing_interval or Duration(0), keep_alive_time or Duration(0))
        if network_mask is None:
            network_mask = (
                JsonNetworkMessageContentMask.NetworkMessageHeader
                | JsonNetworkMessageContentMask.DataSetMessageHeader
                | JsonNetworkMessageContentMask.PublisherId
                | JsonNetworkMessageContentMask.WriterGroupName
            )
        cfg = WriterGroupDataType(
            Name=name,
            Enabled=bool(enabled),
            WriterGroupId=writer_group_id,
            PublishingInterval=publishing_interval or Duration(0),
            KeepAliveTime=keep_alive_time or Duration(0),
            MessageSettings=JsonWriterGroupMessageDataType(NetworkMessageContentMask=network_mask),
        )
        if header_layout_uri:
            cfg.HeaderLayoutUri = header_layout_uri
        if queue_name or qos != BrokerTransportQualityOfService.NotSpecified:
            cfg.TransportSettings = BrokerWriterGroupTransportDataType(
                QueueName=queue_name, RequestedDeliveryGuarantee=qos
            )
        o = cls(cfg)
        if writer:
            for wr in writer:
                o._writer.append(wr)
                o._cfg.DataSetWriters.append(wr._cfg)
        return o

    @staticmethod
    def _validate_keepalive(publishing_interval: Duration, keep_alive_time: Duration) -> None:
        if keep_alive_time > 0 and publishing_interval > keep_alive_time:
            raise UaError(
                f"PublishingInterval ({publishing_interval} ms) must not exceed KeepAliveTime ({keep_alive_time} ms)"
            )

    @staticmethod
    def _warn_keepalive(publishing_interval: Duration, keep_alive_time: Duration) -> None:
        if keep_alive_time > 0 and publishing_interval > keep_alive_time:
            logger.warning(
                "PublishingInterval (%s ms) exceeds KeepAliveTime (%s ms)", publishing_interval, keep_alive_time
            )

    @staticmethod
    def _validate_qos_override(writers: list[DataSetWriter]) -> None:
        for writer in writers:
            transport = writer._cfg.TransportSettings
            if (
                isinstance(transport, BrokerDataSetWriterTransportDataType)
                and transport.RequestedDeliveryGuarantee != BrokerTransportQualityOfService.NotSpecified
                and not transport.QueueName
            ):
                raise UaError(f"DataSetWriter {writer._cfg.Name} overrides the QoS without a QueueName")

    async def add_writer(self, writer: DataSetWriter) -> None:
        self._writer.append(writer)
        self._cfg.DataSetWriters.append(writer._cfg)
        if self._node is not None and self._server is not None:
            await writer._init_information_model(self._node, self._server, self._ps)

    def get_writer(self, name: String | None) -> DataSetWriter | None:
        return next((c for c in self._writer if c._cfg.Name == name), None)

    def _init_msg(
        self, sender: PubSubSender, msg_cfg: UadpWriterGroupMessageDataType, msg_no: int
    ) -> tuple[UadpNetworkMessage, bool, bool]:
        msg = UadpNetworkMessage()
        payload_header = False
        promoted_fields = False
        if UadpNetworkMessageContentMask.PublisherId in msg_cfg.NetworkMessageContentMask:
            msg.Header.PublisherId = sender.get_publisher_id()
        if UadpNetworkMessageContentMask.GroupHeader in msg_cfg.NetworkMessageContentMask:
            msg.GroupHeader = UadpGroupHeader()
            if UadpNetworkMessageContentMask.GroupVersion in msg_cfg.NetworkMessageContentMask:
                msg.GroupHeader.GroupVersion = msg_cfg.GroupVersion
            if UadpNetworkMessageContentMask.WriterGroupId in msg_cfg.NetworkMessageContentMask:
                msg.GroupHeader.WriterGroupId = self._cfg.WriterGroupId
            if UadpNetworkMessageContentMask.NetworkMessageNumber in msg_cfg.NetworkMessageContentMask:
                msg.GroupHeader.NetworkMessageNo = UInt16(msg_no)
            if UadpNetworkMessageContentMask.SequenceNumber in msg_cfg.NetworkMessageContentMask:
                msg.GroupHeader.SequenceNo = UInt16(self._sequence_number)
                self._sequence_number = (self._sequence_number + 1) % 0x10000
        if UadpNetworkMessageContentMask.PayloadHeader in msg_cfg.NetworkMessageContentMask:
            payload_header = True
        if UadpNetworkMessageContentMask.Timestamp in msg_cfg.NetworkMessageContentMask:
            msg.Timestamp = DateTime.now(UTC)
        if UadpNetworkMessageContentMask.PicoSeconds in msg_cfg.NetworkMessageContentMask:
            msg.PicoSeconds = UInt16(0)  # Not supported
        if UadpNetworkMessageContentMask.DataSetClassId in msg_cfg.NetworkMessageContentMask:
            # @TODO where to get the DataSetClassId?
            logger.warning("Uadp DataSetClassId is not supported.")
            # msg.Header.DataSetClassId = Guid()
        if UadpNetworkMessageContentMask.PromotedFields in msg_cfg.NetworkMessageContentMask:
            promoted_fields = True
        msg.Payload = []
        return msg, promoted_fields, payload_header

    async def _generate_uadp(self, sender: UadpPubSubSender, ps: IPubSub) -> None:
        msg_cfg = self.get_msg_cfg()
        # Narrow type to UadpWriterGroupMessageDataType to safely access DataSetOrdering
        if not isinstance(msg_cfg, UadpWriterGroupMessageDataType):
            raise UaError("Invalid message configuration type for UADP generation")
        # Determine writer grouping based on DataSetOrdering
        enabled_writers = [w for w in self._writer if w._cfg.Enabled]
        if not enabled_writers:
            return
        if msg_cfg.DataSetOrdering == DataSetOrderingType.AscendingWriterId:
            writer = [sorted(enabled_writers, key=lambda w: w.get_id())]
        elif msg_cfg.DataSetOrdering == DataSetOrderingType.AscendingWriterIdSingle:
            writer = [[x] for x in sorted(enabled_writers, key=lambda w: w.get_id())]
        elif msg_cfg.DataSetOrdering == DataSetOrderingType.Undefined:
            writer = [enabled_writers]
        else:
            raise RuntimeError(f"Unknown DataSetOrderingType: {msg_cfg.DataSetOrdering}")
        promoted_fields = UadpNetworkMessageContentMask.PromotedFields in msg_cfg.NetworkMessageContentMask
        msg_no = 1  # 0 is invalid, 1 is the only value for unsplit messages
        msgs: list[UadpNetworkMessage] = []
        for msg_writers in writer:
            if promoted_fields and len(msg_writers) > 1:
                logger.error("Promoted Fields only work if number Datasets in a message is 1")
                raise UaError("Promoted Fields only work if number Datasets in a message is 1")
            payloads: list[tuple[UInt16, UadpDataSetMessage]] = []
            for w in msg_writers:
                pds = ps.get_published_dataset(w._cfg.DataSetName)
                if pds is None:
                    logger.error("Pds with name %s not found!", w._cfg.DataSetName)
                    raise UaError("Error in Connection!")
                if isinstance(pds, PublishedEvents):
                    raise UaError("Published event DataSets require JSON message mapping")
                ds = await w.generate_uadp_dataset(pds, keep_alive_time=self._cfg.KeepAliveTime)
                if ds is not None:
                    payloads.append((w.get_id(), ds))
            if not payloads:
                continue
            produced = self._pack_uadp_messages(sender, msg_cfg, msg_no, payloads, promoted_fields)
            msgs.extend(produced)
            msg_no = (msg_no + len(produced) - 1) % 0xFFFF + 1
        sender.send_uadp(msgs)

    def _pack_uadp_messages(
        self,
        sender: PubSubSender,
        msg_cfg: UadpWriterGroupMessageDataType,
        msg_no: int,
        payloads: list[tuple[UInt16, UadpDataSetMessage]],
        promoted_fields: bool,
    ) -> list[UadpNetworkMessage]:
        """Pack DataSetMessages into NetworkMessages respecting
        MaxNetworkMessageSize (Part 14 6.2.5.5). Each DataSetMessage is encoded
        once and packed by size; the NetworkMessage header overhead is measured
        once. A DataSetMessage that does not fit into an empty NetworkMessage is
        split into chunks (7.2.4.4.4)."""
        has_payload_header = UadpNetworkMessageContentMask.PayloadHeader in msg_cfg.NetworkMessageContentMask
        max_size = int(self._cfg.MaxNetworkMessageSize or 0)
        if promoted_fields:
            single, _, _ = self._init_msg(sender, msg_cfg, msg_no)
            if has_payload_header:
                single.DataSetPayloadHeader = [writer_id for writer_id, _ in payloads]
            single.Payload = [ds_msg for _, ds_msg in payloads]
            return [single]
        msgs: list[UadpNetworkMessage] = []
        msg: UadpNetworkMessage | None = None
        payload: list[UadpDataSetMessage] = []
        data_size = 0
        base: int | None = None
        number = msg_no
        for writer_id, ds_msg in payloads:
            data = ds_msg.message_to_binary()
            while True:
                if msg is None:
                    msg, _, _ = self._init_msg(sender, msg_cfg, number)
                    msg.Payload = payload
                    if base is None and max_size > 0:
                        if has_payload_header:
                            msg.DataSetPayloadHeader = [UInt16(0)]
                        base = len(msg.to_binary()) - (3 if has_payload_header else 0)
                        msg.DataSetPayloadHeader.clear()
                if has_payload_header:
                    msg.DataSetPayloadHeader.append(writer_id)
                payload.append(ds_msg)
                data_size += len(data)
                if max_size <= 0:
                    break
                assert base is not None
                size = base + data_size
                if has_payload_header:
                    count = len(payload)
                    size += 1 + 2 * count + (2 * (count - 1) if count > 1 else 0)
                if size <= max_size:
                    break
                payload.pop()
                if has_payload_header:
                    msg.DataSetPayloadHeader.pop()
                data_size -= len(data)
                if payload:
                    msgs.append(msg)
                    msg = None
                    payload = []
                    data_size = 0
                    number = (number % 0xFFFF) + 1
                    continue
                chunked = self._chunk_dataset_message(sender, msg_cfg, number, writer_id, ds_msg)
                msgs.extend(chunked)
                msg = None
                payload = []
                data_size = 0
                number = (number + len(chunked) - 1) % 0xFFFF + 1
                break
        if msg is not None:
            msgs.append(msg)
        return msgs

    def _chunk_dataset_message(
        self,
        sender: PubSubSender,
        msg_cfg: UadpWriterGroupMessageDataType,
        msg_no: int,
        writer_id: UInt16,
        ds_msg: UadpDataSetMessage,
    ) -> list[UadpNetworkMessage]:
        """Split a DataSetMessage into chunk NetworkMessages (Part 14 7.2.4.4.4,
        Tables 158/159). All chunks except the last one have the same size.
        Every chunk references the DataSetWriter in its payload header (Table
        158), even when the group does not send payload headers. Chunks of a
        publish are numbered per DataSetWriter so a subscriber can tell them
        apart when the DataSetMessage carries no sequence number. The first
        chunk is encoded once with the full payload: if the whole chunked
        message fits into MaxNetworkMessageSize it is the only chunk, otherwise
        its encoded size minus the payload size gives the chunk overhead."""
        data = ds_msg.message_to_binary()
        sequence = ds_msg.Header.SequenceNo
        if sequence is None:
            seq = self._chunk_seq_no.get(writer_id, 0)
            self._chunk_seq_no[writer_id] = (seq + 1) % 0x10000
            sequence = UInt16(seq)
        max_size = int(self._cfg.MaxNetworkMessageSize or 0)
        chunk_msg, _, _ = self._init_msg(sender, msg_cfg, msg_no)
        chunk_msg.DataSetPayloadHeader = [writer_id]
        chunk_msg.Payload = UadpChunk(
            MessageSequenceNo=sequence,
            ChunkOffset=UInt32(0),
            TotalSize=UInt32(len(data)),
            ChunkData=Bytes(data),
        )
        encoded_size = len(chunk_msg.to_binary())
        if max_size <= 0 or encoded_size <= max_size:
            return [chunk_msg]
        chunk_size = max_size - (encoded_size - len(data))
        if chunk_size <= 0:
            raise UaError(f"MaxNetworkMessageSize {max_size} is too small to send UADP chunks")
        msgs: list[UadpNetworkMessage] = [chunk_msg]
        chunk_msg.Payload = UadpChunk(
            MessageSequenceNo=sequence,
            ChunkOffset=UInt32(0),
            TotalSize=UInt32(len(data)),
            ChunkData=Bytes(data[:chunk_size]),
        )
        msg_no = (msg_no % 0xFFFF) + 1
        for offset in range(chunk_size, len(data), chunk_size):
            chunk_msg, _, _ = self._init_msg(sender, msg_cfg, msg_no)
            chunk_msg.DataSetPayloadHeader = [writer_id]
            chunk_msg.Payload = UadpChunk(
                MessageSequenceNo=sequence,
                ChunkOffset=UInt32(offset),
                TotalSize=UInt32(len(data)),
                ChunkData=Bytes(data[offset : offset + chunk_size]),
            )
            msgs.append(chunk_msg)
            msg_no = (msg_no % 0xFFFF) + 1
        return msgs

    async def _generate_json(
        self, sender: JsonPubSubSender, ps: IPubSub, last_versions: dict[int, tuple[int, int]]
    ) -> None:
        msg_cfg = self.get_msg_cfg()
        if not isinstance(msg_cfg, JsonWriterGroupMessageDataType):
            raise UaError("Invalid message configuration type for JSON generation")
        mask = msg_cfg.NetworkMessageContentMask
        publisher_id = str(sender.get_publisher_id())
        if self._cfg.Name is None:
            raise UaError("JSON WriterGroup requires a Name")
        group_name = str(self._cfg.Name)
        items: list[tuple[DataSetWriter, JsonDataSetMsg, str]] = []
        event_items: list[tuple[DataSetWriter, JsonDataSetMsg, str]] = []
        for w in sorted(self._writer, key=lambda w: w.get_id()):
            if not w._cfg.Enabled:
                continue
            if w._cfg.Name is None:
                raise UaError("JSON DataSetWriter requires a Name")
            writer_name = str(w._cfg.Name)
            pds = ps.get_published_dataset(w._cfg.DataSetName)
            if pds is None:
                logger.error("Pds with name %s not found!", w._cfg.DataSetName)
                raise UaError("Error in Connection!")
            version = pds.dataset._meta.ConfigurationVersion
            current = (version.MajorVersion, version.MinorVersion)
            now = time.monotonic()
            if last_versions.get(w.get_id()) != current or w._metadata_due(now):
                await sender.send_json_metadata(
                    self._cfg,
                    w._cfg,
                    JsonMetaDataMsg(
                        PublisherId=publisher_id,
                        DataSetWriterId=w.get_id(),
                        WriterGroupName=group_name,
                        DataSetWriterName=writer_name,
                        MetaData=pds.dataset._meta,
                    ),
                )
                last_versions[w.get_id()] = current
                w._last_metadata_sent = now
            if isinstance(pds, PublishedEvents):
                if JsonNetworkMessageContentMask.DataSetMessageHeader not in mask:
                    raise UaError("JSON Event DataSetMessages require a DataSetMessageHeader")
                for event in await pds.drain_events():
                    event_items.append(
                        (
                            w,
                            await w.generate_json_event_dataset(pds, event, publisher_id, group_name),
                            str(pds.dataset._meta.DataSetClassId),
                        )
                    )
                continue
            items.append(
                (
                    w,
                    await w.generate_json_dataset(pds, publisher_id, group_name),
                    str(pds.dataset._meta.DataSetClassId),
                )
            )
        if not items and not event_items:
            return
        has_promoted_fields = any(dataset_message.promoted_fields for _, dataset_message, _ in items)
        if not items:
            batches: list[list[tuple[DataSetWriter, JsonDataSetMsg, str]]] = []
        elif JsonNetworkMessageContentMask.SingleDataSetMessage in mask or has_promoted_fields:
            batches = [[item] for item in items]
        elif JsonNetworkMessageContentMask.DataSetClassId in mask:
            grouped: dict[str, list[tuple[DataSetWriter, JsonDataSetMsg, str]]] = {}
            for item in items:
                grouped.setdefault(item[2], []).append(item)
            batches = list(grouped.values())
        else:
            batches = [items]
        for batch in batches:
            msg = JsonNetworkMsg(
                PublisherId=publisher_id,
                WriterGroupName=group_name,
                DataSetClassId=batch[0][2],
                Messages=[dataset_message for _, dataset_message, _ in batch],
            )
            writer_transport = batch[0][0]._cfg.TransportSettings if len(batch) == 1 else None
            writer_transport_override = isinstance(writer_transport, BrokerDataSetWriterTransportDataType) and (
                writer_transport.QueueName is not None
                or writer_transport.RequestedDeliveryGuarantee != BrokerTransportQualityOfService.NotSpecified
            )
            writer = batch[0][0]._cfg if len(batch) == 1 and (len(batches) > 1 or writer_transport_override) else None
            promoted_fields = batch[0][1].promoted_fields if len(batch) == 1 else None
            await sender.send_json_data(self._cfg, writer, encode_network_message(msg, mask), promoted_fields)
        for writer_config, event_message, class_id in event_items:
            event_network_message = JsonNetworkMsg(
                PublisherId=publisher_id,
                WriterGroupName=group_name,
                DataSetClassId=class_id,
                Messages=[event_message],
            )
            transport_settings = writer_config._cfg.TransportSettings
            writer_transport_override = isinstance(transport_settings, BrokerDataSetWriterTransportDataType) and (
                transport_settings.QueueName is not None
                or transport_settings.RequestedDeliveryGuarantee != BrokerTransportQualityOfService.NotSpecified
            )
            writer_route = writer_config._cfg if writer_transport_override else None
            await sender.send_json_data(
                self._cfg,
                writer_route,
                encode_network_message(event_network_message, mask),
                event_message.promoted_fields,
            )

    async def run(self, sender: PubSubSender, ps: IPubSub) -> None:
        try:
            logging.info("WriterGroup %s running with %s ms", self._cfg.Name, self._cfg.PublishingInterval)
            await self._set_state(PubSubState.Operational)
            msg_cfg = self.get_msg_cfg()
            versions: dict[int, tuple[int, int]] = {}
            failed = False
            consecutive_failures = 0
            while 1:
                if not self._cfg.Enabled:
                    if await self.get_state() != PubSubState.Disabled:
                        await self._set_state(PubSubState.Disabled)
                    await asyncio.sleep(self._cfg.PublishingInterval / 1000)
                    continue
                if await self.get_state() == PubSubState.Disabled:
                    await self._set_state(PubSubState.Operational)
                try:
                    if isinstance(msg_cfg, JsonWriterGroupMessageDataType):
                        await self._generate_json(cast(JsonPubSubSender, sender), ps, versions)
                    else:
                        await self._generate_uadp(cast(UadpPubSubSender, sender), ps)
                except Exception:
                    if not failed:
                        logging.exception("WriterGroup %s failed to publish", self._cfg.Name)
                    failed = True
                    consecutive_failures += 1
                    await self._set_state(PubSubState.Error)
                else:
                    if failed:
                        logging.info("WriterGroup %s recovered", self._cfg.Name)
                    failed = False
                    consecutive_failures = 0
                    if await self.get_state() == PubSubState.Error:
                        await self._set_state(PubSubState.Operational)
                delay = self._cfg.PublishingInterval / 1000
                if consecutive_failures:
                    delay = min(max(delay, 0.1) * 2 ** min(consecutive_failures - 1, 8), 30.0)
                await asyncio.sleep(delay)
            await self._set_state(PubSubState.Disabled)
        except Exception:
            await self._set_state(PubSubState.Error)
            raise

    def get_msg_cfg(self) -> UadpWriterGroupMessageDataType | JsonWriterGroupMessageDataType:
        if isinstance(self._cfg.MessageSettings, UadpWriterGroupMessageDataType):
            return self._cfg.MessageSettings
        if isinstance(self._cfg.MessageSettings, JsonWriterGroupMessageDataType):
            return self._cfg.MessageSettings
        raise Exception("Configuration error")

    async def _init_information_model(self, parent: Node, server: Server, pubsub: IPubSub | None) -> None:
        writer_grp_type = server.get_node(NodeIds.WriterGroupType)
        self._ps = pubsub
        nodes = await instantiate_util.instantiate(
            parent,
            writer_grp_type,
            ns=1,
            bname=browse_name(self._cfg.Name),
            instantiate_optional=False,
            dname=LocalizedText(self._cfg.Name, ""),
        )
        writer_gp_obj = nodes[0]
        self._node = writer_gp_obj
        await parent.add_reference(writer_gp_obj.nodeid, NodeId(Int32(ObjectIds.HasWriterGroup)))
        await parent.delete_reference(writer_gp_obj.nodeid, NodeIds.HasComponent)
        await self._init_node(writer_gp_obj, server)
        await self.set_node_value("0:SecurityMode", self._cfg.SecurityMode)
        await self.set_node_value(
            "0:MaxNetworkMessageSize",
            Variant(self._cfg.MaxNetworkMessageSize, VariantType.UInt32),
        )
        await self.set_node_value(
            "0:GroupProperties",
            Variant(
                self._cfg.GroupProperties,
                VariantType=VariantType.ExtensionObject,
                is_array=True,
            ),
        )
        if self._node is None:
            raise UaError("Writer node is not initialized")
        await self._node.add_variable_with_id(
            NodeId(NamespaceIndex=1),
            QualifiedName("SecurityGroupId", 0),
            Variant.from_python(self._cfg.SecurityGroupId),
        )
        await self._node.add_variable_with_id(
            NodeId(NamespaceIndex=Int16(1)),
            QualifiedName("SecurityKeyServices", 0),
            Variant(
                self._cfg.SecurityKeyServices,
                VariantType=VariantType.ExtensionObject,
                is_array=True,
            ),
            datatype=NodeIds.EndpointDescription,
        )
        await self.set_node_value("0:WriterGroupId", Variant(self._cfg.WriterGroupId, VariantType.UInt16))
        await self.set_node_value("0:PublishingInterval", self._cfg.PublishingInterval)
        await self.set_node_value("0:KeepAliveTime", self._cfg.KeepAliveTime)
        await self.set_node_value("0:Priority", Variant(self._cfg.WriterGroupId, VariantType.Byte))
        await self.set_node_value(
            "0:LocaleIds",
            Variant(self._cfg.LocaleIds, VariantType.String, is_array=True),
        )
        if self._cfg.HeaderLayoutUri is None:
            self._cfg.HeaderLayoutUri = ""
        await self.set_node_value("0:HeaderLayoutUri", self._cfg.HeaderLayoutUri)
        msg_cfg = self.get_msg_cfg()
        if isinstance(msg_cfg, JsonWriterGroupMessageDataType):
            nodes = await instantiate_util.instantiate(
                writer_gp_obj,
                server.get_node(NodeId(Int32(ObjectIds.JsonWriterGroupMessageType))),
                ns=1,
                bname=QualifiedName("MessageSettings", 0),
                dname=LocalizedText("MessageSettings"),
            )
            mask = await nodes[0].get_child_from_string("0:NetworkMessageContentMask")
            await mask.write_data_value(DataValue(Variant(msg_cfg.NetworkMessageContentMask, VariantType.UInt32)))
        else:
            await self._init_uadp_message_settings(writer_gp_obj, server, msg_cfg)

        for writer in self._writer:
            await writer._init_information_model(writer_gp_obj, server, pubsub)
        # @TODO add transport settings  DatagramWriterGroupTransportType
        # transport_settings = await wgrp.get_child("0:TransportSettings")
        # a = await wgrp.get_child("0:MessageSettings")
        # @TODO fill methods
        # add_w = await self._node.get_child("0:AddDataSetWriter")
        # remove_w = await self._node.get_child("0:RemoveDataSetWriter")

    async def _init_uadp_message_settings(
        self, parent: Node, server: Server, msg_cfg: UadpWriterGroupMessageDataType
    ) -> None:
        object_type_id = NodeId(Int32(ObjectIds.UadpWriterGroupMessageType))
        nodes = await instantiate_util.instantiate(
            parent,
            server.get_node(object_type_id),
            ns=1,
            bname=QualifiedName("MessageSettings", 0),
            dname=LocalizedText("MessageSettings"),
        )
        msg_settings = nodes[0]
        group_version = await msg_settings.get_child_from_string("0:GroupVersion")
        await group_version.write_data_value(DataValue.from_python(msg_cfg.GroupVersion))
        ordering = await msg_settings.get_child_from_string("0:DataSetOrdering")
        await ordering.write_data_value(DataValue.from_python(msg_cfg.DataSetOrdering))
        mask = await msg_settings.get_child_from_string("0:NetworkMessageContentMask")
        await mask.write_data_value(DataValue.from_python(msg_cfg.NetworkMessageContentMask))
        sampling_offset = await msg_settings.get_child_from_string("0:SamplingOffset")
        await sampling_offset.write_data_value(DataValue.from_python(msg_cfg.SamplingOffset))
        publishing_offset = await msg_settings.get_child_from_string("0:PublishingOffset")
        await publishing_offset.write_data_value(
            DataValue(Variant(msg_cfg.PublishingOffset, VariantType.Double, is_array=True))
        )
