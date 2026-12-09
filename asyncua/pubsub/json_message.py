"""
JSON message mapping of PubSub (OPC 10000-14, 7.2.5)
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..ua.ua_json import JsonContext, JsonDecoder, JsonEncoder, JsonEncoding, format_datetime, parse_datetime
from ..ua.uaerrors import UaError
from ..ua.uaprotocol_auto import (
    ConfigurationVersionDataType,
    DataSetFieldContentMask,
    DataSetMetaDataType,
    FieldMetaData,
    JsonDataSetMessageContentMask,
    JsonNetworkMessageContentMask,
    PubSubConnectionDataType,
    PubSubState,
)
from ..ua.uatypes import DataValue, StatusCode, Variant, VariantType

MESSAGE_TYPE_DATA = "ua-data"
MESSAGE_TYPE_METADATA = "ua-metadata"
MESSAGE_TYPE_STATUS = "ua-status"
MESSAGE_TYPE_CONNECTION = "ua-connection"
DATASET_KEYFRAME = "ua-keyframe"
DATASET_DELTAFRAME = "ua-deltaframe"
DATASET_EVENT = "ua-event"
DATASET_KEEPALIVE = "ua-keepalive"
JSON_LAYOUT_MINIMAL = "http://opcfoundation.org/UA/PubSub-Layouts/JSON-Minimal"
JSON_LAYOUT_DATASETMESSAGE = "http://opcfoundation.org/UA/PubSub-Layouts/JSON-DataSetMessage"
JSON_LAYOUT_NETWORKMESSAGE = "http://opcfoundation.org/UA/PubSub-Layouts/JSON-NetworkMessage"

_DATAVALUE_BITS = (
    DataSetFieldContentMask.StatusCode
    | DataSetFieldContentMask.SourceTimestamp
    | DataSetFieldContentMask.ServerTimestamp
    | DataSetFieldContentMask.SourcePicoSeconds
    | DataSetFieldContentMask.ServerPicoSeconds
)

DSMask = JsonDataSetMessageContentMask
NWMask = JsonNetworkMessageContentMask


@dataclass
class JsonDataSetMsg:
    DataSetWriterId: int | None = None
    DataSetWriterName: str | None = None
    PublisherId: str | None = None
    WriterGroupName: str | None = None
    SequenceNumber: int | None = None
    MetaDataVersion: ConfigurationVersionDataType | None = None
    MinorVersion: int | None = None
    Timestamp: datetime | None = None
    Status: StatusCode | None = None
    MessageType: str | None = None
    Payload: dict[str, DataValue] | None = None
    RawPayload: dict[str, Any] | None = None
    fields: dict[str, FieldMetaData] = field(default_factory=dict)
    namespaces: tuple[str, ...] = ()
    content_mask: JsonDataSetMessageContentMask = field(default_factory=lambda: JsonDataSetMessageContentMask(0))
    field_mask: DataSetFieldContentMask = field(default_factory=lambda: DataSetFieldContentMask(0))


@dataclass
class JsonNetworkMsg:
    MessageId: str = field(default_factory=lambda: str(uuid.uuid4()))
    PublisherId: str | None = None
    WriterGroupName: str | None = None
    DataSetClassId: str | None = None
    Messages: list[JsonDataSetMsg] = field(default_factory=list)
    has_network_header: bool = True
    has_dataset_header: bool = True
    single: bool = False


@dataclass
class JsonMetaDataMsg:
    PublisherId: str
    DataSetWriterId: int
    WriterGroupName: str
    DataSetWriterName: str
    MetaData: DataSetMetaDataType
    MessageId: str = field(default_factory=lambda: str(uuid.uuid4()))
    Timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass
class JsonStatusMsg:
    PublisherId: str
    Status: PubSubState
    IsCyclic: bool
    MessageId: str = field(default_factory=lambda: str(uuid.uuid4()))
    Timestamp: datetime | None = None
    NextReportTime: datetime | None = None


@dataclass
class JsonConnectionMsg:
    PublisherId: str
    Connection: PubSubConnectionDataType
    MessageId: str = field(default_factory=lambda: str(uuid.uuid4()))
    Timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))


def encoding_from_mask(mask: JsonDataSetMessageContentMask) -> JsonEncoding:
    fe1 = DSMask.FieldEncoding1 in mask
    fe2 = DSMask.FieldEncoding2 in mask
    if fe2:
        return JsonEncoding.COMPACT if fe1 else JsonEncoding.VERBOSE
    return JsonEncoding.REVERSIBLE if fe1 else JsonEncoding.NON_REVERSIBLE


def mask_for_encoding(encoding: JsonEncoding) -> JsonDataSetMessageContentMask:
    if encoding is JsonEncoding.COMPACT:
        return DSMask.FieldEncoding1 | DSMask.FieldEncoding2
    if encoding is JsonEncoding.VERBOSE:
        return DSMask.FieldEncoding2
    if encoding is JsonEncoding.REVERSIBLE:
        return DSMask.FieldEncoding1
    return DSMask(0)


def context_for(
    ds_mask: JsonDataSetMessageContentMask,
    field_mask: DataSetFieldContentMask,
    namespaces: tuple[str, ...] = (),
) -> JsonContext:
    encoding = encoding_from_mask(ds_mask)
    raw = encoding is JsonEncoding.VERBOSE and DataSetFieldContentMask.RawData in field_mask
    return JsonContext(encoding, raw_data=raw, namespaces=namespaces)


def _filter_datavalue(dv: DataValue, mask: DataSetFieldContentMask) -> DataValue:
    status = dv.StatusCode if DataSetFieldContentMask.StatusCode in mask else None
    source = dv.SourceTimestamp if DataSetFieldContentMask.SourceTimestamp in mask else None
    server = dv.ServerTimestamp if DataSetFieldContentMask.ServerTimestamp in mask else None
    source_pico = dv.SourcePicoseconds if source and DataSetFieldContentMask.SourcePicoSeconds in mask else None
    server_pico = dv.ServerPicoseconds if server and DataSetFieldContentMask.ServerPicoSeconds in mask else None
    return DataValue(dv.Value, status, source, server, source_pico, server_pico)


def _variant_of(dv: DataValue) -> Variant:
    if dv.StatusCode is not None and dv.StatusCode.is_bad():
        return Variant(dv.StatusCode, VariantType.StatusCode)
    return dv.Value if dv.Value is not None else Variant()


def _encode_payload(msg: JsonDataSetMsg, ctx: JsonContext) -> dict[str, Any]:
    encoder = JsonEncoder(ctx)
    payload: dict[str, Any] = {}
    as_datavalue = bool(msg.field_mask & _DATAVALUE_BITS)
    collapse = ctx.encoding is JsonEncoding.VERBOSE or ctx.raw_data
    for name, dv in (msg.Payload or {}).items():
        meta = msg.fields.get(name) if collapse else None
        if as_datavalue:
            filtered = _filter_datavalue(dv, msg.field_mask)
            payload[name] = (
                encoder.encode_field_datavalue(filtered, meta) if meta else encoder.encode_datavalue(filtered)
            )
        elif meta:
            payload[name] = encoder.encode_field_variant(_variant_of(dv), meta)
        else:
            payload[name] = encoder.encode_variant(_variant_of(dv))
    return payload


def _encode_dataset_header(
    msg: JsonDataSetMsg, ctx: JsonContext, network_mask: JsonNetworkMessageContentMask
) -> dict[str, Any]:
    mask = msg.content_mask
    encoder = JsonEncoder(ctx)
    result: dict[str, Any] = {}
    if DSMask.DataSetWriterId in mask and msg.DataSetWriterId is not None:
        result["DataSetWriterId"] = msg.DataSetWriterId
    if DSMask.DataSetWriterName in mask and msg.DataSetWriterName is not None:
        result["DataSetWriterName"] = msg.DataSetWriterName
    if DSMask.PublisherId in mask and NWMask.NetworkMessageHeader not in network_mask and msg.PublisherId is not None:
        result["PublisherId"] = msg.PublisherId
    if DSMask.WriterGroupName in mask and not _network_has_group_name(network_mask) and msg.WriterGroupName is not None:
        result["WriterGroupName"] = msg.WriterGroupName
    if DSMask.SequenceNumber in mask and msg.SequenceNumber is not None:
        result["SequenceNumber"] = msg.SequenceNumber
    if DSMask.MetaDataVersion in mask and msg.MetaDataVersion is not None:
        result["MetaDataVersion"] = encoder.encode_structure(msg.MetaDataVersion)
    elif DSMask.MinorVersion in mask and msg.MinorVersion is not None:
        result["MinorVersion"] = msg.MinorVersion
    if DSMask.Timestamp in mask and msg.Timestamp is not None:
        result["Timestamp"] = format_datetime(msg.Timestamp)
    if DSMask.Status in mask and msg.Status is not None and msg.Status.value != 0:
        result["Status"] = encoder.encode_statuscode(msg.Status)
    if DSMask.MessageType in mask and msg.MessageType is not None:
        result["MessageType"] = msg.MessageType
    return result


def _network_has_group_name(network_mask: JsonNetworkMessageContentMask) -> bool:
    return NWMask.NetworkMessageHeader in network_mask and NWMask.WriterGroupName in network_mask


def encode_dataset_message(
    msg: JsonDataSetMsg,
    network_mask: JsonNetworkMessageContentMask,
    namespaces: tuple[str, ...] = (),
) -> dict[str, Any]:
    ctx = context_for(msg.content_mask, msg.field_mask, msg.namespaces or namespaces)
    keepalive = msg.Payload is None
    payload = {} if keepalive else _encode_payload(msg, ctx)
    if NWMask.DataSetMessageHeader not in network_mask:
        return payload
    result = _encode_dataset_header(msg, ctx, network_mask)
    if not keepalive:
        result["Payload"] = payload
    return result


def encode_network_message(
    msg: JsonNetworkMsg,
    network_mask: JsonNetworkMessageContentMask,
    namespaces: tuple[str, ...] = (),
) -> dict[str, Any] | list[Any]:
    if NWMask.NetworkMessageHeader in network_mask and network_mask & (NWMask.PublisherId | NWMask.DataSetClassId):
        pass
    elif network_mask & (NWMask.PublisherId | NWMask.DataSetClassId):
        raise UaError("PublisherId and DataSetClassId require the NetworkMessageHeader")
    items = [encode_dataset_message(m, network_mask, namespaces) for m in msg.Messages]
    single = NWMask.SingleDataSetMessage in network_mask
    if single and len(items) != 1:
        raise UaError("SingleDataSetMessage requires exactly one DataSetMessage")
    messages: Any = items[0] if single else items
    if NWMask.NetworkMessageHeader not in network_mask:
        return messages
    result: dict[str, Any] = {"MessageId": msg.MessageId, "MessageType": MESSAGE_TYPE_DATA}
    if NWMask.PublisherId in network_mask and msg.PublisherId is not None:
        result["PublisherId"] = msg.PublisherId
    if NWMask.WriterGroupName in network_mask and msg.WriterGroupName is not None:
        result["WriterGroupName"] = msg.WriterGroupName
    if NWMask.DataSetClassId in network_mask and msg.DataSetClassId is not None:
        result["DataSetClassId"] = msg.DataSetClassId
    result["Messages"] = messages
    return result


def encode_metadata_message(msg: JsonMetaDataMsg, namespaces: tuple[str, ...] = ()) -> dict[str, Any]:
    namespace_array = namespaces or tuple(msg.MetaData.Namespaces)
    encoder = JsonEncoder(JsonContext(JsonEncoding.COMPACT, namespaces=namespace_array))
    return {
        "MessageId": msg.MessageId,
        "MessageType": MESSAGE_TYPE_METADATA,
        "PublisherId": msg.PublisherId,
        "DataSetWriterId": msg.DataSetWriterId,
        "WriterGroupName": msg.WriterGroupName,
        "DataSetWriterName": msg.DataSetWriterName,
        "Timestamp": format_datetime(msg.Timestamp),
        "MetaData": encoder.encode_structure(msg.MetaData),
    }


def encode_status_message(msg: JsonStatusMsg) -> dict[str, Any]:
    result: dict[str, Any] = {
        "MessageId": msg.MessageId,
        "MessageType": MESSAGE_TYPE_STATUS,
        "PublisherId": msg.PublisherId,
        "IsCyclic": msg.IsCyclic,
    }
    if msg.IsCyclic:
        if msg.Timestamp is not None:
            result["Timestamp"] = format_datetime(msg.Timestamp)
        if msg.NextReportTime is not None:
            result["NextReportTime"] = format_datetime(msg.NextReportTime)
    result["Status"] = int(msg.Status)
    return result


def encode_connection_message(msg: JsonConnectionMsg, namespaces: tuple[str, ...] = ()) -> dict[str, Any]:
    encoder = JsonEncoder(JsonContext(JsonEncoding.COMPACT, namespaces=namespaces))
    connection = PubSubConnectionDataType(
        Name=msg.Connection.Name,
        Enabled=msg.Connection.Enabled,
        PublisherId=msg.Connection.PublisherId,
        TransportProfileUri=msg.Connection.TransportProfileUri,
        TransportSettings=msg.Connection.TransportSettings,
    )
    return {
        "MessageId": msg.MessageId,
        "MessageType": MESSAGE_TYPE_CONNECTION,
        "PublisherId": msg.PublisherId,
        "Timestamp": format_datetime(msg.Timestamp),
        "Connection": encoder.encode_structure(connection),
    }


def to_bytes(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _decode_dataset_message(obj: dict[str, Any], decoder: JsonDecoder) -> JsonDataSetMsg:
    msg = JsonDataSetMsg()
    if not _has_header_keys(obj):
        msg.RawPayload = obj or None
        msg.MessageType = DATASET_KEEPALIVE if not obj else None
        return msg
    msg.DataSetWriterId = obj.get("DataSetWriterId")
    msg.DataSetWriterName = obj.get("DataSetWriterName")
    msg.PublisherId = obj.get("PublisherId")
    msg.WriterGroupName = obj.get("WriterGroupName")
    msg.SequenceNumber = obj.get("SequenceNumber")
    if "MetaDataVersion" in obj:
        msg.MetaDataVersion = decoder.decode_structure(ConfigurationVersionDataType, obj["MetaDataVersion"])
    msg.MinorVersion = obj.get("MinorVersion")
    if "Timestamp" in obj:
        msg.Timestamp = parse_datetime(obj["Timestamp"])
    if "Status" in obj:
        msg.Status = decoder.decode_statuscode(obj["Status"])
    msg.MessageType = obj.get("MessageType")
    msg.RawPayload = obj.get("Payload")
    if msg.RawPayload is None and msg.MessageType is None:
        msg.MessageType = DATASET_KEEPALIVE
    return msg


_HEADER_KEYS = {
    "DataSetWriterId",
    "DataSetWriterName",
    "PublisherId",
    "WriterGroupName",
    "SequenceNumber",
    "MetaDataVersion",
    "MinorVersion",
    "Timestamp",
    "Status",
    "MessageType",
}


def _has_header_keys(obj: dict[str, Any]) -> bool:
    return "Payload" in obj or (bool(obj) and obj.keys() <= _HEADER_KEYS)


def _require_fields(message: dict[str, Any], names: set[str], message_type: str) -> None:
    missing = names.difference(message)
    if missing:
        raise UaError(f"{message_type} message is missing required fields: {', '.join(sorted(missing))}")


def decode_message(
    data: bytes | str | dict[str, Any] | list[Any], namespaces: tuple[str, ...] = ()
) -> JsonNetworkMsg | JsonMetaDataMsg | JsonStatusMsg | JsonConnectionMsg:
    obj = json.loads(data) if isinstance(data, (bytes, str)) else data
    decoder = JsonDecoder(JsonContext(JsonEncoding.COMPACT, namespaces=namespaces))
    if isinstance(obj, list):
        return JsonNetworkMsg(
            Messages=[_decode_dataset_message(item, decoder) for item in obj],
            has_network_header=False,
        )
    if not isinstance(obj, dict):
        raise UaError("JSON NetworkMessage must be an object or an array")
    message_type = obj.get("MessageType")
    if message_type == MESSAGE_TYPE_METADATA:
        _require_fields(
            obj,
            {
                "MessageId",
                "MessageType",
                "PublisherId",
                "DataSetWriterId",
                "WriterGroupName",
                "DataSetWriterName",
                "Timestamp",
                "MetaData",
            },
            MESSAGE_TYPE_METADATA,
        )
        metadata_obj = obj["MetaData"]
        namespace_array = namespaces or tuple(metadata_obj.get("Namespaces", ()))
        metadata_decoder = JsonDecoder(JsonContext(JsonEncoding.COMPACT, namespaces=namespace_array))
        return JsonMetaDataMsg(
            MessageId=obj["MessageId"],
            PublisherId=obj["PublisherId"],
            DataSetWriterId=obj["DataSetWriterId"],
            WriterGroupName=obj["WriterGroupName"],
            DataSetWriterName=obj["DataSetWriterName"],
            Timestamp=parse_datetime(obj["Timestamp"]),
            MetaData=metadata_decoder.decode_structure(DataSetMetaDataType, metadata_obj),
        )
    if message_type == MESSAGE_TYPE_STATUS:
        _require_fields(obj, {"MessageId", "MessageType", "PublisherId", "IsCyclic", "Status"}, MESSAGE_TYPE_STATUS)
        return JsonStatusMsg(
            MessageId=obj.get("MessageId", ""),
            PublisherId=obj["PublisherId"],
            Status=PubSubState(obj["Status"]),
            IsCyclic=bool(obj.get("IsCyclic", False)),
            Timestamp=parse_datetime(obj["Timestamp"]) if "Timestamp" in obj else None,
            NextReportTime=parse_datetime(obj["NextReportTime"]) if "NextReportTime" in obj else None,
        )
    if message_type == MESSAGE_TYPE_CONNECTION:
        _require_fields(
            obj,
            {"MessageId", "MessageType", "PublisherId", "Timestamp", "Connection"},
            MESSAGE_TYPE_CONNECTION,
        )
        return JsonConnectionMsg(
            MessageId=obj["MessageId"],
            PublisherId=obj["PublisherId"],
            Timestamp=parse_datetime(obj["Timestamp"]),
            Connection=decoder.decode_structure(PubSubConnectionDataType, obj["Connection"]),
        )
    if message_type == MESSAGE_TYPE_DATA:
        messages = obj.get("Messages", [])
        single = isinstance(messages, dict)
        items = [messages] if single else messages
        return JsonNetworkMsg(
            MessageId=obj.get("MessageId", ""),
            PublisherId=obj.get("PublisherId"),
            WriterGroupName=obj.get("WriterGroupName"),
            DataSetClassId=obj.get("DataSetClassId"),
            Messages=[_decode_dataset_message(item, decoder) for item in items],
            single=single,
        )
    return JsonNetworkMsg(
        Messages=[_decode_dataset_message(obj, decoder)],
        has_network_header=False,
        single=True,
    )


def decode_payload(
    raw: dict[str, Any],
    fields: list[FieldMetaData],
    ds_mask: JsonDataSetMessageContentMask | None = None,
    namespaces: tuple[str, ...] = (),
) -> dict[str, DataValue]:
    ctx = JsonContext(
        encoding_from_mask(ds_mask) if ds_mask is not None else JsonEncoding.COMPACT, namespaces=namespaces
    )
    decoder = JsonDecoder(ctx)
    by_name = {f.Name: f for f in fields}
    result: dict[str, DataValue] = {}
    for name, value in raw.items():
        meta = by_name.get(name)
        default_type = VariantType(meta.BuiltInType) if meta is not None and meta.BuiltInType else None
        result[name] = decoder.decode_datavalue(value, default_type)
    return result
