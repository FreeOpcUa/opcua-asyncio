from types import TracebackType
from typing import Any

from asyncua import ua
from asyncua.common.node import Node


class UaFile:
    def __init__(self, file_node: Node, open_mode: str) -> None:
        self._file_node = file_node
        self._handle: int | None = None
        if open_mode == "r":
            self._init_open = ua.OpenFileMode.Read.value
        elif open_mode == "w":
            self._init_open = ua.OpenFileMode.Write.value
        else:
            raise ValueError("file mode is not supported")

    async def __aenter__(self) -> "UaFile":
        self._handle = await self.open(self._init_open)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    async def open(self, open_mode: int) -> int:
        """open file method"""
        open_node = await self._file_node.get_child(ua.QualifiedName("Open"))
        arg = ua.Variant(open_mode, ua.VariantType.Byte)
        [handle] = await self._file_node.call_method_with_variants(open_node.nodeid, [arg])
        return handle.Value

    async def close(self) -> None:
        """close file method"""
        read_node = await self._file_node.get_child(ua.QualifiedName("Close"))
        arg1 = ua.Variant(self._handle, ua.VariantType.UInt32)
        await self._file_node.call_method_with_variants(read_node.nodeid, [arg1])

    async def read(self) -> bytes:
        """reads file contents"""
        size = await self.get_size()
        read_node = await self._file_node.get_child(ua.QualifiedName("Read"))
        arg1 = ua.Variant(self._handle, ua.VariantType.UInt32)
        arg2 = ua.Variant(size, ua.VariantType.Int32)
        [data] = await self._file_node.call_method_with_variants(read_node.nodeid, [arg1, arg2])
        return data.Value

    async def write(self, data: bytes) -> None:
        """writes file contents"""
        write_node = await self._file_node.get_child(ua.QualifiedName("Write"))
        arg1 = ua.Variant(self._handle, ua.VariantType.UInt32)
        arg2 = ua.Variant(data, ua.VariantType.ByteString)
        await self._file_node.call_method_with_variants(write_node.nodeid, [arg1, arg2])

    async def get_size(self) -> Any:
        """gets size of file"""
        size_node = await self._file_node.get_child(ua.QualifiedName("Size"))
        return await size_node.read_value()
