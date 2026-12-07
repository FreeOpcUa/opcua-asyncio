import asyncio
import logging
import sys

sys.path.insert(0, "..")

from asyncua import Client


async def main() -> None:
    client = Client("opc.tcp://localhost:53530/OPCUA/SimulationServer/")
    await client.load_client_certificate("server_cert.pem")
    await client.load_private_key("mykey.pem")
    async with client:
        objects = client.nodes.objects
        print("childs og objects are: ", await objects.get_children())


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARN)
    asyncio.run(main())
