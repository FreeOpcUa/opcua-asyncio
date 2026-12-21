"""
top level of PubSub, similar to the Client/Server
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Self

import anyio

from ..common.utils import Buffer
from ..ua import NodeIds, PubSubConfigurationDataType, String
from ..ua.ua_binary import extensionobject_from_binary, to_binary
from ..ua.uaerrors import BadInvalidArgument, UaError
from ..ua.uaprotocol_auto import (
    PublishedDataSetDataType,
    PublishedEventsDataType,
    PubSubState,
    UABinaryFileDataType,
)
from ..ua.uatypes import Variant
from .connection import PubSubConnection
from .dataset import PublishedDataItems, PublishedDataSet, PublishedEvents
from .information_model import PubSubInformationModel
from .mqtt import MqttClient

if TYPE_CHECKING:
    from ..server.server import Server

logger = logging.getLogger(__name__)


class PubSub(PubSubInformationModel):
    """
    Top Level PubSub Entry. Manages DataSets and Connections.
    """

    def __init__(
        self,
        cfg: PubSubConfigurationDataType | None = None,
        server: Server | None = None,
        mqtt_client_factory: Callable[[], MqttClient] | None = None,
    ) -> None:
        super().__init__()
        self._running = False
        self._pds: list[PublishedDataSet | PublishedDataItems | PublishedEvents] = []
        self._con: list[PubSubConnection] = []
        self._enabled = False
        self._server = server
        self._mqtt_client_factory = mqtt_client_factory
        self._node = None
        if cfg is not None:
            self._pds = [self._wrap_dataset(pds) for pds in cfg.PublishedDataSets]
            self._con = [PubSubConnection(c) for c in cfg.Connections]
        for con in self._con:
            con.set_if(self)

    def _wrap_dataset(self, config: PublishedDataSetDataType) -> PublishedDataSet | PublishedEvents:
        if isinstance(config.DataSetSource, PublishedEventsDataType):
            if self._server is None:
                raise UaError("Published event DataSets require an initialized Server")
            return PublishedEvents(config, self._server)
        return PublishedDataSet(config)

    @classmethod
    def new(
        cls,
        connections: list[PubSubConnection] | None = None,
        datasets: list[PublishedDataSet | PublishedDataItems | PublishedEvents] | None = None,
        mqtt_client_factory: Callable[[], MqttClient] | None = None,
    ) -> Self:
        o = cls(mqtt_client_factory=mqtt_client_factory)
        if connections is not None:
            o._con = connections
            for con in connections:
                con.set_if(o)
        if datasets is not None:
            o._pds = datasets
        return o

    def create_mqtt_client(self) -> MqttClient | None:
        if self._mqtt_client_factory is None:
            return None
        return self._mqtt_client_factory()

    async def init_information_model(self) -> None:
        """
        Inits the Information Model
        """
        if self._server is None:
            raise RuntimeError("Server is not initialized")
        if self._node is None:
            self._node = self._server.get_node(NodeIds.PublishSubscribe)
            await self._init_node(self._node, self._server)
        node = self._node
        if node is None:
            raise RuntimeError("Node is not initialized")
        published_data_sets_node = await node.get_child_from_string("0:PublishedDataSets")
        for pds in self._pds:
            await pds._init_information_model(published_data_sets_node, self._server)
        for con in self._con:
            await con._init_information_model(self._server)

    def get_config(self) -> PubSubConfigurationDataType:
        """
        Returns the PubSub Configuration.
        """
        return PubSubConfigurationDataType(
            [pds.get_config() for pds in self._pds],
            [c.get_config() for c in self._con],
            self._enabled,
        )

    async def add_published_dataset(self, pds: PublishedDataSet | PublishedDataItems | PublishedEvents) -> None:
        self._pds.append(pds)
        if self._node is not None and self._server is not None:
            await pds._init_information_model(self._node, self._server)

    async def add_connection(self, con: PubSubConnection) -> None:
        con.set_if(self)
        self._con.append(con)
        if self._node is not None and self._server is not None:
            await con._init_information_model(self._server)

    def get_connection(self, name: String | None) -> PubSubConnection | None:
        print([c._cfg.Name for c in self._con])
        return next((c for c in self._con if c._cfg.Name == name), None)

    def get_published_dataset(
        self, name: String | None
    ) -> PublishedDataSet | PublishedDataItems | PublishedEvents | None:
        return next((pds for pds in self._pds if pds.get_name() == name), None)

    async def remove_published_dataset(self, name: String | None) -> None:
        elm = self.get_published_dataset(name)
        if elm is None:
            raise ValueError(f"Unknown Published Dataset {name}")
        self._pds.remove(elm)
        if elm._node is not None:
            await elm._node.delete()

    async def remove_connection(self, name: String | None) -> None:
        elm = self.get_connection(name)
        if elm is None:
            raise ValueError(f"Unknown Connection {name}")
        self._con.remove(elm)
        if elm._node is not None:
            await elm._node.delete()

    async def start(self) -> None:
        """
        Starts the pubsub applications. All writer and reader will publish and subscribe message from now on.
        """
        if self._running:
            return
        self._enabled = True
        await self._set_state(PubSubState.Operational)
        try:
            for dataset in self._pds:
                if isinstance(dataset, PublishedEvents):
                    await dataset.start()
            await asyncio.gather(*(connection.start() for connection in self._con))
            self._running = True
        except BaseException:
            await asyncio.gather(*(connection.stop() for connection in self._con), return_exceptions=True)
            await asyncio.gather(
                *(dataset.stop() for dataset in self._pds if isinstance(dataset, PublishedEvents)),
                return_exceptions=True,
            )
            self._enabled = False
            await self._set_state(PubSubState.Error)
            raise

    async def stop(self) -> None:
        """
        Stops the pubsub application.
        """
        if self._running:
            self._enabled = False
            await self._set_state(PubSubState.Disabled)
            results: list[BaseException | None] = []
            try:
                results = list(
                    await asyncio.gather(*(connection.stop() for connection in self._con), return_exceptions=True)
                )
                results.extend(
                    await asyncio.gather(
                        *(dataset.stop() for dataset in self._pds if isinstance(dataset, PublishedEvents)),
                        return_exceptions=True,
                    )
                )
            finally:
                self._running = False
            errors = [result for result in results if isinstance(result, BaseException)]
            for error in errors:
                logger.error(
                    "Error while stopping a PubSub component: %s",
                    error,
                    exc_info=(type(error), error, error.__traceback__),
                )
            if errors:
                raise errors[0]

    async def __aenter__(self) -> None:
        await self.start()

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.stop()

    async def load_binary_file(self, file: str | Path) -> None:
        async with await anyio.open_file(file, mode="rb") as f:
            buf = Buffer(await f.read())
        # ex_obj = extensionobject_from_binary(buf)
        ex_obj: UABinaryFileDataType = extensionobject_from_binary(buf)
        if ex_obj.data_type == UABinaryFileDataType.data_type:
            ex_obj = ex_obj.Body.Value
            if isinstance(ex_obj, PubSubConfigurationDataType):
                cfg: PubSubConfigurationDataType = ex_obj
                # When loading a configuration file, it should replace any existing
                # datasets or connections rather than append to the current state.
                # Previous runs may have populated ``self._pds`` and ``self._con``
                # via ``server.get_pubsub()``, so make sure we start from a clean
                # slate before instantiating objects from the file.
                self._pds.clear()
                self._con.clear()
                self._enabled = cfg.Enabled
                for ds in cfg.PublishedDataSets:
                    await self.add_published_dataset(self._wrap_dataset(ds))
                for con in cfg.Connections:
                    await self.add_connection(PubSubConnection(con))
                return
            logger.error("File has ExtensionObject of type: %s instead of UABinaryFileDataType", ex_obj)
        else:
            logger.error("File has ExtensionObject of type: %s instead of UABinaryFileDataType", ex_obj)
        raise UaError(BadInvalidArgument)

    async def save_binary_file(self, file: str | Path) -> None:  # @TODO save structs and enums, namespaces
        cfg = PubSubConfigurationDataType(
            [pds._data for pds in self._pds], [con._cfg for con in self._con], self._enabled
        )
        data = to_binary(UABinaryFileDataType, UABinaryFileDataType(Body=Variant.from_python(cfg)))
        async with await anyio.open_file(file, mode="wb") as f:
            await f.write(data)
