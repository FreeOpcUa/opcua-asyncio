import asyncio

from asyncua import Server, StateMachine, ua
from asyncua.common.statemachine import State, Transition


async def configure_state_machine(
    machine: StateMachine,
    prefix: str,
) -> tuple[list[State], list[Transition]]:
    state_names = ("Idle", "Loading", "Initializing", "Processing", "Finished")
    states = [State(f"{prefix}-{name}", name, number) for number, name in enumerate(state_names, start=1)]
    for index, state in enumerate(states):
        state_type = ua.NodeId(ua.ObjectIds.InitialStateType) if index == 0 else ua.NodeId(ua.ObjectIds.StateType)
        await machine.add_state(state, state_type=state_type)

    transitions = []
    for index, source_state in enumerate(states):
        destination_state = states[(index + 1) % len(states)]
        transition = Transition(
            f"{prefix}-{source_state.name}-to-{destination_state.name}",
            f"{source_state.name}To{destination_state.name}",
            index + 1,
            source_state=source_state,
            destination_state=destination_state,
        )
        await machine.add_transition(transition)
        transitions.append(transition)
    return states, transitions


async def main() -> None:
    server = Server()
    await server.init()
    server.set_endpoint("opc.tcp://0.0.0.0:4840/freeopcua/server/")
    idx = await server.register_namespace("http://examples.freeopcua.github.io")

    machines: list[tuple[StateMachine, list[State], list[Transition]]] = []
    for name, optionals in (
        ("StateMachine", True),
        ("StateMachineMinimal", False),
        ("StateMachineRegular", True),
    ):
        machine = StateMachine(server, server.nodes.objects, idx, name)
        await machine.install(optionals=optionals)
        states, transitions = await configure_state_machine(machine, name)
        await machine.change_state(states[0])
        machines.append((machine, states, transitions))

    async with server:
        while True:
            for machine, states, transitions in machines:
                await asyncio.sleep(2)
                for index, transition in enumerate(transitions):
                    destination_state = states[(index + 1) % len(states)]
                    await machine.change_state(
                        destination_state,
                        transition,
                        f"{machine._name}: {destination_state.name}",
                    )


if __name__ == "__main__":
    asyncio.run(main())
