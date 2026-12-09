from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..common.methods import uamethod
from ..common.node import Node
from ..ua.status_codes import StatusCodes
from ..ua.uaerrors import UaStatusCodeError
from ..ua.uaprotocol_auto import PubSubState
from ..ua.uatypes import DataValue, QualifiedName, RelativePath, String, Variant

if TYPE_CHECKING:
    from ..server import Server


class PubSubInformationModel:
    """
    Wraps some helper for PubSubObjects in the AddressSpace.
    If used without node it provides fallbacks.
    Also the class handles the state of the  pubsub component (PubSubState)
    """

    _server: Server | None

    def __init__(self, has_state: bool = True) -> None:
        self._node: Node | None = None
        self._state_node: Node | None = None
        self.__state_fallback = PubSubState.Disabled
        self._has_state = has_state

    def model_is_init(self) -> bool:
        return self._node is not None

    @uamethod
    async def enable(self) -> StatusCodes:
        raise UaStatusCodeError(StatusCodes.BadNotImplemented)

    @uamethod
    async def disable(self) -> StatusCodes:
        raise UaStatusCodeError(StatusCodes.BadNotImplemented)

    async def _init_node(self, node: Node, server: Server | None) -> None:
        """
        links a node to the pubsub internals
        and prepares common nodes
        """
        self._node = node
        self._server = server
        if self._has_state:
            try:
                self._state_node = await node.get_descendant(
                    RelativePath.from_browse_names([QualifiedName("Status", 0), QualifiedName("State", 0)])
                )
            except UaStatusCodeError:
                pass
            # @TODO fill methods
            # en = await self._node.get_child(["0:Status", "0:Enable"])
            # den = await self._node.get_child(["0:Status", "0:Disable"])

    async def set_node_value(
        self,
        path: str,
        value: Any,
    ) -> None:
        """
        Sets the value of the node at the relative path, e.g. "0:Status/0:State"
        """
        if self._node is not None:
            [n] = await self._node.translate_path(RelativePath.from_string(path))
            variant = value if isinstance(value, Variant) else Variant.from_python(value)
            await n.write_data_value(DataValue(variant))

    async def get_node_value(self, path: str) -> Variant | None:
        """
        Get value of child node value returns `None` if no information model is used
        """
        if self._node is not None:
            [n] = await self._node.translate_path(RelativePath.from_string(path))
            return await n.read_value()
        return None

    async def _set_state(self, state: PubSubState) -> None:
        """
        Internal sets the state of the information model
        """
        if self._state_node is not None:
            await self._state_node.write_data_value(DataValue.from_python(state))
        else:
            self.__state_fallback = state

    async def get_state(self) -> PubSubState:
        """
        Internal gets the state of the information model
        """
        if self._state_node is not None:
            return await self._state_node.read_value()
        return self.__state_fallback

    async def _get_node_name(self) -> String:
        if self._node is None:
            raise ValueError("Information model is not initialized")
        name = await self._node.read_browse_name()
        return name.Name
