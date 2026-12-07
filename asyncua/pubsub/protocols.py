"""
Protocols which are used to decouple components from pubsub
"""

from typing import Any, Protocol

from ..ua.uaprotocol_auto import DataSetWriterDataType, PubSubState, WriterGroupDataType
from ..ua.uatypes import Byte, ExtensionObject, String, UInt16, UInt32, UInt64
from .dataset import DataSetMeta, DataSetValue, PublishedDataItems, PublishedDataSet
from .json_message import JsonMetaDataMsg
from .uadp import UadpNetworkMessage


class PubSubSender(Protocol):
    """
    Implements sending Messages
    """

    def send_uadp(self, msgs: list[UadpNetworkMessage]) -> None:
        """
        Sends a UadpMessage if supported!
        """
        raise NotImplementedError

    def get_publisher_id(self) -> Byte | UInt16 | UInt32 | UInt64 | String:
        """
        Returns the publisher id for creating messages
        """
        raise NotImplementedError

    async def send_json_data(
        self,
        group: WriterGroupDataType,
        writer: DataSetWriterDataType | None,
        message: dict[str, Any] | list[Any],
    ) -> None:
        """
        Sends a JSON NetworkMessage if supported!
        """
        raise NotImplementedError

    async def send_json_metadata(
        self, group: WriterGroupDataType, writer: DataSetWriterDataType, message: JsonMetaDataMsg
    ) -> None:
        """
        Sends a JSON DataSetMetaData message if supported!
        """
        raise NotImplementedError


class IPubSub(Protocol):
    """
    Interface to glue PublishedDataSet and Connection together
    """

    def get_published_dataset(self, name: String | None) -> PublishedDataSet | PublishedDataItems | None:
        raise NotImplementedError


class PubSubReceiver(Protocol):
    """
    Receiver for Pubsub Messages
    """

    async def got_uadp(self, msg: UadpNetworkMessage) -> None:
        """Called when a msg is received"""
        raise NotImplementedError


class SubscribedDataSet(Protocol):
    """Receiver for subscribed datasets"""

    async def on_dataset_received(self, meta: DataSetMeta, fields: list[DataSetValue]) -> None:
        """Called when a published dataset received an update"""
        raise NotImplementedError

    async def on_state_change(self, meta: DataSetMeta, state: PubSubState) -> None:
        """Called when a DataSet state changes"""
        raise NotImplementedError
