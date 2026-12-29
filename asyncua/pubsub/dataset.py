"""
A DataSet (ds) describes the data of pubsub
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC
from typing import TYPE_CHECKING, Any, Self

from ..common import instantiate_util
from ..common.events import Event
from ..common.methods import uamethod
from ..common.node import Node
from ..common.utils import Buffer
from ..pubsub.information_model import PubSubInformationModel
from ..ua import DataSetMetaDataType, FieldMetaData, LocalizedText, NodeIds, String
from ..ua.attribute_ids import AttributeIds
from ..ua.status_codes import StatusCodes
from ..ua.ua_binary import Primitives, pack_uatype, unpack_uatype
from ..ua.uaerrors import UaError, UaStatusCodeError
from ..ua.uaprotocol_auto import (
    ConfigurationVersionDataType,
    ContentFilter,
    DataSetFieldFlags,
    EventFilter,
    PublishedDataItemsDataType,
    PublishedDataSetDataType,
    PublishedEventsDataType,
    PublishedVariableDataType,
    SimpleAttributeOperand,
)
from ..ua.uatypes import (
    Boolean,
    Byte,
    DataValue,
    DateTime,
    Guid,
    Int16,
    Int32,
    NodeId,
    QualifiedName,
    StatusCode,
    UInt32,
    ValueRank,
    Variant,
    VariantType,
    extension_objects_by_datatype,
)
from .utils import browse_name, version_time_now

if TYPE_CHECKING:
    from ..server.server import Server

logger = logging.getLogger(__name__)


def _get_datatype_or_built_in(datatype: NodeId | VariantType | int) -> tuple[NodeId, Byte]:
    """
    Returns the DataType NodeId and the corresponding BuiltIn number if
    possible to determine.
    """
    if isinstance(datatype, VariantType):
        dt = NodeId(Int32(datatype))
        built_in = Byte(datatype.value)
        return (dt, built_in)

    if isinstance(datatype, int):  # Assume it's in ObjectIds
        datatype = NodeId(Int32(datatype))

    if datatype.NamespaceIndex == 0 and isinstance(datatype.Identifier, int) and datatype.Identifier < 24:
        dt = datatype
        built_in = Byte(datatype.Identifier)
    else:
        dt = datatype
        built_in = Byte(0)
    return (dt, built_in)


class DataSetField:
    """
    DataSetField class describes the content of a field
    """

    def __init__(self, meta: FieldMetaData | None = None) -> None:
        if meta is None:
            self._meta = FieldMetaData(DataSetFieldId=uuid.uuid4(), FieldFlags=DataSetFieldFlags(0))
        else:
            self._meta = meta

    @classmethod
    def CreateScalar(
        cls, name: String, datatype: NodeId | VariantType | int, max_string_length: int | None = None
    ) -> Self:
        """
        Creates a scalar Field with datatype and name
        """
        datatype_nid, built_in = _get_datatype_or_built_in(datatype)
        meta = FieldMetaData(
            Name=name,
            DataSetFieldId=uuid.uuid4(),
            FieldFlags=DataSetFieldFlags(0),
            BuiltInType=built_in,
            DataType=datatype_nid,
            ValueRank=Int32(-1),
        )
        if max_string_length is not None:
            meta.MaxStringLength = UInt32(max_string_length)
        return cls(meta)

    @classmethod
    def CreateArray(
        cls, name: String, datatype: NodeId | VariantType | int, array_dimensions: list[int] | None = None
    ) -> Self:
        """
        Creates a scalar Field with datatype and name
        """
        datatype_nid, built_in = _get_datatype_or_built_in(datatype)
        meta = FieldMetaData(
            Name=name,
            DataSetFieldId=uuid.uuid4(),
            FieldFlags=DataSetFieldFlags(0),
            BuiltInType=built_in,
            DataType=datatype_nid,
            ValueRank=Int32(1),
        )
        if array_dimensions is not None:
            meta.ArrayDimensions = [UInt32(dimension) for dimension in array_dimensions]
        return cls(meta)

    def set_promoted(self, promoted: bool) -> None:
        self._meta.FieldFlags = DataSetFieldFlags.PromotedField if promoted else DataSetFieldFlags(0)

    def get_promoted(self) -> bool:
        return True if DataSetFieldFlags.PromotedField in self._meta.FieldFlags else False

    def get_dataset_field_id(self) -> Guid:
        return self._meta.DataSetFieldId

    @property
    def Description(self) -> LocalizedText:
        return self._meta.Description

    @property
    def DataSetFieldId(self) -> Guid:
        return self._meta.DataSetFieldId

    @property
    def Name(self) -> String | None:
        return self._meta.Name

    @property
    def ArrayDimensions(self) -> list[UInt32] | None:
        return self._meta.ArrayDimensions

    @property
    def MaxStringLength(self) -> UInt32:
        return self._meta.MaxStringLength

    @property
    def ValueRank(self) -> Int32:
        return self._meta.ValueRank

    @property
    def DataType(self) -> NodeId:
        return self._meta.DataType

    @property
    def BuiltInType(self) -> Byte:
        return self._meta.BuiltInType

    def get_config(self) -> FieldMetaData:
        return self._meta

    def get_datatype_name(self) -> str:
        """
        returns the name of DataType
        """
        if self._meta.BuiltInType != 0:
            return VariantType(self._meta.BuiltInType).name
        return extension_objects_by_datatype[self._meta.DataType].__name__


_RAW_FORBIDDEN_BUILTIN_TYPES = frozenset(
    {
        int(VariantType.XmlElement),
        int(VariantType.NodeId),
        int(VariantType.ExpandedNodeId),
        int(VariantType.QualifiedName),
        int(VariantType.LocalizedText),
        int(VariantType.DataValue),
        int(VariantType.DiagnosticInfo),
    }
)

_RAW_VARIABLE_LENGTH_TYPES = (int(VariantType.String), int(VariantType.ByteString))

_RAW_FIXED_ELEMENT_SIZES = {
    int(VariantType.Boolean): 1,
    int(VariantType.SByte): 1,
    int(VariantType.Byte): 1,
    int(VariantType.Int16): 2,
    int(VariantType.UInt16): 2,
    int(VariantType.Int32): 4,
    int(VariantType.UInt32): 4,
    int(VariantType.Int64): 8,
    int(VariantType.UInt64): 8,
    int(VariantType.Float): 4,
    int(VariantType.Double): 8,
    int(VariantType.DateTime): 8,
    int(VariantType.Guid): 16,
}


def _raw_default_value(builtin_type: int) -> Any:
    if builtin_type == int(VariantType.Boolean):
        return False
    if builtin_type == int(VariantType.String):
        return ""
    if builtin_type == int(VariantType.ByteString):
        return b""
    if builtin_type == int(VariantType.DateTime):
        return DateTime(1601, 1, 1, tzinfo=UTC)
    if builtin_type == int(VariantType.Guid):
        return Guid(int=0)
    return 0


def _raw_array_element_count(field: DataSetField) -> int:
    count = 1
    for dimension in field.ArrayDimensions or []:
        count *= int(dimension)
    return count


def _raw_field_violations(field: DataSetField) -> list[str]:
    builtin = field.BuiltInType
    rank = field.ValueRank
    if not builtin:
        return [f"field {field.Name} has no BuiltInType"]
    violations = []
    if builtin in _RAW_FORBIDDEN_BUILTIN_TYPES:
        violations.append(f"field {field.Name} uses forbidden BuiltInType {VariantType(builtin).name}")
    if builtin in _RAW_VARIABLE_LENGTH_TYPES and not field.MaxStringLength:
        violations.append(f"field {field.Name} has no MaxStringLength")
    if rank != -1 and rank < 1:
        violations.append(f"field {field.Name} has unsupported ValueRank {rank}")
    if rank > 0 and not field.ArrayDimensions:
        violations.append(f"field {field.Name} has no ArrayDimensions")
    elif any(int(dimension) == 0 for dimension in field.ArrayDimensions or []):
        violations.append(f"field {field.Name} has an ArrayDimension of 0")
    return violations


def _pack_raw_scalar(builtin_type: int, value: Any, max_string_length: int) -> bytes:
    packed = pack_uatype(VariantType(builtin_type), value)
    if builtin_type in _RAW_VARIABLE_LENGTH_TYPES:
        actual_length = len(packed) - 4
        if actual_length > max_string_length:
            raise UaError(f"RawData value needs {actual_length} bytes, exceeding MaxStringLength {max_string_length}")
        return packed + b"\x00" * (max_string_length - actual_length)
    return packed


def _flatten_raw_values(value: Any) -> list[Any]:
    if isinstance(value, (list, tuple)):
        return [element for item in value for element in _flatten_raw_values(item)]
    return [value]


def _pack_raw_field(field: DataSetField, value: DataValue) -> bytes:
    builtin = field.BuiltInType
    is_array = field.ValueRank > 0
    encodable = builtin in _RAW_FIXED_ELEMENT_SIZES or builtin in _RAW_VARIABLE_LENGTH_TYPES
    if not encodable or (is_array and builtin in _RAW_VARIABLE_LENGTH_TYPES):
        type_name = VariantType(builtin).name if builtin else str(builtin)
        raise UaError(f"RawData encoding does not support field {field.Name} of type {type_name}")
    status = value.StatusCode
    if status is not None and status.is_bad():
        if is_array:
            return b"\x00" * (_raw_array_element_count(field) * _RAW_FIXED_ELEMENT_SIZES[builtin])
        return _pack_raw_scalar(builtin, _raw_default_value(builtin), int(field.MaxStringLength or 0))
    variant = value.Value
    if variant is None:
        raise UaError(f"RawData field {field.Name} has no value and no Bad status to substitute")
    if variant.VariantType != VariantType(builtin):
        raise UaError(f"RawData field {field.Name} expects {VariantType(builtin).name}, got {variant.VariantType.name}")
    if is_array:
        expected = _raw_array_element_count(field)
        elements = _flatten_raw_values(variant.Value)
        if len(elements) > expected:
            raise UaError(f"RawData field {field.Name} has {len(elements)} values, exceeding {expected} dimensions")
        packed = b"".join(_pack_raw_scalar(builtin, element, 0) for element in elements)
        return packed + b"\x00" * ((expected - len(elements)) * _RAW_FIXED_ELEMENT_SIZES[builtin])
    if isinstance(variant.Value, (list, tuple)):
        raise UaError(f"RawData field {field.Name} is a scalar but the value is an array")
    return _pack_raw_scalar(builtin, variant.Value, int(field.MaxStringLength or 0))


def _raw_header_status(values: list[DataValue]) -> StatusCode:
    bad = 0
    uncertain = 0
    for value in values:
        status = value.StatusCode
        if status is None:
            continue
        if status.is_bad():
            bad += 1
        elif status.is_uncertain():
            uncertain += 1
    if bad and bad == len(values):
        return StatusCode(UInt32(StatusCodes.Bad))
    if bad:
        return StatusCode(UInt32(StatusCodes.UncertainSubNormal))
    if uncertain:
        return StatusCode(UInt32(StatusCodes.Uncertain))
    return StatusCode(UInt32(StatusCodes.Good))


def pack_raw_fields(fields: list[DataSetField], values: list[DataValue]) -> tuple[bytes, StatusCode, bool]:
    """
    Encodes DataSet fields as RawData per Part 14 7.2.4.5.11.

    Fields with a Bad status carry the default value of their DataType and the
    returned header status aggregates the field statuses (Table 34 notes d/e).
    The boolean reports whether the fields fulfil the RawData metadata
    requirements; when it is false the payload is empty and the message must not
    be processed by the subscriber. Raises UaError for values or field types
    that cannot be encoded without misleading the reader.
    """
    status = _raw_header_status(values)
    violations = [violation for field in fields for violation in _raw_field_violations(field)]
    if violations:
        for violation in violations:
            logger.error("RawData encoding: %s", violation)
        return b"", status, False
    if len(fields) != len(values):
        raise UaError(f"RawData encoding got {len(values)} values for {len(fields)} fields")
    return b"".join(_pack_raw_field(field, value) for field, value in zip(fields, values)), status, True


def unpack_raw_field(field: DataSetField, data: Buffer) -> Any:
    """
    Decodes one RawData encoded field per Part 14 7.2.4.5.11, consuming padding.
    """
    builtin = field.BuiltInType
    rank = field.ValueRank
    if not builtin or builtin in _RAW_FORBIDDEN_BUILTIN_TYPES:
        raise UaError(f"RawData field {field.Name} has no decodable BuiltInType")
    if rank > 0:
        if not field.ArrayDimensions:
            raise UaError(f"RawData field {field.Name} has no ArrayDimensions")
        if builtin in _RAW_VARIABLE_LENGTH_TYPES:
            raise UaError(f"RawData field {field.Name} is an unsupported array type")
        return [unpack_uatype(VariantType(builtin), data) for _ in range(_raw_array_element_count(field))]
    if rank != -1:
        raise UaError(f"RawData field {field.Name} has unsupported ValueRank {rank}")
    if builtin in _RAW_VARIABLE_LENGTH_TYPES:
        max_length = int(field.MaxStringLength or 0)
        if not max_length:
            raise UaError(f"RawData field {field.Name} has no MaxStringLength")
        length = Primitives.Int32.unpack(data)
        if length < 0 or length > max_length:
            raise UaError(
                f"RawData field {field.Name} declares length {length}, exceeding MaxStringLength {max_length}"
            )
        raw_bytes = data.read(length)
        data.skip(max_length - length)
        if builtin == int(VariantType.ByteString):
            return raw_bytes
        return raw_bytes.decode("utf-8")
    # FIXME: Properly we should use field.DataType, due to BuiltInType special cases 2, 4, & 5
    # in https://reference.opcfoundation.org/Core/Part14/v105/docs/6.2.3.2.4
    return unpack_uatype(VariantType(builtin), data)


class DataSetMeta:
    """
    Describes a the meta data of a dataset
    """

    def __init__(
        self,
        meta: DataSetMetaDataType,
        dataset_fields: list[DataSetField] | None = None,
    ) -> None:
        self._meta = meta
        if dataset_fields is not None:
            self._fields = dataset_fields
            self._meta.Fields = [ds.get_config() for ds in dataset_fields]
        else:
            self._fields = [DataSetField(cfg) for cfg in self._meta.Fields]

    @classmethod
    def Create(
        cls,
        name: String,
        description: LocalizedText | None = None,
        dataset_fields: list[DataSetField] | None = None,
    ) -> Self:
        """creates a datasetmeta"""
        meta = DataSetMetaDataType()
        if description is not None:
            meta.Description = description
        if name is not None:
            meta.Name = name
        meta.ConfigurationVersion.MajorVersion = version_time_now()
        meta.ConfigurationVersion.MinorVersion = version_time_now()
        return cls(meta, dataset_fields)

    @property
    def Name(self) -> String | None:
        return self._meta.Name

    @property
    def Description(self) -> LocalizedText:
        return self._meta.Description

    def add_field(self, ds_field: DataSetField | FieldMetaData) -> None:
        if isinstance(ds_field, FieldMetaData):
            ds_field = DataSetField(ds_field)
        self._fields.append(ds_field)
        self._meta.Fields.append(ds_field._meta)

    def add_scalar(self, name: String, datatype: NodeId | VariantType | int) -> None:
        self.add_field(DataSetField.CreateScalar(name, datatype))

    def add_array(self, name: String, datatype: NodeId | VariantType | int) -> None:
        self.add_field(DataSetField.CreateArray(name, datatype))

    def get_field(self, name: String | None) -> DataSetField | None:
        return next((f for f in self._fields if f.Name == name), None)

    def remove_field(self, field_name: str) -> None:
        self._fields = [f for f in self._fields if f.Name != field_name]
        self._meta.Fields = [f for f in self._meta.Fields if f.Name != field_name]

    def get_config(self) -> DataSetMetaDataType:
        return self._meta


def _field_variant(value: DataValue) -> Variant:
    status = value.StatusCode
    if status is not None and status.is_bad():
        return Variant(status, VariantType.StatusCode)
    if value.Value is None:
        if status is not None and status.is_uncertain():
            return Variant(DataValue(None, status), VariantType.DataValue)
        return Variant(None, VariantType.Null)
    if status is not None and status.is_uncertain():
        return Variant(DataValue(value.Value, status), VariantType.DataValue)
    return value.Value


class PubSubDataSource:
    """
    Baseclass for all DataSources
    """

    async def get_variant(self) -> tuple[list[Variant], StatusCode, DateTime]:
        """
        return all variants for a dataset as Variant

        Per-field statuses travel inside the message (Table 34): uncertain
        fields become a DataValue within the Variant, bad fields carry their
        StatusCode instead of the value. The header status therefore stays Good.
        """
        dt = DateTime.now(UTC)
        vars = await self.on_get_value()
        ret = [_field_variant(value) for value in vars]
        return (ret, StatusCode(UInt32(StatusCodes.Good)), dt)

    async def get_value(self, status: bool, server_timestamp: bool, source_timestamp: bool) -> list[DataValue]:
        """
        returns all values for a dataset as DataValues
        """
        vars = await self.on_get_value()
        ret = []
        for v in vars:
            # Work on a copy so masking fields never mutates the DataValues
            # returned by on_get_value(). Those may be the caller's objects and,
            # for PubSubDataSourceServer, live references into the address space.
            v = replace(v)
            if not status:
                v.StatusCode = None
            if not server_timestamp:
                v.ServerTimestamp = None
            if not source_timestamp:
                v.SourceTimestamp = None
            ret.append(v)
        return ret

    async def on_get_value(self) -> list[DataValue]:
        """
        Return all values of the dataset
        """
        raise UaStatusCodeError(StatusCodes.BadNotImplemented)


class PubSubDataSourceDict(PubSubDataSource):
    """
    Implements getting the values to publishing.
    """

    datasources: dict[String | None, dict[String | None, DataValue]]

    def __init__(self, ds: DataSetMeta) -> None:
        super().__init__()
        self.datasources = {}
        self.ds = ds

    async def on_get_value(self) -> list[DataValue]:
        """
        returns all values for a dataset
        """
        fields = self.datasources.get(self.ds._meta.Name, {})
        ret = []
        for fld in self.ds._meta.Fields:
            ret.append(
                fields.get(
                    fld.Name,
                    DataValue(StatusCode=StatusCode(UInt32(StatusCodes.BadNoDataAvailable))),
                )
            )
        return ret


class PubSubDataSourceServer(PubSubDataSource):
    """
    Implements getting the values to publishing.
    """

    def __init__(self, server: Server, ds: DataSetMeta, data_items: PublishedDataItemsDataType) -> None:
        super().__init__()
        self.ds = ds
        self.data_items = data_items
        self._server = server

    async def on_get_value(self) -> list[DataValue]:
        """
        returns all values for a dataset
        """
        ret = []
        for pd in self.data_items.PublishedData:
            dv = self._server.read_attribute_value(pd.PublishedVariable, attr=pd.AttributeId)
            if (
                dv.StatusCode is not None
                and not dv.StatusCode.is_good()
                and pd.SubstituteValue.VariantType != VariantType.Null
            ):
                dv = DataValue(
                    pd.SubstituteValue,
                    SourceTimestamp=DateTime.now(UTC),
                    ServerTimestamp=DateTime.now(UTC),
                    StatusCode=StatusCode(UInt32(StatusCodes.UncertainSubstituteValue)),
                )
            ret.append(dv)
        return ret

    async def add_variable(self, published_variable: PublishedVariableDataType) -> None:
        self.data_items.PublishedData.append(published_variable)


class PubSubDataSourceEvents(PubSubDataSource):
    def __init__(self, server: Server, config: PublishedEventsDataType) -> None:
        super().__init__()
        self._server = server
        self._config = config
        self._subscription: Any | None = None
        self._events: asyncio.Queue[Event] = asyncio.Queue(maxsize=1024)

    async def start(self) -> None:
        if self._subscription is not None:
            return
        self._subscription = await self._server.create_subscription(100, self, queue_maxsize=1024)
        event_filter = EventFilter(SelectClauses=self._config.SelectedFields, WhereClause=self._config.Filter)
        try:
            await self._subscription.subscribe_events_with_filter(
                self._config.EventNotifier, event_filter, queuesize=1024
            )
        except BaseException:
            await self._subscription.delete()
            self._subscription = None
            raise

    async def event_notification(self, event: Event) -> None:
        await self._events.put(event)

    async def drain_events(self) -> list[Event]:
        events: list[Event] = []
        while not self._events.empty():
            events.append(self._events.get_nowait())
        return events

    async def stop(self) -> None:
        subscription = self._subscription
        self._subscription = None
        if subscription is not None:
            await subscription.delete()
        while not self._events.empty():
            self._events.get_nowait()


class PublishedDataSet(PubSubInformationModel):
    """
    Defines a PublishedDataSet for use with a custom datasource (Name => Value via dict)
    """

    def __init__(
        self,
        cfg: PublishedDataSetDataType,
        source: PubSubDataSource | None = None,
        dataset: DataSetMeta | None = None,
    ) -> None:
        super().__init__(False)
        self._data = cfg
        if dataset is not None:
            self.dataset = dataset
            self._data.DataSetMetaData = dataset.get_config()
        else:
            self.dataset = DataSetMeta(self._data.DataSetMetaData)
        if source is not None:
            self._source = source
        else:
            self._source = PubSubDataSourceDict(self.dataset)

    async def _init_information_model(self, parent: Node, server: Server) -> None:
        is_events = isinstance(self._data.DataSetSource, PublishedEventsDataType)
        source_type_id = NodeIds.PublishedEventsType if is_events else NodeIds.PublishedDataItemsType
        pds_type = server.get_node(source_type_id)
        instance = await instantiate_util.instantiate(
            parent,
            pds_type,
            ns=1,
            bname=browse_name(self._data.Name),
            instantiate_optional=False,
            dname=LocalizedText(self._data.Name, ""),
        )
        pds_obj = instance[0]
        await self._init_node(pds_obj, server)
        await self.set_node_value("0:DataSetMetaData", self.dataset.get_config())
        if self._node is not None:
            await self._node.add_variable_with_id(
                NodeId(NamespaceIndex=Int16(1)),
                QualifiedName("DataSetClassId", 0),
                Variant.from_python(self.dataset._meta.DataSetClassId),
            )
        else:
            raise RuntimeError("self._node is not initialized")
        if is_events:
            event_source = self._data.DataSetSource
            if not isinstance(event_source, PublishedEventsDataType):
                raise RuntimeError("Event DataSet has invalid source settings")
            await self.set_node_value("0:EventNotifier", event_source.EventNotifier)
            await self.set_node_value("0:SelectedFields", event_source.SelectedFields)
            await self.set_node_value("0:Filter", event_source.Filter)
        # @TODO ExtensionFields
        # @TODO fill method
        # await self.set_node_value("0:PublishedData", self._pubdata)
        # add = await self._node.get_child("0:AddVariables")
        # rem = await self._node.get_child("0:RemoveVariables")

    @classmethod
    def Create(
        cls,
        name: String,
        dataset: DataSetMeta,
        source: PubSubDataSource | None = None,
    ) -> Self:
        """Allows to construct a PublishDataSet without using the ua structures."""
        s = cls(PublishedDataSetDataType(Name=name), source, dataset)
        return s

    def set_source_custom(self, source: PubSubDataSource) -> None:
        """Set the source as custom user defined one"""
        self._source = source

    def get_source(self) -> PubSubDataSource:
        return self._source

    def get_name(self) -> String | None:
        # @TODO return node value
        return self._data.Name

    def get_config(self) -> PublishedDataSetDataType:
        return self._data

    async def get_meta(self) -> DataSetMeta:
        # @TODO return node value
        return self.dataset


class PublishedEvents(PublishedDataSet):
    def __init__(self, cfg: PublishedDataSetDataType, server: Server) -> None:
        if not isinstance(cfg.DataSetSource, PublishedEventsDataType):
            raise UaError("PublishedEvents requires PublishedEventsDataType as DataSetSource")
        source = PubSubDataSourceEvents(server, cfg.DataSetSource)
        super().__init__(cfg, source)
        self._events_server = server

    @classmethod
    def CreateEvents(
        cls,
        name: String,
        server: Server,
        event_notifier: NodeId,
        selected_fields: list[SimpleAttributeOperand],
        event_filter: ContentFilter | None = None,
    ) -> Self:
        if not selected_fields:
            raise UaError("PublishedEvents requires at least one selected field")
        field_names = [Event.select_clause_name(item) for item in selected_fields]
        if len(field_names) != len(set(field_names)):
            raise UaError("PublishedEvents selected field names must be unique")
        meta_fields = [
            FieldMetaData(
                Name=field_name,
                FieldFlags=DataSetFieldFlags(0),
                BuiltInType=Byte(VariantType.Variant),
                DataType=NodeId(Int32(VariantType.Variant)),
                ValueRank=Int32(-2),
            )
            for field_name in field_names
        ]
        metadata = DataSetMetaDataType(
            Name=name,
            Fields=meta_fields,
            DataSetClassId=uuid.uuid4(),
            ConfigurationVersion=ConfigurationVersionDataType(
                MajorVersion=version_time_now(), MinorVersion=version_time_now()
            ),
        )
        source = PublishedEventsDataType(
            EventNotifier=event_notifier,
            SelectedFields=selected_fields,
            Filter=event_filter or ContentFilter(),
        )
        return cls(PublishedDataSetDataType(Name=name, DataSetMetaData=metadata, DataSetSource=source), server)

    async def start(self) -> None:
        source = self.get_source()
        if not isinstance(source, PubSubDataSourceEvents):
            raise RuntimeError("PublishedEvents source is not initialized")
        if not self.dataset._meta.Namespaces:
            self.dataset._meta.Namespaces = await self._events_server.get_namespace_array()
        await source.start()

    async def stop(self) -> None:
        source = self.get_source()
        if isinstance(source, PubSubDataSourceEvents):
            await source.stop()

    async def drain_events(self) -> list[Event]:
        source = self.get_source()
        if not isinstance(source, PubSubDataSourceEvents):
            raise RuntimeError("PublishedEvents source is not initialized")
        return await source.drain_events()


@dataclass
class TargetVariable:
    """
    :ivar Name: Name of the variable in the dataset has to unique in the dataset
    :vartype Name: String
    :ivar SourceNode: NodeId of the variable
    :vartype SourceNode: NodeId
    :ivar ValueRank_: ValueRank of the Variable default Scalar
    :vartype ValueRank_: ValueRank
    :ivar DataType: The datatype, if not provided it extracted by the target node
    :vartype DataType: Optional[NodeId]
    :ivar SubstituteValue: Value to substitute if variable can't be read
    :vartype SubstituteValue: Variant
    :ivar Promoted: Value should be prompoted
    :vartype Promoted: Bool
    """

    Name: String | None = None
    SourceNode: NodeId | None = None
    ValueRank: ValueRank = ValueRank.Scalar
    DataType: NodeId | None = None
    SubstituteValue: Variant = field(default_factory=Variant)
    Promoted: Boolean = False


class PublishedDataItems(PubSubInformationModel):
    """
    Defines a PublishedDataItems which links variables in the server AddressSpace
    """

    def __init__(
        self,
        cfg: PublishedDataSetDataType,
        server: Server,
        dataset: DataSetMeta | None = None,
    ) -> None:
        super().__init__(False)
        self._data = cfg
        if dataset is not None:
            self.dataset = dataset
            self._data.DataSetMetaData = dataset.get_config()
        else:
            self.dataset = DataSetMeta(self._data.DataSetMetaData)
        source = self._data.DataSetSource
        if not isinstance(source, PublishedDataItemsDataType):
            raise UaError(f"PublishedDataItems needs a PublishedDataItemsDataType source, got {source}")
        self._published_data = source
        self._source = PubSubDataSourceServer(server, self.dataset, self._published_data)
        self._server = server

    async def _init_information_model(self, parent: Node, server: Server) -> None:
        is_events = isinstance(self._data.DataSetSource, PublishedEventsDataType)
        source_type_id = NodeIds.PublishedEventsType if is_events else NodeIds.PublishedDataItemsType
        pds_type = server.get_node(source_type_id)
        instance = await instantiate_util.instantiate(
            parent,
            pds_type,
            ns=1,
            bname=browse_name(self._data.Name),
            instantiate_optional=False,
            dname=LocalizedText(self._data.Name, ""),
        )
        pds_obj = instance[0]
        await self._init_node(pds_obj, server)
        await self.set_node_value("0:DataSetMetaData", self.dataset.get_config())
        await self.set_node_value("0:ConfigurationVersion", self.dataset._meta.ConfigurationVersion)
        if self._node is not None:
            await self._node.add_variable_with_id(
                NodeId(NamespaceIndex=Int16(1)),
                QualifiedName("DataSetClassId", 0),
                Variant.from_python(self.dataset._meta.DataSetClassId),
            )
        else:
            raise RuntimeError("self._node is not initialized")
        if is_events:
            event_source = self._data.DataSetSource
            if not isinstance(event_source, PublishedEventsDataType):
                raise RuntimeError("Event DataSet has invalid source settings")
            await self.set_node_value("0:EventNotifier", event_source.EventNotifier)
            await self.set_node_value("0:SelectedFields", event_source.SelectedFields)
            await self.set_node_value("0:Filter", event_source.Filter)
        # @TODO ExtensionFields
        # @TODO fill method
        await self.set_node_value(
            "0:PublishedData",
            Variant(
                self._published_data.PublishedData,
                VariantType=VariantType.ExtensionObject,
            ),
        )
        meth = await instantiate_util.instantiate(
            pds_obj,
            server.get_node(NodeIds.PublishedDataItemsType_AddVariables),
            ns=1,
            bname=QualifiedName("AddVariables", 0),
            dname=LocalizedText("AddVariables"),
        )
        server.link_method(meth[0], self._add_variables)
        meth = await instantiate_util.instantiate(
            pds_obj,
            server.get_node(NodeIds.PublishedDataItemsType_RemoveVariables),
            ns=1,
            bname=QualifiedName("RemoveVariables", 0),
            dname=LocalizedText("RemoveVariables"),
        )
        server.link_method(meth[0], self._remove_variables)

    @uamethod
    async def _add_variables(
        self,
        parent: NodeId,
        config_version: ConfigurationVersionDataType,
        field_name_aliases: list[String],
        promoted_fields: list[Boolean],
        published_variable_data_type: list[PublishedVariableDataType],
    ) -> tuple[ConfigurationVersionDataType, list[StatusCodes]]:
        if self._data.DataSetMetaData.ConfigurationVersion != config_version:
            raise UaStatusCodeError(StatusCodes.BadInvalidState)
        if not field_name_aliases:
            # When empty arguments
            raise UaStatusCodeError(StatusCodes.BadNothingToDo)
        if self._source is None:
            # If no source then no variables can be added
            raise UaStatusCodeError(StatusCodes.BadNotWritable)
        self._source
        self._results: list[StatusCode] = []
        if len(field_name_aliases) != len(promoted_fields) or len(promoted_fields) != len(published_variable_data_type):
            raise UaStatusCodeError(StatusCodes.BadInvalidArgument)
        raise UaStatusCodeError(StatusCodes.BadNotImplemented)

    @uamethod
    async def _remove_variables(
        self,
        parent: NodeId,
        config_version: ConfigurationVersionDataType,
        variables_to_remove: list[UInt32],
    ) -> tuple[ConfigurationVersionDataType, list[StatusCodes]]:
        if self._data.DataSetMetaData.ConfigurationVersion != config_version:
            raise UaStatusCodeError(StatusCodes.BadInvalidState)
        if not variables_to_remove:
            # When empty arguments
            raise UaStatusCodeError(StatusCodes.BadNothingToDo)
        if self._source is None:
            # If no source then no variables can be added
            raise UaStatusCodeError(StatusCodes.BadNotWritable)
        raise UaStatusCodeError(StatusCodes.BadNotImplemented)

    @classmethod
    async def Create(cls, name: String, server: Server, variables: list[TargetVariable]) -> Self:
        """Allows to construct a PublishedDataItems without using the ua structures."""
        items = PublishedDataItemsDataType()
        fields = []
        for v in variables:
            if v.SourceNode is None:
                raise UaError(f"TargetVariable {v.Name} needs a SourceNode")
            items.PublishedData.append(
                PublishedVariableDataType(v.SourceNode, AttributeIds.Value, SubstituteValue=v.SubstituteValue)
            )
            flags = DataSetFieldFlags.PromotedField if v.Promoted else DataSetFieldFlags(0)
            meta = FieldMetaData(
                Name=v.Name,
                DataSetFieldId=uuid.uuid4(),
                FieldFlags=flags,
                ValueRank=v.ValueRank,
            )
            if v.DataType is not None:
                datatype = v.DataType
            else:
                datatype = await server.get_node(v.SourceNode).read_data_type()
            meta.DataType, meta.BuiltInType = _get_datatype_or_built_in(datatype)
            fields.append(DataSetField(meta))
        dataset_meta = DataSetMetaDataType(
            Name=name, Fields=[f.get_config() for f in fields], DataSetClassId=uuid.uuid4()
        )
        s = cls(
            PublishedDataSetDataType(Name=name, DataSetSource=items, DataSetMetaData=dataset_meta),
            server,
        )
        return s

    def get_source(self) -> PubSubDataSource:
        return self._source

    def get_name(self) -> String | None:
        # @TODO return node value
        return self._data.Name

    def get_config(self) -> PublishedDataSetDataType:
        return self._data

    async def get_meta(self) -> DataSetMeta:
        # @TODO return node value
        return self.dataset


@dataclass
class DataSetValue:
    """Value of a subscribed value, with all infos need to process it"""

    Name: String | None
    Value: DataValue
    Meta: DataSetField
