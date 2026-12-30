import asyncio

from asyncua import ProgramStateMachine, Server


async def call_control_method(machine: ProgramStateMachine, name: str) -> None:
    method = await machine._state_machine_node.get_child_from_string(f"0:{name}")
    await machine._state_machine_node.call_method(method.nodeid)


async def main() -> None:
    server = Server()
    await server.init()
    server.set_endpoint("opc.tcp://0.0.0.0:4840/freeopcua/server/")
    idx = await server.register_namespace("http://examples.freeopcua.github.io")

    machine = ProgramStateMachine(server, server.nodes.objects, idx, "Program")
    await machine.install(optionals=True)

    async with server:
        while True:
            await call_control_method(machine, "Reset")
            await call_control_method(machine, "Start")
            await asyncio.sleep(2)
            await call_control_method(machine, "Suspend")
            await asyncio.sleep(2)
            await call_control_method(machine, "Resume")
            await asyncio.sleep(2)
            await call_control_method(machine, "Halt")


if __name__ == "__main__":
    asyncio.run(main())
