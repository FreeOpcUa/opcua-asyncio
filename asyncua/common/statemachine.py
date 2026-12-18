"""
https://reference.opcfoundation.org/v104/Core/docs/Part10/
https://reference.opcfoundation.org/v104/Core/docs/Part10/4.2.1/
Basic statemachines described in OPC UA Spec.:
StateMachineType
FiniteStateMachineType
ExclusiveLimitStateMachineType - not implemented
FileTransferStateMachineType - not implemented
ProgramStateMachineType - not implemented
ShelvedStateMachineType - not implemented
Relevant information:
Overview - https://reference.opcfoundation.org/v104/Core/docs/Part10/5.2.3/#5.2.3.1
States - https://reference.opcfoundation.org/v104/Core/docs/Part10/5.2.3/#5.2.3.2
Transitions - https://reference.opcfoundation.org/v104/Core/docs/Part10/5.2.3/#5.2.3.3
Events - https://reference.opcfoundation.org/v104/Core/docs/Part10/5.2.5/
"""

from __future__ import annotations

import asyncio
import datetime
import logging
from typing import TYPE_CHECKING, Any

from asyncua import Node, Server, ua
from asyncua.common.event_objects import ProgramTransitionEvent, TransitionEvent

if TYPE_CHECKING:
    from asyncua.server.event_generator import EventGenerator

_logger = logging.getLogger(__name__)


class State:
    """
    Helperclass for States (StateVariableType)
    https://reference.opcfoundation.org/v104/Core/docs/Part5/B.4.3/
    name: type string will be converted automatically to qualifiedname
        -> Name is a QualifiedName which uniquely identifies the current state within the StateMachineType.
    id: "BaseVariableType" Id is a name which uniquely identifies the current state within the StateMachineType. A subtype may restrict the DataType.
    number: Number is an integer which uniquely identifies the current state within the StateMachineType.
    """

    def __init__(self, id: Any, name: str | None = None, number: int | None = None, node: Node | None = None) -> None:
        if id is not None:
            self.id: Any = ua.Variant.from_python(id)
        else:
            self.id = (
                id  # in this case it needs to be added with add_state which takes the nodeid returen from add_state
            )
        self.name = name
        self.number = number
        self.effectivedisplayname = ua.LocalizedText(name, "en-US")
        self.node: Node = node  # type: ignore[assignment]


class Transition:
    """
    Helper class for Transitions (TransitionVariableType)
    https://reference.opcfoundation.org/v104/Core/docs/Part5/B.4.4/
    name: type string will be converted automatically to qualifiedname
        -> Name is a QualifiedName which uniquely identifies a transition within the StateMachineType.
    id: "BaseVariableType" Id is a name which uniquely identifies a Transition within the StateMachineType. A subtype may restrict the DataType.
    number: Number is an integer which uniquely identifies the current state within the StateMachineType.
    transitiontime: TransitionTime specifies when the transition occurred.
    effectivetransitiontime: EffectiveTransitionTime specifies the time when the current state or one of its substates was entered.
    If, for example, a StateA is active and - while active - switches several times between its substates SubA and SubB,
    then the TransitionTime stays at the point in time when StateA became active whereas the EffectiveTransitionTime changes
    with each change of a substate.
    """

    def __init__(
        self,
        id: Any,
        name: str | None = None,
        number: int | None = None,
        node: Node | None = None,
        source_state: State | None = None,
        destination_state: State | None = None,
    ) -> None:
        if id is not None:
            self.id: Any = ua.Variant.from_python(id)
        else:
            self.id = id
        self.name = name
        self.number = number
        self._transitiontime = datetime.datetime.now(datetime.UTC)
        self._effectivetransitiontime = datetime.datetime.now(datetime.UTC)
        self.source_state = source_state
        self.destination_state = destination_state
        self.node: Node = node  # type: ignore[assignment]

    @property
    def transitiontime(self) -> datetime.datetime:
        return self._transitiontime

    @transitiontime.setter
    def transitiontime(self, value: datetime.datetime) -> None:
        self._transitiontime = value

    @property
    def effectivetransitiontime(self) -> datetime.datetime:
        return self._effectivetransitiontime

    @effectivetransitiontime.setter
    def effectivetransitiontime(self, value: datetime.datetime) -> None:
        self._effectivetransitiontime = value


class StateMachine:
    """
    Implementation of an StateMachineType (most basic type)
    CurrentState: Mandatory "StateVariableType"
    LastTransition: Optional "TransitionVariableType"
    Generates TransitionEvent's
    """

    def __init__(
        self,
        server: Server | None = None,
        parent: Node | None = None,
        idx: int | None = None,
        name: str | None = None,
    ) -> None:
        if not isinstance(server, Server):
            raise ValueError(f"server: {type(server)} is not a instance of Server class")
        if not isinstance(parent, Node):
            raise ValueError(f"parent: {type(parent)} is not a instance of Node class")
        if idx is None:
            idx = parent.nodeid.NamespaceIndex
        if name is None:
            name = "StateMachine"
        self.locale = "en-US"
        self._server = server
        self._parent = parent
        self._state_machine_node: Node = None  # type: ignore[assignment]
        self._state_machine_type = ua.NodeId(2299, 0)
        self._name = name
        self._idx = idx
        self._optionals = False
        self._current_state_node: Node = None  # type: ignore[assignment]
        self._current_state_id_node: Node | None = None
        self._current_state_name_node: Node | None = None
        self._current_state_number_node: Node | None = None
        self._current_state_effective_display_name_node: Node | None = None
        self._last_transition_node: Node = None  # type: ignore[assignment]
        self._last_transition_id_node: Node | None = None
        self._last_transition_name_node: Node | None = None
        self._last_transition_number_node: Node | None = None
        self._last_transition_transitiontime_node: Node | None = None
        self._last_transition_effectivetransitiontime_node: Node | None = None
        self._evgen: EventGenerator = None  # type: ignore[assignment]
        self.evtype = TransitionEvent()
        self._current_state = State(None)
        self._states: dict[ua.NodeId, State] = {}
        self._change_lock = asyncio.Lock()

    async def install(self, optionals: bool = False) -> None:
        """
        setup adressspace
        """
        self._optionals = optionals
        self._state_machine_node = await self._parent.add_object(
            self._idx, self._name, objecttype=self._state_machine_type, instantiate_optional=optionals
        )
        if self._optionals:
            self._last_transition_node = await self._state_machine_node.get_child_from_string("0:LastTransition")
            children = await self._last_transition_node.get_children()
            childnames = [(await each.read_browse_name()).Name for each in children]
            if "TransitionTime" not in childnames:
                self._last_transition_transitiontime_node = await self._last_transition_node.add_property(
                    0,
                    "TransitionTime",
                    datetime.datetime.now(datetime.UTC),
                    ua.VariantType.DateTime,
                )
            else:
                self._last_transition_transitiontime_node = await self._last_transition_node.get_child_from_string(
                    "0:TransitionTime"
                )
            if "EffectiveTransitionTime" not in childnames:
                self._last_transition_effectivetransitiontime_node = await self._last_transition_node.add_property(
                    0,
                    "EffectiveTransitionTime",
                    datetime.datetime.now(datetime.UTC),
                    ua.VariantType.DateTime,
                )
            else:
                self._last_transition_effectivetransitiontime_node = await self._last_transition_node.get_child_from_string(
                    "0:EffectiveTransitionTime"
                )
        await self.init(self._state_machine_node)

    async def init(self, statemachine: Node) -> None:
        """
        initialize and get subnodes
        """
        self._current_state_node = await statemachine.get_child_from_string("0:CurrentState")
        current_state_props = await self._discover_properties(
            self._current_state_node,
            ("Id", "Name", "Number", "EffectiveDisplayName"),
        )
        self._current_state_id_node = current_state_props.get("Id")
        self._current_state_name_node = current_state_props.get("Name")
        self._current_state_number_node = current_state_props.get("Number")
        self._current_state_effective_display_name_node = current_state_props.get("EffectiveDisplayName")
        if self._optionals:
            self._last_transition_node = await statemachine.get_child_from_string("0:LastTransition")
            last_transition_props = await self._discover_properties(
                self._last_transition_node,
                ("Id", "Name", "Number", "TransitionTime", "EffectiveTransitionTime"),
            )
            self._last_transition_id_node = last_transition_props.get("Id")
            self._last_transition_name_node = last_transition_props.get("Name")
            self._last_transition_number_node = last_transition_props.get("Number")
            self._last_transition_transitiontime_node = last_transition_props.get("TransitionTime")
            self._last_transition_effectivetransitiontime_node = last_transition_props.get("EffectiveTransitionTime")
        else:
            try:
                self._last_transition_node = await statemachine.get_child_from_string("0:LastTransition")
            except ua.UaStatusCodeError:
                self._last_transition_node = None
        self._evgen = await self._server.get_event_generator_from_event(self.evtype, self._state_machine_node.nodeid)

    async def _discover_properties(self, parent: Node, names: tuple[str, ...]) -> dict[str, Node]:
        """Discover canonical OPC UA properties by BrowseName, not localized display text."""
        result: dict[str, Node] = {}
        for prop in await parent.get_properties():
            browse_name = await prop.read_browse_name()
            if browse_name.Name in names:
                result[browse_name.Name] = prop
        return result

    async def read_current_state(self) -> State:
        """Read the authoritative state value from the address space."""
        name = await self._current_state_node.read_value()
        state_id = None
        if self._current_state_id_node:
            state_id = await self._current_state_id_node.read_value()
        if isinstance(state_id, ua.NodeId) and state_id in self._states:
            state = self._states[state_id]
            self._current_state = state
            return state
        if isinstance(name, ua.LocalizedText):
            name = name.Text
        state = State(state_id, name)
        if isinstance(state_id, ua.NodeId):
            self._states[state_id] = state
        self._current_state = state
        return state

    async def change_state(
        self,
        state: State,
        transition: Transition | None = None,
        event_msg: str | ua.LocalizedText | None = None,
        severity: int = 500,
    ) -> None:
        """
        method to change the state of the statemachine
        state: "State" mandatory
        transition: "Transition" optional
        event_msg: "LocalizedText" optional
        severity: "Int" optional
        """
        async with self._change_lock:
            from_state = await self.read_current_state()
            if transition:
                if transition.source_state is not None and transition.source_state is not from_state:
                    from_nodeid = getattr(transition.source_state.node, "nodeid", None)
                    from_nodeid_matches = from_nodeid is not None and from_nodeid == getattr(from_state.node, "nodeid", None)
                    if not from_nodeid_matches:
                        raise ValueError(
                            f"Statemachine: {self._name} -> transition {transition.name} is not valid from state "
                            f"{from_state.name}"
                        )
                if transition.destination_state is not None and transition.destination_state is not state:
                    to_nodeid = getattr(transition.destination_state.node, "nodeid", None)
                    to_nodeid_matches = to_nodeid is not None and to_nodeid == getattr(state.node, "nodeid", None)
                    if not to_nodeid_matches:
                        raise ValueError(
                            f"Statemachine: {self._name} -> transition {transition.name} is not valid to state "
                            f"{state.name}"
                        )

            await self._write_state(state)
            if transition:
                await self._write_transition(transition)
            if event_msg:
                if isinstance(event_msg, str):
                    event_msg = ua.LocalizedText(event_msg, self.locale)
                if not isinstance(event_msg, ua.LocalizedText):
                    raise ValueError(
                        f"Statemachine: {self._name} -> event_msg: {event_msg} is not a instance of LocalizedText"
                    )
                self._evgen.event.Message = event_msg
                self._evgen.event.Severity = severity
                self._evgen.event.ToState = ua.LocalizedText(state.name, self.locale)
                self._evgen.event.FromState = ua.LocalizedText(from_state.name, self.locale)
                if transition:
                    self._evgen.event.Transition = ua.LocalizedText(transition.name, self.locale)
                    setattr(self._evgen.event, "Transition/Id", transition.node.nodeid if transition.node else transition.id)
                setattr(self._evgen.event, "FromState/Id", from_state.node.nodeid if from_state.node else from_state.id)
                setattr(self._evgen.event, "ToState/Id", state.node.nodeid if state.node else state.id)
                await self._evgen.trigger()
            self._current_state = state

    async def _write_state(self, state: State) -> None:
        if not isinstance(state, State):
            raise ValueError(
                f"Statemachine: {self._name} -> state: {state} is not a instance of StateMachine.State class"
            )
        await self._current_state_node.write_value(
            ua.LocalizedText(state.name, self.locale), ua.VariantType.LocalizedText
        )
        if state.node:
            if self._current_state_id_node:
                await self._current_state_id_node.write_value(state.node.nodeid, varianttype=ua.VariantType.NodeId)
            if self._current_state_name_node and state.name:
                await self._current_state_name_node.write_value(state.name, ua.VariantType.QualifiedName)
            if self._current_state_number_node and state.number:
                await self._current_state_number_node.write_value(state.number, ua.VariantType.UInt32)
            if self._current_state_effective_display_name_node and state.effectivedisplayname:
                await self._current_state_effective_display_name_node.write_value(
                    state.effectivedisplayname, ua.VariantType.LocalizedText
                )

    async def _write_transition(self, transition: Transition) -> None:
        """
        transition: Transition
        issub: boolean (true if it is a transition between substates)
        """
        if not isinstance(transition, Transition):
            raise ValueError(
                f"Statemachine: {self._name} -> state: {transition} is not a instance of StateMachine.Transition class"
            )
        now = datetime.datetime.now(datetime.UTC)
        transition._transitiontime = now
        transition._effectivetransitiontime = now
        if self._last_transition_node is None:
            return
        await self._last_transition_node.write_value(
            ua.LocalizedText(transition.name, self.locale), ua.VariantType.LocalizedText
        )
        if self._optionals:
            if self._last_transition_id_node:
                await self._last_transition_id_node.write_value(
                    transition.node.nodeid, varianttype=ua.VariantType.NodeId
                )
            if self._last_transition_name_node and transition.name:
                await self._last_transition_name_node.write_value(
                    ua.QualifiedName(transition.name, self._idx), ua.VariantType.QualifiedName
                )
            if self._last_transition_number_node and transition.number:
                await self._last_transition_number_node.write_value(transition.number, ua.VariantType.UInt32)
            if self._last_transition_transitiontime_node and transition._transitiontime:
                await self._last_transition_transitiontime_node.write_value(
                    transition._transitiontime, ua.VariantType.DateTime
                )
            if self._last_transition_effectivetransitiontime_node:
                await self._last_transition_effectivetransitiontime_node.write_value(
                    transition._effectivetransitiontime, ua.VariantType.DateTime
                )
        if transition.node:
            try:
                effective_node = await transition.node.get_child_from_string("0:EffectiveTransitionTime")
                await effective_node.write_value(transition.effectivetransitiontime, ua.VariantType.DateTime)
            except ua.UaStatusCodeError:
                pass
            if transition.source_state and transition.source_state.node:
                source_refs = await transition.node.get_references(ua.NodeId(ua.ObjectIds.FromState), includesubtypes=False)
                if not any(ref.NodeId == transition.source_state.node.nodeid for ref in source_refs):
                    await transition.node.add_reference(
                        transition.source_state.node.nodeid,
                        ua.NodeId(ua.ObjectIds.FromState),
                        True,
                        False,
                    )
            if transition.destination_state and transition.destination_state.node:
                destination_refs = await transition.node.get_references(
                    ua.NodeId(ua.ObjectIds.ToState), includesubtypes=False
                )
                if not any(ref.NodeId == transition.destination_state.node.nodeid for ref in destination_refs):
                    await transition.node.add_reference(
                        transition.destination_state.node.nodeid,
                        ua.NodeId(ua.ObjectIds.ToState),
                        True,
                        False,
                    )

    async def add_state(
        self, state: State, state_type: ua.NodeId = ua.NodeId(2307, 0), optionals: bool = False
    ) -> Node:
        """
        this method adds a state object to the statemachines address space
        state: State,
        InitialStateType: ua.NodeId(2309, 0),
        StateType: ua.NodeId(2307, 0),
        ChoiceStateType: ua.NodeId(15109,0),
        """
        if not isinstance(state, State):
            raise ValueError(
                f"Statemachine: {self._name} -> state: {state} is not a instance of StateMachine.State class"
            )
        if state_type not in [ua.NodeId(2309, 0), ua.NodeId(2307, 0), ua.NodeId(15109, 0)]:
            # unknown state type!
            raise ValueError(
                f"Statemachine: {self._name} -> state_type: {state_type} is not in list: [ua.NodeId(2309, 0),ua.NodeId(2307, 0),ua.NodeId(15109,0)]"
            )
        if not state.name:
            raise ValueError(f"Statemachine: {self._name} -> State.name is None")
        if not state.number:
            raise ValueError(f"Statemachine: {self._name} -> State.number is None")
        state.node = await self._state_machine_node.add_object(
            self._idx, state.name, objecttype=state_type, instantiate_optional=optionals
        )
        state_number = await state.node.get_child_from_string("0:StateNumber")
        await state_number.write_value(state.number, ua.VariantType.UInt32)
        if not state.id:
            state.id = state.node.nodeid
        if isinstance(state.node.nodeid, ua.NodeId):
            self._states[state.node.nodeid] = state
        if isinstance(state.id, ua.Variant):
            nodeid = state.id.Value
            if isinstance(nodeid, ua.NodeId):
                self._states[nodeid] = state
        return state.node

    async def add_transition(
        self, transition: Transition, transition_type: ua.NodeId = ua.NodeId(2310, 0), optionals: bool = False
    ) -> Node:
        """
        this method adds a transition object to the statemachines address space
        transition: Transition,
        transition_type: ua.NodeId(2310, 0),
        """
        if not isinstance(transition, Transition):
            raise ValueError(
                f"Statemachine: {self._name} -> state: {transition} is not a instance of StateMachine.Transition class"
            )
        if not transition.name:
            raise ValueError(f"Statemachine: {self._name} -> Transition.name is None")
        transition.node = await self._state_machine_node.add_object(
            self._idx, transition.name, objecttype=transition_type, instantiate_optional=optionals
        )
        transition_number = await transition.node.get_child_from_string("0:TransitionNumber")
        await transition_number.write_value(transition.number, ua.VariantType.UInt32)
        if not transition.id:
            transition.id = transition.node.nodeid
        if optionals:
            children = await transition.node.get_children()
            childnames = [(await child.read_browse_name()).Name for child in children]
            if "EffectiveTransitionTime" not in childnames:
                await transition.node.add_property(
                    0,
                    "EffectiveTransitionTime",
                    transition.effectivetransitiontime,
                    ua.VariantType.DateTime,
                )
        return transition.node


class FiniteStateMachine(StateMachine):
    """
    Implementation of an FiniteStateMachineType a little more advanced than the basic one
    if you need to know the available states and transition from clientside
    """

    def __init__(
        self,
        server: Server | None = None,
        parent: Node | None = None,
        idx: int | None = None,
        name: str | None = None,
    ) -> None:
        super().__init__(server, parent, idx, name)
        if name is None:
            self._name = "FiniteStateMachine"
        self._state_machine_type = ua.NodeId(2771, 0)
        self._available_states_node: Node = None  # type: ignore[assignment]
        self._available_transitions_node: Node = None  # type: ignore[assignment]

    async def set_available_states(self, states: list[ua.NodeId]) -> None:
        if not self._available_states_node:
            self._available_states_node = await self._state_machine_node.get_child_from_string("0:AvailableStates")
        if isinstance(states, list) and all(isinstance(state, ua.NodeId) for state in states):
            await self._available_states_node.write_value(states, varianttype=ua.VariantType.NodeId)
        else:
            raise ValueError(f"Statemachine: {self._name} -> states: {states} must be a list of NodeIds")

    async def set_available_transitions(self, transitions: list[ua.NodeId]) -> None:
        if self._optionals:
            if not self._available_transitions_node:
                self._available_transitions_node = await self._state_machine_node.get_child_from_string(
                    "0:AvailableTransitions"
                )
            if isinstance(transitions, list) and all(isinstance(transition, ua.NodeId) for transition in transitions):
                await self._available_transitions_node.write_value(transitions, varianttype=ua.VariantType.NodeId)
            else:
                raise ValueError(f"Statemachine: {self._name} -> transitions: {transitions} must be a list of NodeIds")


class ExclusiveLimitStateMachine(FiniteStateMachine):
    """
    NOT IMPLEMENTED "ExclusiveLimitStateMachineType"
    """

    def __init__(
        self,
        server: Server | None = None,
        parent: Node | None = None,
        idx: int | None = None,
        name: str | None = None,
    ) -> None:
        super().__init__(server, parent, idx, name)
        if name is None:
            name = "ExclusiveLimitStateMachine"
        self._state_machine_type = ua.NodeId(9318, 0)
        raise NotImplementedError


class FileTransferStateMachine(FiniteStateMachine):
    """
    NOT IMPLEMENTED "FileTransferStateMachineType"
    https://reference.opcfoundation.org/v104/Core/ObjectTypes/FileTransferStateMachineType/
    https://reference.opcfoundation.org/v104/Core/docs/Part5/C.4.6/
    """

    def __init__(
        self,
        server: Server | None = None,
        parent: Node | None = None,
        idx: int | None = None,
        name: str | None = None,
    ) -> None:
        super().__init__(server, parent, idx, name)
        if name is None:
            name = "FileTransferStateMachine"
        self._state_machine_type = ua.NodeId(15803, 0)
        raise NotImplementedError


class ProgramStateMachine(FiniteStateMachine):
    """
    https://reference.opcfoundation.org/v104/Core/docs/Part10/4.2.3/
    Implementation of an ProgramStateMachine its quite a complex statemachine with the
    optional possibility to make the statchange from clientside via opcua-methods
    """

    def __init__(
        self,
        server: Server | None = None,
        parent: Node | None = None,
        idx: int | None = None,
        name: str | None = None,
    ) -> None:
        super().__init__(server, parent, idx, name)
        if name is None:
            name = "ProgramStateMachine"
        self._state_machine_type = ua.NodeId(2391, 0)
        self.evtype = ProgramTransitionEvent()
        raise NotImplementedError


class ShelvedStateMachine(FiniteStateMachine):
    """
    NOT IMPLEMENTED "ShelvedStateMachineType"
    """

    def __init__(
        self,
        server: Server | None = None,
        parent: Node | None = None,
        idx: int | None = None,
        name: str | None = None,
    ) -> None:
        super().__init__(server, parent, idx, name)
        if name is None:
            name = "ShelvedStateMachine"
        self._state_machine_type = ua.NodeId(2929, 0)
        raise NotImplementedError
