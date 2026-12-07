import asyncio
import logging

from asyncua import Server, new_enum, new_struct, new_struct_field, ua

logging.basicConfig(level=logging.INFO)
_logger = logging.getLogger("asyncua")


async def main() -> None:
    # setup our server
    server = Server()
    await server.init()
    server.set_endpoint("opc.tcp://0.0.0.0:4840/freeopcua/server/")

    # setup our own namespace, not really necessary but should as spec
    uri = "http://examples.freeopcua.github.io"
    idx = await server.register_namespace(uri)

    snode1, _ = await new_struct(
        server,
        idx,
        "MyStruct",
        [
            new_struct_field("MyBool", ua.NodeIds.Boolean),
            new_struct_field("MyUInt32List", ua.NodeIds.UInt32, array=True),
        ],
    )
    snode2, _ = await new_struct(
        server,
        idx,
        "MyOptionalStruct",
        [
            new_struct_field("MyBool", ua.NodeIds.Boolean),
            new_struct_field("MyUInt32List", ua.NodeIds.UInt32, array=True),
            new_struct_field("MyInt64", ua.NodeIds.Int64, optional=True),
        ],
    )
    snode3, _ = await new_struct(
        server,
        idx,
        "MyNestedStruct",
        [
            new_struct_field("MyStructArray", snode1.nodeid, array=True),
        ],
    )
    enode = await new_enum(
        server,
        idx,
        "MyEnum",
        [
            "titi",
            "toto",
            "tutu",
        ],
    )

    custom_objs = await server.load_data_type_definitions()
    print("Custom objects on server")
    for name, obj in custom_objs.items():
        print("    ", obj)

    my_enum = ua.get_type(enode.nodeid)
    valnode = await server.nodes.objects.add_variable(idx, "my_enum", my_enum.toto, datatype=enode.nodeid)
    my_struct = ua.get_type(snode1.nodeid)
    await server.nodes.objects.add_variable(idx, "my_struct", my_struct(), ua.VariantType.ExtensionObject)
    my_optional_struct = ua.get_type(snode2.nodeid)
    await server.nodes.objects.add_variable(
        idx, "my_struct_optional", my_optional_struct(), ua.VariantType.ExtensionObject
    )
    my_nested_struct = ua.get_type(snode3.nodeid)
    await server.nodes.objects.add_variable(idx, "t1", my_nested_struct(), ua.VariantType.ExtensionObject)
    await server.export_xml(
        [server.nodes.objects, server.nodes.root, snode1, snode2, snode3, enode, valnode], "structs_and_enum.xml"
    )

    async with server:
        while True:
            await asyncio.sleep(1)


if __name__ == "__main__":
    asyncio.run(main())
