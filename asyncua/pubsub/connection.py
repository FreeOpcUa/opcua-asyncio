"""
Connection which sends/generates and receives/handles pubsub message
over the network
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Self

from ..common.instantiate_util import instantiate
from ..common.methods import uamethod
from ..common.node import Node
from ..pubsub.information_model import PubSubInformationModel
from ..ua import (
    Byte,
    Int32,
    LocalizedText,
    NodeId,
    NodeIds,
    ObjectIds,
    PubSubConnectionDataType,
    PubSubState,
    QualifiedName,
    String,
    UInt16,
    UInt32,
    UInt64,
    Variant,
    VariantType,
)
from ..ua.status_codes import StatusCodes
from ..ua.uaerrors import UaError, UaStatusCodeError
from ..ua.uaprotocol_auto import ReaderGroupDataType, WriterGroupDataType
from .protocols import IPubSub, PubSubReceiver
from .reader import ReaderGroup
from .uadp import UadpNetworkMessage
from .udp import OpcUdp, UdpSettings
from .utils import browse_name
from .writer import WriterGroup

if TYPE_CHECKING:
    from ..server.server import Server


logger = logging.getLogger(__name__)


UDP_UADP_PROFILE = String("http://opcfoundation.org/UA-Profile/Transport/pubsub-udp-uadp")


class PubSubConnection(PubSubInformationModel):
    _app: IPubSub

    def __init__(self, cfg: PubSubConnectionDataType) -> None:
        """
        Inits a PubSubConnection from opcua PubSubConnectionDataType
        """
        super().__init__()
        self._cfg = cfg
        if self._cfg.PublisherId.VariantType not in [
            VariantType.Byte,
            VariantType.UInt16,
            VariantType.UInt32,
            VariantType.UInt64,
            VariantType.String,
        ]:
            raise UaError(f"No valid publisher_id: {self._cfg.PublisherId}")
        if self._cfg.TransportProfileUri != UDP_UADP_PROFILE:
            raise UaError(f"Not supported PubSub Profile: f{self._cfg.TransportProfileUri}")
        udp_cfg = UdpSettings.from_cfg(self._cfg)
        self._network_factory = OpcUdp
        self._network_settings = udp_cfg
        self._writer_groups = [WriterGroup(cfg) for cfg in self._cfg.WriterGroups]
        self._reader_groups = [ReaderGroup(cfg) for cfg in self._cfg.ReaderGroups]
        self._receiver: PubSubReceiver = self
        self._transport: asyncio.DatagramTransport | None = None
        self._protocol: OpcUdp | None = None
        self._writer_tasks: asyncio.Future[list[None]] | None = None
        self._reader_tasks = None
        self._nodes: dict[NodeId, Node] = {}

    @classmethod
    def udp_uadp(
        cls,
        name: str,
        publisher_id: Byte | UInt16 | UInt32 | UInt64 | String | Variant,
        network_cfg: UdpSettings,
        reader_groups: list[ReaderGroup] | None = None,
        writer_groups: list[WriterGroup] | None = None,
    ) -> Self:
        """
        Creates UDP UADP Connection
        """
        if isinstance(publisher_id, Byte):
            pubid = Variant(publisher_id, VariantType.Byte)
        elif isinstance(publisher_id, UInt16):
            pubid = Variant(publisher_id, VariantType.UInt16)
        elif isinstance(publisher_id, UInt32):
            pubid = Variant(publisher_id, VariantType.UInt32)
        elif isinstance(publisher_id, UInt64):
            pubid = Variant(publisher_id, VariantType.UInt64)
        elif isinstance(publisher_id, int):
            pubid = Variant(publisher_id, VariantType.UInt32)
        elif isinstance(publisher_id, str) or isinstance(publisher_id, String):
            pubid = Variant(publisher_id, VariantType.String)
        elif isinstance(publisher_id, Variant):
            pubid = publisher_id
        else:
            raise UaError(f"No valid publisher_id: {publisher_id}")
        address = network_cfg.get_address()
        properties = network_cfg.get_key_value()
        cfg = PubSubConnectionDataType(
            Name=String(name),
            Enabled=True,
            PublisherId=pubid,
            TransportProfileUri=UDP_UADP_PROFILE,
            Address=address,  # this assignment is valid
            ConnectionProperties=properties,
        )
        o = cls(cfg)
        if writer_groups is not None:
            o._writer_groups = writer_groups
        if reader_groups is not None:
            o._reader_groups = reader_groups
        return o

    async def get_name(self) -> String | None:
        """
        the name of the connection
        """
        if self.model_is_init():
            return await self._get_node_name()
        return self._cfg.Name

    async def add_writer_group(self, writer_group: WriterGroup) -> None:
        """
        Adds a writer group
        """
        self._cfg.WriterGroups.append(writer_group._cfg)
        self._writer_groups.append(writer_group)
        if self._node is not None and self._server is not None:
            await writer_group._init_information_model(self._node, self._server, self._app)

    async def add_reader_group(self, reader: ReaderGroup) -> None:
        """
        Adds a reader group
        """
        self._cfg.ReaderGroups.append(reader._cfg)
        self._reader_groups.append(reader)
        if self._node is not None and self._server is not None:
            await reader._init_information_model(self._node, self._server)

    def get_config(self) -> PubSubConnectionDataType:
        """
        Returns the PubSubConnection configuration.
        """
        return self._cfg

    def get_writer_group(self, name: String | None) -> WriterGroup | None:
        """
        Returns a writer group via name, if found.
        """
        return next((w for w in self._writer_groups if w._cfg.Name == name), None)

    def get_reader_group(self, name: String | None) -> ReaderGroup | None:
        """
        Returns a reader group via name, if found.
        """
        return next((r for r in self._reader_groups if r.get_name() == name), None)

    async def remove_reader_group(self, name: String | None) -> None:
        """
        Removes a reader group from the connection
        """
        r = self.get_reader_group(name)
        if r is not None and r._node is not None:
            await r._node.delete()
            del r

    async def remove_writer_group(self, name: String | None) -> None:
        """
        Removes a writer group from the connection
        """
        w = self.get_writer_group(name)
        if w is not None and w._node is not None:
            await w._node.delete()
            # del w._meta #No meta in DataSetWriter
            del w

    async def start(self) -> None:
        """
        Starts the connection, which listens to incoming messages
        and sends messages from writers
        """
        logging.info("Starting Connection %s", await self.get_name())
        loop = asyncio.get_event_loop()
        sock, _, _ = self._network_settings.create_socket()
        self._transport, self._protocol = await loop.create_datagram_endpoint(
            lambda: self._network_factory(self._network_settings, self._receiver, self._cfg.PublisherId),
            sock=sock,
        )
        self._writer_tasks = asyncio.gather(*[writer.run(self._protocol, self._app) for writer in self._writer_groups])
        reader_tasks = asyncio.gather(*[reader.start() for reader in self._reader_groups])
        await reader_tasks
        if self._protocol is not None:
            self._protocol.set_receiver(self._receiver)
        else:
            logger.warning("Protocol is None — cannot set receiver")
        await self._set_state(PubSubState.Operational)

    async def stop(self) -> None:
        """Stops alle activity of a connection"""
        logging.info("Stopping Connection %s", await self.get_name())
        reader_tasks = asyncio.gather(*[reader.stop() for reader in self._reader_groups])
        await reader_tasks
        if self._writer_tasks is not None:
            self._writer_tasks.cancel()
            await asyncio.wait([self._writer_tasks])
        if self._transport is not None:
            self._transport.close()
            self._transport = None
        if self._protocol is not None:
            self._protocol = None
        await self._set_state(PubSubState.Disabled)

    async def send_uadp_msg(self, msg: UadpNetworkMessage) -> None:
        """Send a pubsub message in uadp format"""
        if self._network_factory != OpcUdp:
            await self._set_state(PubSubState.Error)
            raise UaError("Sending a Uadp Encoded Message is not supported with this connection")
        if self._protocol is not None:
            self._protocol.send_uadp([msg])
        else:
            logger.error("Cannot send UADP message: protocol is None")
            raise UaError("Cannot send UADP message: protocol is None")

    def set_if(self, ps: IPubSub) -> None:
        """
        Registers an IPubSub for the connection
        """
        self._app = ps

    def set_receiver(self, receiver: PubSubReceiver) -> None:
        """
        Sets a PubSubReceiver which receives pubsub events
        """
        if self._protocol is not None:
            self._protocol.set_receiver(receiver)
        self._receiver = receiver

    async def got_uadp(self, msg: UadpNetworkMessage) -> None:
        """Handels a Uadp Message"""
        for r in self._reader_groups:
            await r.handle_msg(msg)

    @uamethod
    async def _add_reader_group(self, parent: NodeId, rg: ReaderGroupDataType) -> NodeId:
        rgp = ReaderGroup(rg)
        await self.add_reader_group(rgp)
        if rgp._node is not None:
            return rgp._node.nodeid
        raise UaError("ReaderGroup node is not initialized")

    @uamethod
    async def _add_writer_group(self, parent: NodeId, wg: WriterGroupDataType) -> NodeId:
        wgp = WriterGroup(wg)
        await self.add_writer_group(wgp)
        if wgp._node is not None:
            return wgp._node.nodeid
        raise UaError("WriterGroup node is not initialized")

    @uamethod
    async def _remove_group(self, parent: NodeId, nid: NodeId) -> None:
        for r in self._reader_groups:
            if r._node is not None and r._node.nodeid == nid:
                await self.remove_reader_group(r.get_name())
                return
        for w in self._writer_groups:
            if w._node is not None and w._node.nodeid == nid:
                await self.remove_writer_group(w._cfg.Name)
                return
        raise UaStatusCodeError(StatusCodes.BadNodeIdUnknown)

    async def _init_information_model(self, server: Server) -> None:
        """
        Inits the information model
        """
        parent_pubsub = server.get_node(NodeIds.PublishSubscribe)
        con_type = server.get_node(NodeIds.PubSubConnectionType)
        objs = await instantiate(
            parent_pubsub,
            con_type,
            idx=1,
            bname=browse_name(self._cfg.Name),
            instantiate_optional=False,
            dname=LocalizedText(self._cfg.Name, ""),
        )
        con_var = objs[0]
        await parent_pubsub.add_reference(con_var.nodeid, NodeId(Int32(ObjectIds.HasPubSubConnection)))
        await parent_pubsub.delete_reference(con_var.nodeid, NodeIds.HasComponent)
        await self._init_node(con_var, server)
        # @FIXME currently the datatype is wrong in the AddressSpace! Need to change schema generator
        await self.set_node_value("0:PublisherId", Variant.from_python(str(self._cfg.PublisherId)))
        await self.set_node_value("0:TransportProfileUri", self._cfg.TransportProfileUri)
        await self.set_node_value(
            "0:ConnectionProperties",
            Variant(Value=self._cfg.ConnectionProperties, VariantType=VariantType.ExtensionObject),
        )
        if self._node is not None:
            addr = await self._node.get_child(QualifiedName("Address", 0))
            await addr.delete()
        object_type_id = NodeId(Int32(ObjectIds.NetworkAddressUrlType))
        await instantiate(
            con_var,
            server.get_node(object_type_id),
            idx=1,
            bname=QualifiedName("Address", 0),
            dname=LocalizedText("Address"),
        )
        con_addr = self._network_settings.get_address()
        await self.set_node_value("0:Address/0:NetworkInterface", con_addr.NetworkInterface)
        await self.set_node_value("0:Address/0:Url", con_addr.Url)
        meth = await instantiate(
            con_var,
            server.get_node(NodeIds.PubSubConnectionType_AddReaderGroup),
            idx=1,
            bname=QualifiedName("AddReaderGroup", 0),
            dname=LocalizedText("AddReaderGroup"),
        )
        server.link_method(meth[0], self._add_reader_group)
        meth = await instantiate(
            con_var,
            server.get_node(NodeIds.PubSubConnectionType_AddWriterGroup),
            idx=1,
            bname=QualifiedName("AddWriterGroup", 0),
            dname=LocalizedText("AddWriterGroup"),
        )
        server.link_method(meth[0], self._add_writer_group)
        meth = await instantiate(
            con_var,
            server.get_node(NodeIds.PubSubConnectionType_RemoveGroup),
            idx=1,
            bname=QualifiedName("RemoveGroup", 0),
            dname=LocalizedText("RemoveGroup"),
        )
        server.link_method(meth[0], self._remove_group)
        for wg in self._writer_groups:
            await wg._init_information_model(con_var, server, self._app)
        for rg in self._reader_groups:
            await rg._init_information_model(con_var, server)
