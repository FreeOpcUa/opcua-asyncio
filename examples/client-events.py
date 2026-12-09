import asyncio
import logging

from asyncua import Client, ua
from asyncua.common.subscription import OpcEvent

logging.basicConfig(level=logging.INFO)
_logger = logging.getLogger(__name__)


async def main() -> None:
    url = "opc.tcp://localhost:4840/freeopcua/server/"
    # url = "opc.tcp://admin@localhost:4840/freeopcua/server/"  #connect using a user
    async with Client(url=url) as client:
        # Client has a few methods to get proxy to UA nodes that should always be in address space such as Root or Objects
        _logger.info("Objects node is: %r", client.nodes.root)

        # Now getting a variable node using its browse path
        obj = await client.nodes.root.get_descendant(
            ua.RelativePath.from_browse_names([ua.QualifiedName("Objects", 0), ua.QualifiedName("MyObject", 2)])
        )
        _logger.info("MyObject is: %r", obj)

        myevent = await client.nodes.root.get_descendant(
            ua.RelativePath.from_browse_names(
                [
                    ua.QualifiedName("Types", 0),
                    ua.QualifiedName("EventTypes", 0),
                    ua.QualifiedName("BaseEventType", 0),
                    ua.QualifiedName("MyFirstEvent", 2),
                ]
            )
        )
        _logger.info("MyFirstEventType is: %r", myevent)

        # Iterator-mode subscription (no handler).
        async with await client.create_subscription(100) as sub:
            await sub.subscribe_events(obj.nodeid, [myevent.nodeid])

            async def consume() -> None:
                async for event in sub:
                    if isinstance(event, OpcEvent):
                        _logger.info("New event received: %r", event.event)

            consumer = asyncio.create_task(consume())
            await asyncio.sleep(10)
            consumer.cancel()


if __name__ == "__main__":
    asyncio.run(main())
