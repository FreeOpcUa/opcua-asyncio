"""
Protocols which are used to decouple components from pubsub
"""

from typing import Any, Protocol

from ..ua.uaprotocol_auto import DataSetWriterDataType, FieldMetaData, PubSubState, WriterGroupDataType
from ..ua.uatypes import Byte, String, UInt16, UInt32, UInt64, Variant
from .dataset import DataSetMeta, DataSetValue, PublishedDataItems, PublishedDataSet, PublishedEvents
from .json_message import JsonMetaDataMsg
from .mqtt import MqttClient
from .uadp import UadpNetworkMessage


class PubSubSender(Protocol):
    def get_publisher_id(self) -> Byte | UInt16 | UInt32 | UInt64 | String:
        raise NotImplementedError


class UadpPubSubSender(PubSubSender, Protocol):
    def send_uadp(self, msgs: list[UadpNetworkMessage]) -> None:
        raise NotImplementedError


class JsonPubSubSender(PubSubSender, Protocol):
    async def send_json_data(
        self,
        group: WriterGroupDataType,
        writer: DataSetWriterDataType | None,
        message: dict[str, Any] | list[Any],
        promoted_fields: dict[str, tuple[Variant, FieldMetaData]] | None = None,
    ) -> None:
        raise NotImplementedError

    async def send_json_metadata(
        self, group: WriterGroupDataType, writer: DataSetWriterDataType, message: JsonMetaDataMsg
    ) -> None:
        raise NotImplementedError


class IPubSub(Protocol):
    """
    Interface to glue PublishedDataSet and Connection together
    """

    def get_published_dataset(
        self, name: String | None
    ) -> PublishedDataSet | PublishedDataItems | PublishedEvents | None:
        raise NotImplementedError

    def create_mqtt_client(self) -> MqttClient | None:
        raise NotImplementedError


class PubSubReceiver(Protocol):
    """
    Receiver for Pubsub Messages
    """

    async def got_uadp(self, msg: UadpNetworkMessage, addr: tuple[str, int] | None = None) -> None:
        """Called when a msg is received; addr is the sender address when known"""
        raise NotImplementedError


class SubscribedDataSet(Protocol):
    """Receiver for subscribed datasets"""

    async def on_dataset_received(self, meta: DataSetMeta, fields: list[DataSetValue]) -> None:
        """Called when a published dataset received an update"""
        raise NotImplementedError

    async def on_state_change(self, meta: DataSetMeta, state: PubSubState) -> None:
        """Called when a DataSet state changes"""
        raise NotImplementedError
