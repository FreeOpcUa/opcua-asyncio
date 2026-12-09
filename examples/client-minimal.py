import asyncio

from asyncua import Client, ua

url = "opc.tcp://localhost:4840/freeopcua/server/"
namespace = "http://examples.freeopcua.github.io"


async def main() -> None:
    print(f"Connecting to {url} ...")
    async with Client(url=url) as client:
        # Find the namespace index
        nsidx = await client.get_namespace_index(namespace)
        print(f"Namespace Index for '{namespace}': {nsidx}")

        # Get the variable node for read / write
        var = await client.nodes.root.get_descendant(
            ua.RelativePath.from_browse_names(
                [
                    ua.QualifiedName("Objects", 0),
                    ua.QualifiedName("MyObject", nsidx),
                    ua.QualifiedName("MyVariable", nsidx),
                ]
            )
        )
        value = await var.read_value()
        print(f"Value of MyVariable ({var}): {value}")

        new_value = value - 50
        print(f"Setting value of MyVariable to {new_value} ...")
        await var.write_value(new_value)

        # Calling a method
        method = await client.nodes.objects.get_child(ua.QualifiedName("ServerMethod", nsidx))
        [res] = await client.nodes.objects.call_method(method.nodeid, 5)
        print(f"Calling ServerMethod returned {res}")


if __name__ == "__main__":
    asyncio.run(main())
