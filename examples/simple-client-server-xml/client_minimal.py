import asyncio
import logging
from types import TracebackType

from asyncua import Client, ua


class HelloClient:
    def __init__(self, endpoint: str) -> None:
        self.client = Client(endpoint)

    async def __aenter__(self) -> Client:
        await self.client.connect()
        return self.client

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.client.disconnect()


async def main() -> None:
    async with HelloClient("opc.tcp://localhost:4840/freeopcua/server/") as client:
        root = client.nodes.root
        print("Root node is: ", root)
        objects = client.nodes.objects
        print("Objects node is: ", objects)

        hellower = await objects.get_child(ua.QualifiedName("Hellower", 0))
        print("Hellower is: ", hellower)

        method = await hellower.get_child(ua.QualifiedName("SayHello", 0))
        [resulting_text] = await hellower.call_method(method.nodeid, False)
        print(resulting_text)

        method = await hellower.get_child(ua.QualifiedName("SayHello2", 1))
        [resulting_text] = await hellower.call_method(method.nodeid, True)
        print(resulting_text)

        method = await hellower.get_child(ua.QualifiedName("SayHelloArray", 1))
        [resulting_array] = await hellower.call_method(method.nodeid, False)
        print(resulting_array)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
