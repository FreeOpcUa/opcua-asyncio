import asyncio
import logging

from asyncua import Client, ua
from asyncua.common.subscription import DataChangeEvent, OpcEvent

_logger = logging.getLogger(__name__)


async def main() -> None:
    url = "opc.tcp://localhost:4840/freeopcua/server/"
    async with Client(url=url) as client:
        _logger.info("Root node is: %r", client.nodes.root)
        _logger.info("Objects node is: %r", client.nodes.objects)

        # Node objects have methods to read and write node attributes as well as browse or populate address space
        _logger.info("Children of root are: %r", await client.nodes.root.get_children())

        uri = "http://examples.freeopcua.github.io"
        idx = await client.get_namespace_index(uri)
        _logger.info("index of our namespace is %s", idx)

        # Now getting a variable node using its browse path
        myvar = await client.nodes.root.get_descendant(
            ua.RelativePath.from_browse_names(
                [ua.QualifiedName("Objects"), ua.QualifiedName("MyObject", 2), ua.QualifiedName("MyVariable", 2)]
            )
        )
        obj = await client.nodes.root.get_descendant(
            ua.RelativePath.from_browse_names([ua.QualifiedName("Objects"), ua.QualifiedName("MyObject", 2)])
        )
        _logger.info("myvar is: %r", myvar)

        async with await client.create_subscription(10) as sub:
            await sub.subscribe_data_change(myvar)
            await sub.subscribe_events()

            multiply = await obj.get_child(ua.QualifiedName("multiply", 2))
            res = await obj.call_method(multiply.nodeid, 3, 4)
            _logger.info("method result is: %r", res)

            for _ in range(5):
                event = await sub.next_event(timeout=5)
                match event:
                    case DataChangeEvent(node=node, value=value):
                        print("New data change event", node, value)
                    case OpcEvent(event=evt):
                        print("New event", evt)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
