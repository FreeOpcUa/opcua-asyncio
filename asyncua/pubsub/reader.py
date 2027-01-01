"""
Decodes DatasetMessages
unimplemented:
    DSReader:
        - 6.2.8.4 DataSetMetaData
        - implement messageSettings
        - inital value handling
        - DeltaRaw
        - enabled disabled of dataset and callback
        - Keyframecount update
        - implement state
    SubScribedDataSet:
        - all @TODO
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Literal, Self

from ..common import instantiate_util
from ..common.node import Node
from ..common.utils import Buffer
from ..ua.node_ids import NodeIds
from ..ua.object_ids import ObjectIds
from ..ua.uaerrors import UaError
from ..ua.uaprotocol_auto import (
    BrokerDataSetReaderTransportDataType,
    BrokerTransportQualityOfService,
    DataSetFieldContentMask,
    DataSetFieldFlags,
    DataSetReaderDataType,
    FieldMetaData,
    JsonDataSetMessageContentMask,
    JsonDataSetReaderMessageDataType,
    JsonNetworkMessageContentMask,
    PubSubState,
    ReaderGroupDataType,
    SubscribedDataSetMirrorDataType,
    TargetVariablesDataType,
)
from ..ua.uatypes import (
    DataValue,
    Int16,
    Int32,
    LocalizedText,
    NodeId,
    QualifiedName,
    StatusCode,
    String,
    UInt16,
    UInt32,
    Variant,
    VariantType,
)
from .dataset import DataSetField, DataSetMeta, DataSetValue, unpack_raw_field
from .information_model import PubSubInformationModel
from .json_message import JsonDataSetMsg, JsonMetaDataMsg, JsonNetworkMsg, decode_payload, decode_promoted_field
from .protocols import SubscribedDataSet
from .subscribed_dataset import (
    SubscribedDataSetMirror,
    SubScribedTargetVariables,
)
from .uadp import (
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
    UadpNetworkMessage,
    _unpack_payload,
)
from .utils import browse_name

if TYPE_CHECKING:
    from ..server.server import Server

logger = logging.getLogger(__name__)

_SEQ_MODULUS_UADP = 0x10000
_SEQ_MODULUS_JSON = 0x100000000
_REJECTS_BEFORE_SEQ_RESET = 16


def classify_sequence(sequence: int, last: int | None, modulus: int) -> Literal["new", "duplicate", "old", "invalid"]:
    """Classify a received sequence number against the last processed one (Part 14 §7.2.3).

    The spec formula ``(received - 1 - last) modulo 2^N`` (Table 152) bounds the
    result: below ``modulus // 4`` the message is newer and shall be processed,
    above ``modulus - modulus // 4`` it is older than or the same as the last
    processed message and shall be ignored, and anything in between is invalid
    and shall be ignored as well. ``last is None`` accepts the first message of
    a stream unconditionally.
    """
    if last is None:
        return "new"
    distance = (sequence - 1 - last) % modulus
    if distance == modulus - 1:
        return "duplicate"
    if distance < modulus // 4:
        return "new"
    if distance > modulus - modulus // 4:
        return "old"
    return "invalid"


def status_to_status_code(status: UInt16 | None) -> StatusCode:
    """Upgrade the header status to a full StatusCode."""
    return StatusCode(UInt32(((status or 0) & 0xFFFF) << 16))


def datavalue_from_variant(v: Variant, header: UadpDataSetMessageHeader) -> DataValue:
    """Upgrade a Variant-encoded field of a Data Key Frame to DataValue for our callback."""
    if v.VariantType == VariantType.StatusCode and isinstance(v.Value, StatusCode):
        return DataValue(
            None,
            v.Value,
            SourceTimestamp=None,
            ServerTimestamp=header.Timestamp,
            SourcePicoseconds=None,
            ServerPicoseconds=header.PicoSeconds,
        )
    if v.VariantType == VariantType.DataValue and isinstance(v.Value, DataValue):
        embedded = v.Value
        if embedded.ServerTimestamp is None:
            embedded.ServerTimestamp = header.Timestamp
        if embedded.ServerPicoseconds is None:
            embedded.ServerPicoseconds = header.PicoSeconds
        return embedded
    return DataValue(
        v,
        status_to_status_code(header.Status),
        SourceTimestamp=None,
        ServerTimestamp=header.Timestamp,
        SourcePicoseconds=None,
        ServerPicoseconds=header.PicoSeconds,
    )


class DataSetReader(PubSubInformationModel):
    """
    Reads a Pubsub Message
    """

    __reader_cnt = 0

    def __init__(
        self,
        cfg: DataSetReaderDataType | None = None,
        subscribed: SubscribedDataSet | None = None,
    ) -> None:
        super().__init__()
        if cfg is None:
            self._cfg = DataSetReaderDataType()
        else:
            self._cfg = cfg
        self._meta = DataSetMeta(self._cfg.DataSetMetaData)
        self._subscribed: SubscribedDataSet | None = None
        if subscribed is not None:
            self._subscribed = subscribed
            get_subscribed_dataset = getattr(self._subscribed, "get_subscribed_dataset", None)
            if callable(get_subscribed_dataset):
                self._cfg.SubscribedDataSet = get_subscribed_dataset()
        self._task: asyncio.Task[None] | None = None
        self.timeout_ev: asyncio.Event | None = None
        self._seq_state: dict[tuple[str, int], int] = {}
        self._seq_rejects: dict[tuple[str, int], int] = {}

    @classmethod
    def new_json(
        cls,
        publisher_id: Variant,
        dataset_writer_id: UInt16,
        meta: DataSetMeta | None = None,
        name: str | None = None,
        enabled: bool | None = True,
        subscribed: SubscribedDataSet | None = None,
        *,
        writer_group_id: UInt16 = UInt16(0),
        network_mask: JsonNetworkMessageContentMask | None = None,
        message_mask: JsonDataSetMessageContentMask | None = None,
        field_mask: DataSetFieldContentMask | None = None,
        queue_name: String | None = None,
        metadata_queue_name: String | None = None,
        qos: BrokerTransportQualityOfService = BrokerTransportQualityOfService.AtLeastOnce,
    ) -> Self:
        """
        Create a DataSetReader for JSON
        publisher_id: PublisherId of the publisher as Variant, the publisher id of JSON messages is a string
        dataset_writer_id: DataSetWriterId to read, 0 is a wildcard
        field_mask: DataSetFieldContentMask of the published fields, e.g. to decode DataValue wrappers
        queue_name: MQTT topic filter of the data messages, default is all data topics of the publisher
        metadata_queue_name: MQTT topic filter of the metadata messages
        """
        o = cls.new(publisher_id, writer_group_id, dataset_writer_id, meta, name, enabled, subscribed)
        if field_mask is not None:
            o._cfg.DataSetFieldContentMask = field_mask
        if network_mask is None:
            network_mask = (
                JsonNetworkMessageContentMask.NetworkMessageHeader
                | JsonNetworkMessageContentMask.DataSetMessageHeader
                | JsonNetworkMessageContentMask.PublisherId
                | JsonNetworkMessageContentMask.WriterGroupName
            )
        o._cfg.MessageSettings = JsonDataSetReaderMessageDataType(
            NetworkMessageContentMask=network_mask,
            DataSetMessageContentMask=message_mask if message_mask is not None else JsonDataSetMessageContentMask(0),
        )
        # §7.3.4.5: NotSpecified inherits the connection default QoS
        o._cfg.TransportSettings = BrokerDataSetReaderTransportDataType(
            QueueName=queue_name,
            MetaDataQueueName=metadata_queue_name,
            RequestedDeliveryGuarantee=qos,
        )
        return o

    @classmethod
    def new(
        cls,
        publisherId: Variant,
        writer_group_id: UInt16,
        dataset_writer_id: UInt16,
        meta: DataSetMeta | None = None,
        name: str | None = None,
        enabled: bool | None = False,
        subscribed: SubscribedDataSet | None = None,
    ) -> Self:
        if name is None:
            name = f"Reader{cls.__reader_cnt}"
            cls.__reader_cnt += 1
        cfg = DataSetReaderDataType(
            Name=String(name),
            PublisherId=publisherId,
            Enabled=bool(enabled),
            WriterGroupId=writer_group_id,
            DataSetWriterId=dataset_writer_id,
        )
        o = cls(cfg, subscribed)
        if meta is not None:
            o._meta = meta
            o._cfg.DataSetMetaData = meta._meta
        return o

    def set_subscribed(self, subscribed: SubscribedDataSet) -> None:
        self._subscribed = subscribed

    async def set_meta_data(self, meta: DataSetMeta) -> None:
        self._meta = meta
        self._cfg.DataSetMetaData = meta._meta

    def _delta_field_value(self, no: UInt16, value: DataValue) -> DataSetValue:
        try:
            meta = self._meta._fields[no]
        except IndexError:
            raise UaError(f"UADP DeltaFrame references unknown field index {no}") from None
        return DataSetValue(meta.Name, value, meta)

    async def handle_dataset(self, ds: UadpDataSetMessage) -> None:
        if self.timeout_ev is not None:
            self.timeout_ev.set()
        if isinstance(ds, UadpDataSetKeepAlive):
            return
        if not ds.Header.Valid:
            logger.debug("DataSet %s: skipping a DataSetMessage marked as not valid", self._cfg.Name)
            return
        if isinstance(ds, UadpDataSetDataValue):
            fields = [DataSetValue(m.Name, d, m) for d, m in zip(ds.Data, self._meta._fields)]
        elif isinstance(ds, UadpDataSetDeltaDataValue):
            fields = [self._delta_field_value(d.No, d.Value) for d in ds.Data]
        elif isinstance(ds, UadpDataSetVariant):
            fields = [
                DataSetValue(m.Name, datavalue_from_variant(d, ds.Header), m)
                for d, m in zip(ds.Data, self._meta._fields)
            ]
        elif isinstance(ds, UadpDataSetDeltaVariant):
            fields = [self._delta_field_value(d.No, datavalue_from_variant(d.Value, ds.Header)) for d in ds.Data]
        elif isinstance(ds, UadpDataSetRaw):
            values = self._datavalues_from_raw(ds, ds.Header)
            fields = [DataSetValue(m.Name, d, m) for d, m in zip(values, self._meta._fields)]
        else:
            raise NotImplementedError(f"Not implemented Dataset for Reader {ds}")
        if self._subscribed:
            await self._subscribed.on_dataset_received(self._meta, fields)
        else:
            logger.warning("DataSet %s: got Message without a SubscribedDataSet Handler", self._cfg.Name)

    def _publisher_matches(self, publisher_id: str | None) -> bool:
        wanted = self._cfg.PublisherId
        if publisher_id is None or wanted is None or wanted.Value is None:
            return True
        return str(wanted.Value) == publisher_id

    def _writer_matches(self, writer_id: int | None) -> bool:
        return writer_id is None or self._cfg.DataSetWriterId in (0, writer_id)

    def _accept_sequence(
        self, publisher_id: str | None, writer_id: int | None, sequence: int | None, modulus: int
    ) -> bool:
        if publisher_id is None or writer_id is None or sequence is None:
            return True
        key = (publisher_id, int(writer_id))
        verdict = classify_sequence(sequence, self._seq_state.get(key), modulus)
        if verdict == "invalid":
            self._seq_state.pop(key, None)
        if verdict != "new":
            rejected = self._seq_rejects.get(key, 0) + 1
            if rejected >= _REJECTS_BEFORE_SEQ_RESET:
                self._seq_state.pop(key, None)
                rejected = 0
            self._seq_rejects[key] = rejected
            logger.debug(
                "%s: dropping %s message from publisher %s, DataSetWriter %s (sequence %s)",
                self._cfg.Name,
                verdict,
                publisher_id,
                writer_id,
                sequence,
            )
            return False
        self._seq_state[key] = sequence
        self._seq_rejects.pop(key, None)
        return True

    async def handle_json_message(self, msg: JsonNetworkMsg) -> bool:
        """Handles a JSON NetworkMessage, returns True if a DataSetMessage was delivered to this reader"""
        if not self._cfg.Enabled or not self._publisher_matches(msg.PublisherId):
            return False
        delivered = False
        for ds in msg.Messages:
            if not self._publisher_matches(ds.PublisherId) or not self._writer_matches(ds.DataSetWriterId):
                continue
            if ds.RawPayload is None:
                if self.timeout_ev is not None:
                    self.timeout_ev.set()
                continue
            publisher = ds.PublisherId if ds.PublisherId is not None else msg.PublisherId
            if not self._accept_sequence(publisher, ds.DataSetWriterId, ds.SequenceNumber, _SEQ_MODULUS_JSON):
                continue
            if self.timeout_ev is not None:
                self.timeout_ev.set()
            await self.handle_json_dataset(ds, msg.promoted_fields)
            delivered = True
        return delivered

    async def handle_json_dataset(self, ds: JsonDataSetMsg, promoted_fields: dict[str, str] | None = None) -> None:
        if ds.RawPayload is None:
            return
        namespaces = tuple(self._meta._meta.Namespaces)
        values = decode_payload(
            ds.RawPayload,
            self._meta._meta.Fields,
            self._json_mask,
            namespaces,
            self._cfg.DataSetFieldContentMask,
        )
        metadata_fields = {str(field.Name): field for field in self._meta._meta.Fields if field.Name is not None}
        for name, encoded in (promoted_fields or {}).items():
            metadata_field = metadata_fields.get(name)
            if metadata_field is not None and DataSetFieldFlags.PromotedField in metadata_field.FieldFlags:
                values[name] = decode_promoted_field(encoded, metadata_field, namespaces)
        fields = []
        for name, value in values.items():
            meta_field = self._meta.get_field(name) or DataSetField(FieldMetaData(Name=name))
            if value.ServerTimestamp is None and ds.Timestamp is not None:
                value.ServerTimestamp = ds.Timestamp
            fields.append(DataSetValue(name, value, meta_field))
        if self._subscribed:
            await self._subscribed.on_dataset_received(self._meta, fields)
        else:
            logger.warning("DataSet %s: got Message without a SubscribedDataSet Handler", self._cfg.Name)

    async def handle_json_metadata(self, msg: JsonMetaDataMsg) -> None:
        if not self._publisher_matches(msg.PublisherId) or not self._writer_matches(msg.DataSetWriterId):
            return
        await self.set_meta_data(DataSetMeta(msg.MetaData))

    @property
    def _json_mask(self) -> JsonDataSetMessageContentMask | None:
        settings = self._cfg.MessageSettings
        if isinstance(settings, JsonDataSetReaderMessageDataType):
            return settings.DataSetMessageContentMask
        return None

    @property
    def _json_network_mask(self) -> JsonNetworkMessageContentMask | None:
        settings = self._cfg.MessageSettings
        if isinstance(settings, JsonDataSetReaderMessageDataType):
            return settings.NetworkMessageContentMask
        return None

    def _datavalues_from_raw(self, data: UadpDataSetRaw, header: UadpDataSetMessageHeader) -> list[DataValue]:
        """Converts Raw dataset to DataValue"""
        buf = Buffer(data.Data)
        values = []
        for field in self._meta._fields:
            v = unpack_raw_field(field, buf)
            values.append(
                DataValue(
                    Variant(v, VariantType(field.BuiltInType)),
                    status_to_status_code(header.Status),
                    SourceTimestamp=None,
                    ServerTimestamp=header.Timestamp,
                    SourcePicoseconds=None,
                    ServerPicoseconds=header.PicoSeconds,
                )
            )
        return values

    async def _timeout_task(self) -> None:
        await self._set_state(PubSubState.Operational)
        # Check if timeouted
        if self._subscribed:
            await self._subscribed.on_state_change(self._meta, PubSubState.Operational)
        timed_out = False
        missed_timeouts = 0
        while 1:
            if self._cfg.MessageReceiveTimeout == 0 or self.timeout_ev is None:
                await asyncio.sleep(0.1)
            else:
                try:
                    async with asyncio.timeout(self._cfg.MessageReceiveTimeout / 1000):
                        await self.timeout_ev.wait()
                    self.timeout_ev.clear()
                except TimeoutError:
                    missed_timeouts += 1
                    if missed_timeouts == 2:
                        self._seq_state.clear()
                    if not timed_out:
                        timed_out = True
                        logger.warning("%s: Timed out", self._cfg.Name)
                        await self._set_state(PubSubState.Error)
                        if self._subscribed:
                            await self._subscribed.on_state_change(self._meta, PubSubState.Error)
                else:
                    missed_timeouts = 0
                    if timed_out:
                        timed_out = False
                        logger.info("%s: recovered from message timeout", self._cfg.Name)
                        await self._set_state(PubSubState.Operational)
                        if self._subscribed:
                            await self._subscribed.on_state_change(self._meta, PubSubState.Operational)

    async def start(self) -> None:
        self._seq_state.clear()
        self._seq_rejects.clear()
        self.timeout_ev = asyncio.Event()
        self._task = asyncio.create_task(self._timeout_task())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await self._set_state(PubSubState.Disabled)
            if self._subscribed:
                await self._subscribed.on_state_change(self._meta, PubSubState.Disabled)
            await asyncio.wait([self._task])

    async def _init_information_model(self, parent: Node, server: Server) -> None:
        """
        Inits the information model
        """
        reader_grp_type = server.get_node(NodeIds.DataSetReaderType)
        nodes = await instantiate_util.instantiate(
            parent,
            reader_grp_type,
            ns=1,
            bname=browse_name(self._cfg.Name),
            instantiate_optional=False,
            dname=LocalizedText(self._cfg.Name, ""),
        )
        reader_obj = nodes[0]
        await self._init_node(reader_obj, server)
        await parent.add_reference(reader_obj.nodeid, NodeId(Int32(ObjectIds.HasDataSetReader)))
        await parent.delete_reference(reader_obj.nodeid, NodeIds.HasComponent)
        # @FIXME currently the datatype is wrong in the AddressSpace! Need to change schema generator
        await self.set_node_value("0:PublisherId", Variant.from_python(str(self._cfg.PublisherId)))
        await self.set_node_value("0:WriterGroupId", self._cfg.WriterGroupId)
        await self.set_node_value("0:DataSetMetaData", self._cfg.DataSetMetaData)
        await self.set_node_value("0:DataSetFieldContentMask", self._cfg.DataSetFieldContentMask)
        await self.set_node_value("0:MessageReceiveTimeout", self._cfg.MessageReceiveTimeout)
        await self.set_node_value("0:KeyFrameCount", Variant(self._cfg.KeyFrameCount, VariantType.UInt32))
        if self._cfg.HeaderLayoutUri is None:
            self._cfg.HeaderLayoutUri = ""
        await self.set_node_value("0:HeaderLayoutUri", self._cfg.HeaderLayoutUri)
        # await self.set_node_value("0:SecurityMode", self._cfg.SecurityMode)
        # await self.set_node_value("0:SecurityGroupId", self._cfg.SecurityGroupId)
        # await self.set_node_value("0:SecurityKeyServices", self._cfg.SecurityKeyServices)
        await self.set_node_value(
            "0:DataSetReaderProperties",
            Variant(
                self._cfg.DataSetReaderProperties,
                VariantType.ExtensionObject,
                is_array=True,
            ),
        )
        """ @TODO
        # "0:Enabled" ignore for now
        TransportSettings
        MessageSettings
        """
        subscribed_cfg = self._cfg.SubscribedDataSet
        if self._subscribed is not None:
            if isinstance(subscribed_cfg, SubscribedDataSetMirrorDataType):
                self._subscribed = SubscribedDataSetMirror(subscribed_cfg, reader_obj)
            elif isinstance(subscribed_cfg, TargetVariablesDataType):
                self._subscribed = SubScribedTargetVariables(server, subscribed_cfg)
        if self._subscribed is not None:
            if isinstance(self._subscribed, SubScribedTargetVariables):
                nodes = await instantiate_util.instantiate(
                    reader_obj,
                    server.get_node(NodeIds.TargetVariablesType),
                    bname=QualifiedName("SubscribedDataSet", 0),
                    dname=LocalizedText("SubscribedDataSet"),
                    ns=1,
                    instantiate_optional=False,
                )
                await self.set_node_value(
                    "0:SubscribedDataSet/0:TargetVariables",
                    self._subscribed._cfg.TargetVariables,
                )
            elif isinstance(self._subscribed, SubscribedDataSetMirror):
                nodes = await instantiate_util.instantiate(
                    reader_obj,
                    server.get_node(NodeIds.SubscribedDataSetMirrorType),
                    bname=QualifiedName("SubscribedDataSet", 0),
                    dname=LocalizedText("SubscribedDataSet"),
                    ns=1,
                    instantiate_optional=False,
                )
        # @TODO fill methods
        # add_r = await self._node.get_child("0:CreateTargetVariables")
        # remove_r = await self._node.get_child("0:CreateDataSetMirror")


_CHUNK_TOTAL_SIZE_LIMIT = 1 << 20
_CHUNK_PENDING_LIMIT = 16
_CHUNK_TIMEOUT = 30.0


class _PendingChunks:
    """Buffers the chunks of a chunked NetworkMessage payload (Part 14 7.2.4.4.4)."""

    def __init__(self, sequence: UInt16, total_size: int, updated: float) -> None:
        self.sequence = sequence
        self.total_size = total_size
        self.parts: dict[int, bytes] = {}
        self.received = 0
        self.updated = updated


class ReaderGroup(PubSubInformationModel):
    """
    Manages different reader
    """

    __reader_cnt = 0

    def __init__(self, cfg: ReaderGroupDataType) -> None:
        super().__init__()
        self._cfg = cfg
        self._reader = [DataSetReader(r) for r in cfg.DataSetReaders]
        self._tasks = None
        self._chunk_buffers: dict[tuple[str, UInt16 | None, UInt16], _PendingChunks] = {}

    @classmethod
    def new(
        cls,
        name: str | None = None,
        reader: list[DataSetReader] | None = None,
        enable: bool = False,
    ) -> Self:
        obj = cls(ReaderGroupDataType())
        obj._reader = reader if reader is not None else []
        if name is not None:
            obj._cfg.Name = name
        else:
            obj._cfg.Name = "Reader" + str(cls.__reader_cnt)
            cls.__reader_cnt += 1
        obj._cfg.Enabled = enable
        return obj

    def get_name(self) -> String | None:
        return self._cfg.Name

    async def set_name(self) -> String | None:
        return self._cfg.Name

    async def add_dataset_reader(self, reader: DataSetReader) -> None:
        self._reader.append(reader)
        self._cfg.DataSetReaders.append(reader._cfg)
        if self._node is not None and self._server is not None:
            await reader._init_information_model(self._node, self._server)

    async def _handle_payload(
        self, reader: DataSetReader, payload: UadpDataSetMessage, publisher_id: str | None, writer_id: int | None
    ) -> bool:
        if isinstance(payload, UadpDataSetSkipped):
            return False
        if isinstance(payload, UadpDataSetKeepAlive):
            if reader.timeout_ev is not None:
                reader.timeout_ev.set()
            return True
        if not reader._accept_sequence(publisher_id, writer_id, payload.Header.SequenceNo, _SEQ_MODULUS_UADP):
            return False
        try:
            await reader.handle_dataset(payload)
        except Exception:
            logger.exception(
                "DataSetReader %s failed to handle a DataSetMessage",
                reader._cfg.Name,
            )
        return True

    async def handle_msg(self, msg: UadpNetworkMessage) -> None:
        if isinstance(msg.Payload, UadpChunk):
            assembled = self._collect_chunk(msg)
            if assembled is None:
                return
            msg.Payload = assembled
        pubid = Variant.from_python(msg.Header.PublisherId)
        if msg.GroupHeader is not None:
            writer_group_id = msg.GroupHeader.WriterGroupId
        else:
            writer_group_id = None
        payload = msg.Payload
        if not isinstance(payload, list):
            logger.debug(
                "Skipping UadpNetworkMessage with %s payload for reader group %s",
                type(payload).__name__,
                self._cfg.Name,
            )
            return
        publisher_id = str(msg.Header.PublisherId) if msg.Header.PublisherId is not None else None
        if msg.DataSetPayloadHeader:
            ds_writer_ids = msg.DataSetPayloadHeader
            if len(ds_writer_ids) > len(payload):
                logger.warning(
                    "UadpNetworkMessage declares more DataSetWriterIds (%d) than DataSetMessages (%d), skipping",
                    len(ds_writer_ids),
                    len(payload),
                )
                return
        else:
            logger.info("Got UadpMessage without Payload header!")
            # This raw"fixed layout" is extremely hard to parse, because without DataSetWriterIds,
            # you must deal out DataSetMessages to readers (filtered PublisherId & WriterGroupId)
            # by their DataSetOffset.
            # FIXME: For now, wildcard readers get everything.
            ds_writer_ids = [UInt16(0)] * len(payload)
        found_reader = False
        for reader in self._reader:
            # Check if the message is for this reader
            # NOTE: WriterGroupId = 0 and DataSetWriterId = 0 are wildcards
            if reader._cfg.Enabled:
                if reader._cfg.PublisherId == pubid:
                    if reader._cfg.WriterGroupId == 0 or reader._cfg.WriterGroupId == writer_group_id:
                        for i, ds_w_id in enumerate(ds_writer_ids):
                            if reader._cfg.DataSetWriterId in (0, ds_w_id):
                                writer_id = ds_w_id if msg.DataSetPayloadHeader else None
                                if await self._handle_payload(reader, payload[i], publisher_id, writer_id):
                                    found_reader = True
        if not found_reader:
            logger.info("Got Message with no matching reader: %s %s!", msg.Header.PublisherId, msg)

    def _collect_chunk(self, msg: UadpNetworkMessage) -> list[UadpDataSetMessage] | None:
        """Buffer a chunk of a chunked NetworkMessage payload (Part 14 7.2.4.4.4)
        and return the reassembled DataSetMessages once the payload is complete.
        Chunks may arrive out of order; a new MessageSequenceNumber supersedes an
        incomplete previous payload."""
        if not isinstance(msg.Payload, UadpChunk):
            return None
        chunk = msg.Payload
        if not msg.DataSetPayloadHeader:
            logger.debug("Skipping UADP chunk without a payload header")
            return None
        writer_id = msg.DataSetPayloadHeader[0]
        if not self._is_dataset_writer_subscribed(writer_id):
            logger.debug("Skipping UADP chunk for unsubscribed DataSetWriterId %s", writer_id)
            return None
        total_size = int(chunk.TotalSize)
        if total_size <= 0 or total_size > _CHUNK_TOTAL_SIZE_LIMIT:
            logger.warning("Discarding UADP chunk with an invalid TotalSize %s", total_size)
            return None
        offset = int(chunk.ChunkOffset)
        if offset + len(chunk.ChunkData) > total_size:
            logger.warning("Discarding UADP chunk beyond the announced TotalSize")
            return None
        key = (
            str(Variant.from_python(msg.Header.PublisherId)),
            msg.GroupHeader.WriterGroupId if msg.GroupHeader is not None else None,
            writer_id,
        )
        now = time.monotonic()
        self._expire_chunk_buffers(now)
        pending = self._chunk_buffers.get(key)
        if pending is None or pending.sequence != chunk.MessageSequenceNo or pending.total_size != total_size:
            while len(self._chunk_buffers) >= _CHUNK_PENDING_LIMIT:
                oldest = min(self._chunk_buffers, key=lambda k: self._chunk_buffers[k].updated)
                del self._chunk_buffers[oldest]
            pending = _PendingChunks(sequence=chunk.MessageSequenceNo, total_size=total_size, updated=now)
            self._chunk_buffers[key] = pending
        if offset not in pending.parts:
            pending.parts[offset] = chunk.ChunkData
            pending.received += len(chunk.ChunkData)
        pending.updated = now
        if pending.received < pending.total_size:
            return None
        del self._chunk_buffers[key]
        data = bytearray()
        next_offset = 0
        for chunk_offset in sorted(pending.parts):
            if chunk_offset != next_offset:
                logger.warning("Discarding UADP chunk payload with a gap or inconsistent size")
                return None
            data += pending.parts[chunk_offset]
            next_offset = chunk_offset + len(pending.parts[chunk_offset])
        if next_offset != pending.total_size:
            logger.warning("Discarding UADP chunk payload with an inconsistent size")
            return None
        return _unpack_payload(Buffer(bytes(data)), 1)

    def _is_dataset_writer_subscribed(self, writer_id: UInt16) -> bool:
        return any(reader._cfg.Enabled and reader._cfg.DataSetWriterId in (0, writer_id) for reader in self._reader)

    def _expire_chunk_buffers(self, now: float) -> None:
        expired = [key for key, pending in self._chunk_buffers.items() if now - pending.updated > _CHUNK_TIMEOUT]
        for key in expired:
            del self._chunk_buffers[key]

    async def start(self) -> None:
        await self._set_state(PubSubState.Operational)
        try:
            for reader in self._reader:
                await reader.start()
        except Exception:
            await self._set_state(PubSubState.Error)
            raise

    async def stop(self) -> None:
        await self._set_state(PubSubState.Disabled)
        self._chunk_buffers.clear()
        for reader in self._reader:
            await reader.stop()

    async def _init_information_model(self, parent: Node, server: Server) -> None:
        """
        Inits the information model
        """
        reader_grp_type = server.get_node(NodeIds.ReaderGroupType)
        nodes = await instantiate_util.instantiate(
            parent,
            reader_grp_type,
            ns=1,
            bname=browse_name(self._cfg.Name),
            instantiate_optional=False,
            dname=LocalizedText(self._cfg.Name, ""),
        )
        reader_gp_obj = nodes[0]
        await self._init_node(reader_gp_obj, server)
        await parent.add_reference(reader_gp_obj.nodeid, NodeId(Int32(ObjectIds.HasReaderGroup)))
        await parent.delete_reference(reader_gp_obj.nodeid, NodeIds.HasComponent)
        await self.set_node_value("0:SecurityMode", self._cfg.SecurityMode)
        await self.set_node_value(
            "0:MaxNetworkMessageSize",
            Variant(self._cfg.MaxNetworkMessageSize, VariantType.UInt32),
        )
        if self._node is not None:
            await self._node.add_variable_with_id(
                NodeId(NamespaceIndex=Int16(1)),
                QualifiedName("SecurityGroupId", 0),
                Variant.from_python(self._cfg.SecurityGroupId),
            )
        else:
            logger.warning("self._node is None, cannot add variable")
        await self.set_node_value(
            "0:GroupProperties",
            Variant(self._cfg.GroupProperties, VariantType.ExtensionObject, is_array=True),
        )
        # await self._node.add_variable(NodeId(NamespaceIndex=1), "0:SecurityKeyServices", Variant(self._cfg.SecurityKeyServices, VariantType.ExtensionObject, is_array=True), VariantType.ExtensionObject)
        # @TODO fill methods
        # add_r = await self._node.get_child("0:AddDataSetReader")
        # remove_r = await self._node.get_child("0:RemoveDataSetReader")

        for reader in self._reader:
            await reader._init_information_model(reader_gp_obj, server)
