"""
https://reference.opcfoundation.org/v104/Core/docs/Part10/
https://reference.opcfoundation.org/v104/Core/docs/Part10/4.2.1/
Basic statemachines described in OPC UA Spec.:
StateMachineType
FiniteStateMachineType
ExclusiveLimitStateMachineType
FileTransferStateMachineType
ProgramStateMachineType
ShelvedStateMachineType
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


_EVENT_FIELDS = (
    "Message",
    "Severity",
    "FromState",
    "ToState",
    "FromState/Id",
    "ToState/Id",
    "Transition",
    "Transition/Id",
)


def _id_variant(value: Any) -> ua.Variant:
    if isinstance(value, ua.NodeId):
        return ua.Variant(value, ua.VariantType.NodeId)
    if isinstance(value, str):
        return ua.Variant(value, ua.VariantType.String)
    raise ValueError(f"id must be a NodeId or a string, got {type(value).__name__}")


def _event_variant(value: Any) -> ua.Variant:
    if isinstance(value, ua.Variant):
        return value
    if value is None:
        return ua.Variant(None, ua.VariantType.Null)
    if isinstance(value, ua.NodeId):
        return ua.Variant(value, ua.VariantType.NodeId)
    if isinstance(value, str):
        return ua.Variant(value, ua.VariantType.String)
    raise ValueError(f"event value must be a Variant, NodeId or string, got {type(value).__name__}")


def _semantic_nodeid(identifier: Any) -> ua.NodeId | None:
    if isinstance(identifier, ua.Variant):
        identifier = identifier.Value
    if isinstance(identifier, ua.NodeId):
        return identifier
    return None


def _state_nodeid(state: State) -> ua.NodeId | None:
    nodeid = _semantic_nodeid(state.id)
    if nodeid is not None:
        return nodeid
    return getattr(state.node, "nodeid", None)


def _transition_nodeid(transition: Transition) -> ua.NodeId | None:
    nodeid = _semantic_nodeid(transition.id)
    if nodeid is not None:
        return nodeid
    return getattr(transition.node, "nodeid", None)


class TransitionGuard:
    async def can_transition(self, from_state: "State", to_state: "State") -> bool:
        raise NotImplementedError


class StateTransitionMap:
    def __init__(self) -> None:
        self._transitions: dict[tuple[State, State], bool] = {}

    def allow_transition(self, from_state: "State", to_state: "State") -> None:
        self._transitions[(from_state, to_state)] = True

    def deny_transition(self, from_state: "State", to_state: "State") -> None:
        self._transitions[(from_state, to_state)] = False

    def is_allowed(self, from_state: "State", to_state: "State") -> bool:
        if not self._transitions:
            return True
        return self._transitions.get((from_state, to_state), False)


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
            self.id: Any = _id_variant(id)
        else:
            self.id = id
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
            self.id: Any = _id_variant(id)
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
        self._last_transition_node: Node | None = None
        self._last_transition_id_node: Node | None = None
        self._last_transition_name_node: Node | None = None
        self._last_transition_number_node: Node | None = None
        self._last_transition_transitiontime_node: Node | None = None
        self._last_transition_effectivetransitiontime_node: Node | None = None
        self._evgen: EventGenerator = None  # type: ignore[assignment]
        self.evtype = TransitionEvent()
        self._current_state = State(None)
        self._states: dict[ua.NodeId, State] = {}
        self._transitions: dict[ua.NodeId, Transition] = {}
        self._state_names: dict[str, State] = {}
        self._state_numbers: dict[int, State] = {}
        self._transition_names: dict[str, Transition] = {}
        self._transition_numbers: dict[int, Transition] = {}
        self.transition_map: StateTransitionMap | None = None
        self.transition_guard: TransitionGuard | None = None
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
                self._last_transition_effectivetransitiontime_node = (
                    await self._last_transition_node.get_child_from_string("0:EffectiveTransitionTime")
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
            if browse_name.NamespaceIndex == 0 and browse_name.Name in names:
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
                if transition.node is None:
                    raise ValueError(
                        f"Statemachine: {self._name} -> transition {transition.name} is not associated "
                        "with an address-space node"
                    )
                if transition.source_state is not None and transition.source_state is not from_state:
                    from_nodeid = getattr(transition.source_state.node, "nodeid", None)
                    from_nodeid_matches = from_nodeid is not None and from_nodeid == getattr(
                        from_state.node, "nodeid", None
                    )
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
            if self.transition_map is not None and not self.transition_map.is_allowed(from_state, state):
                raise ValueError(
                    f"Statemachine: {self._name} -> transition from {from_state.name} to {state.name} is not allowed"
                )
            if self.transition_guard is not None:
                allowed = await self.transition_guard.can_transition(from_state, state)
                if not allowed:
                    raise ValueError(
                        f"Statemachine: {self._name} -> transition guard rejected {from_state.name} -> {state.name}"
                    )

            state_snapshot = await self._snapshot_state()
            transition_snapshot = await self._snapshot_transition(transition) if transition else None
            transition_timestamps = (
                (transition._transitiontime, transition._effectivetransitiontime) if transition else None
            )
            transition_reference_snapshot = (
                await self._snapshot_transition_references(transition) if transition else None
            )
            try:
                await self._write_state(state)
                if transition:
                    await self._write_transition(transition)
            except Exception:
                await self._restore_snapshot(state_snapshot)
                if transition_snapshot:
                    await self._restore_snapshot(transition_snapshot)
                if transition and transition_timestamps:
                    transition._transitiontime, transition._effectivetransitiontime = transition_timestamps
                if transition and transition_reference_snapshot:
                    await self._restore_transition_references(transition, transition_reference_snapshot)
                raise
            if event_msg:
                if isinstance(event_msg, str):
                    event_msg = ua.LocalizedText(event_msg, self.locale)
                if not isinstance(event_msg, ua.LocalizedText):
                    raise ValueError(
                        f"Statemachine: {self._name} -> event_msg: {event_msg} is not a instance of LocalizedText"
                    )
                event = self._evgen.event
                for field in _EVENT_FIELDS:
                    if field in vars(event):
                        setattr(event, field, None)
                event.Message = event_msg
                event.Severity = severity
                event.ToState = ua.LocalizedText(state.name, self.locale)
                event.FromState = ua.LocalizedText(from_state.name, self.locale)
                if transition:
                    event.Transition = ua.LocalizedText(transition.name, self.locale)
                    setattr(event, "Transition/Id", _event_variant(_transition_nodeid(transition)))
                setattr(event, "FromState/Id", _event_variant(_state_nodeid(from_state)))
                setattr(event, "ToState/Id", _event_variant(_state_nodeid(state)))
                await self._evgen.trigger()
            self._current_state = state

    async def _snapshot_node(
        self,
        node: Node | None,
        variant_type: ua.VariantType,
    ) -> tuple[Node, Any, ua.VariantType] | None:
        if node is None:
            return None
        return node, await node.read_value(), variant_type

    async def _snapshot_state(self) -> list[tuple[Node, Any, ua.VariantType]]:
        snapshot: list[tuple[Node, Any, ua.VariantType]] = []
        nodes = (
            (self._current_state_node, ua.VariantType.LocalizedText),
            (self._current_state_id_node, ua.VariantType.NodeId),
            (self._current_state_name_node, ua.VariantType.QualifiedName),
            (self._current_state_number_node, ua.VariantType.UInt32),
            (self._current_state_effective_display_name_node, ua.VariantType.LocalizedText),
        )
        for node, variant_type in nodes:
            item = await self._snapshot_node(node, variant_type)
            if item:
                snapshot.append(item)
        return snapshot

    async def _snapshot_transition(self, transition: Transition) -> list[tuple[Node, Any, ua.VariantType]]:
        snapshot: list[tuple[Node, Any, ua.VariantType]] = []
        nodes = (
            (self._last_transition_node, ua.VariantType.LocalizedText),
            (self._last_transition_id_node, ua.VariantType.NodeId),
            (self._last_transition_name_node, ua.VariantType.QualifiedName),
            (self._last_transition_number_node, ua.VariantType.UInt32),
            (self._last_transition_transitiontime_node, ua.VariantType.DateTime),
            (self._last_transition_effectivetransitiontime_node, ua.VariantType.DateTime),
        )
        for node, variant_type in nodes:
            item = await self._snapshot_node(node, variant_type)
            if item:
                snapshot.append(item)
        if transition.node:
            try:
                effective_node = await transition.node.get_child_from_string("0:EffectiveTransitionTime")
            except ua.UaStatusCodeError:
                pass
            else:
                item = await self._snapshot_node(effective_node, ua.VariantType.DateTime)
                if item:
                    snapshot.append(item)
        return snapshot

    async def _snapshot_transition_references(self, transition: Transition) -> dict[ua.NodeId, set[ua.NodeId]] | None:
        if transition.node is None:
            return None
        snapshot: dict[ua.NodeId, set[ua.NodeId]] = {}
        for browse_name in ("FromState", "ToState"):
            reftype = ua.NodeId(getattr(ua.ObjectIds, browse_name))
            references = await transition.node.get_references(reftype, includesubtypes=False)
            snapshot[reftype] = {reference.NodeId for reference in references}
        return snapshot

    async def _restore_transition_references(
        self,
        transition: Transition,
        snapshot: dict[ua.NodeId, set[ua.NodeId]],
    ) -> None:
        if transition.node is None:
            return
        for reftype, expected_targets in snapshot.items():
            references = await transition.node.get_references(reftype, includesubtypes=False)
            current_targets = {reference.NodeId for reference in references}
            for target in current_targets - expected_targets:
                await transition.node.delete_reference(target, reftype, True, False)
            for target in expected_targets - current_targets:
                await transition.node.add_reference(target, reftype, True, False)

    async def _restore_snapshot(self, snapshot: list[tuple[Node, Any, ua.VariantType]]) -> None:
        for node, value, variant_type in reversed(snapshot):
            if value is None:
                continue
            await node.write_value(value, variant_type)

    async def _write_state(self, state: State) -> None:
        if not isinstance(state, State):
            raise ValueError(
                f"Statemachine: {self._name} -> state: {state} is not a instance of StateMachine.State class"
            )
        await self._current_state_node.write_value(
            ua.LocalizedText(state.name, self.locale), ua.VariantType.LocalizedText
        )
        state_id = _state_nodeid(state)
        if state.node:
            if self._current_state_id_node and state_id is not None:
                await self._current_state_id_node.write_value(state_id, varianttype=ua.VariantType.NodeId)
            if self._current_state_name_node and state.name:
                await self._current_state_name_node.write_value(state.name, ua.VariantType.QualifiedName)
            if self._current_state_number_node and state.number is not None:
                await self._current_state_number_node.write_value(state.number, ua.VariantType.UInt32)
            if self._current_state_effective_display_name_node and state.effectivedisplayname:
                await self._current_state_effective_display_name_node.write_value(
                    state.effectivedisplayname, ua.VariantType.LocalizedText
                )

    async def _write_transition(self, transition: Transition) -> None:
        if not isinstance(transition, Transition):
            raise ValueError(
                f"Statemachine: {self._name} -> state: {transition} is not a instance of StateMachine.Transition class"
            )
        if transition.node is None:
            raise ValueError(
                f"Statemachine: {self._name} -> transition {transition.name} is not associated "
                "with an address-space node"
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
                transition_id = _transition_nodeid(transition)
                if transition_id is not None:
                    await self._last_transition_id_node.write_value(transition_id, varianttype=ua.VariantType.NodeId)
            if self._last_transition_name_node and transition.name:
                await self._last_transition_name_node.write_value(
                    ua.QualifiedName(transition.name, self._idx), ua.VariantType.QualifiedName
                )
            if self._last_transition_number_node and transition.number is not None:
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
                source_refs = await transition.node.get_references(
                    ua.NodeId(ua.ObjectIds.FromState), includesubtypes=False
                )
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
        if state.number is None:
            raise ValueError(f"Statemachine: {self._name} -> State.number is None")
        if state.name in self._state_names:
            raise ValueError(f"Statemachine: {self._name} -> duplicate State.name: {state.name}")
        if state.number in self._state_numbers:
            raise ValueError(f"Statemachine: {self._name} -> duplicate State.number: {state.number}")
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
        self._state_names[state.name] = state
        self._state_numbers[state.number] = state
        if isinstance(self, FiniteStateMachine):
            await self.set_available_states(list(self._states.keys()))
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
        if transition.number is None:
            raise ValueError(f"Statemachine: {self._name} -> Transition.number is None")
        if transition.name in self._transition_names:
            raise ValueError(f"Statemachine: {self._name} -> duplicate Transition.name: {transition.name}")
        if transition.number in self._transition_numbers:
            raise ValueError(f"Statemachine: {self._name} -> duplicate Transition.number: {transition.number}")
        transition.node = await self._state_machine_node.add_object(
            self._idx, transition.name, objecttype=transition_type, instantiate_optional=optionals
        )
        transition_number = await transition.node.get_child_from_string("0:TransitionNumber")
        await transition_number.write_value(transition.number, ua.VariantType.UInt32)
        if not transition.id:
            transition.id = transition.node.nodeid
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
        if isinstance(transition.node.nodeid, ua.NodeId):
            self._transitions[transition.node.nodeid] = transition
        self._transition_names[transition.name] = transition
        self._transition_numbers[transition.number] = transition
        if isinstance(self, FiniteStateMachine):
            await self.set_available_transitions(list(self._transitions.keys()))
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
            try:
                self._available_states_node = await self._state_machine_node.get_child_from_string("0:AvailableStates")
            except ua.UaStatusCodeError:
                return
        if isinstance(states, list) and all(isinstance(state, ua.NodeId) for state in states):
            await self._available_states_node.write_value(states, varianttype=ua.VariantType.NodeId)
        else:
            raise ValueError(f"Statemachine: {self._name} -> states: {states} must be a list of NodeIds")

    async def set_available_transitions(self, transitions: list[ua.NodeId]) -> None:
        if not self._available_transitions_node:
            try:
                self._available_transitions_node = await self._state_machine_node.get_child_from_string(
                    "0:AvailableTransitions"
                )
            except ua.UaStatusCodeError:
                return
        if isinstance(transitions, list) and all(isinstance(transition, ua.NodeId) for transition in transitions):
            await self._available_transitions_node.write_value(transitions, varianttype=ua.VariantType.NodeId)
        else:
            raise ValueError(f"Statemachine: {self._name} -> transitions: {transitions} must be a list of NodeIds")

    def _get_transition(self, source_state: State, destination_state: State) -> Transition | None:
        source_nodeid = getattr(source_state.node, "nodeid", None)
        destination_nodeid = getattr(destination_state.node, "nodeid", None)
        if source_nodeid is None or destination_nodeid is None:
            return None
        for transition in self._transitions.values():
            transition_source = getattr(transition.source_state, "node", None)
            transition_destination = getattr(transition.destination_state, "node", None)
            transition_source_nodeid = getattr(transition_source, "nodeid", None)
            transition_destination_nodeid = getattr(transition_destination, "nodeid", None)
            if transition_source_nodeid == source_nodeid and transition_destination_nodeid == destination_nodeid:
                return transition
        return None

    async def _initialize_transition(
        self,
        name: str,
        number: int,
        source_state: State,
        destination_state: State,
        optionals: bool = False,
    ) -> Transition:
        try:
            node = await self._state_machine_node.get_child_from_string(f"0:{name}")
            transition_number = await node.get_child_from_string("0:TransitionNumber")
            actual_number = await transition_number.read_value()
            await transition_number.write_value(number, ua.VariantType.UInt32)
            actual_number = number
        except ua.UaStatusCodeError:
            transition = Transition(
                None,
                name,
                number,
                source_state=source_state,
                destination_state=destination_state,
            )
            node = await self.add_transition(transition, optionals=optionals)
            actual_number = number
        transition = Transition(
            node.nodeid,
            name,
            actual_number,
            node=node,
            source_state=source_state,
            destination_state=destination_state,
        )
        transition.id = node.nodeid
        for browse_name, target in (
            ("FromState", source_state),
            ("ToState", destination_state),
        ):
            references = await node.get_references(
                ua.NodeId(getattr(ua.ObjectIds, browse_name)),
                includesubtypes=False,
            )
            if target.node and not any(ref.NodeId == target.node.nodeid for ref in references):
                await node.add_reference(
                    target.node.nodeid,
                    ua.NodeId(getattr(ua.ObjectIds, browse_name)),
                    True,
                    False,
                )
        self._transitions[node.nodeid] = transition
        self._transition_names[name] = transition
        self._transition_numbers[actual_number] = transition
        await self.set_available_transitions(list(self._transitions.keys()))
        return transition


class ExclusiveLimitStateMachine(FiniteStateMachine):
    """Exclusive limit state machine for monotonic limit alarm ranges."""

    def __init__(
        self,
        server: Server | None = None,
        parent: Node | None = None,
        idx: int | None = None,
        name: str | None = None,
    ) -> None:
        super().__init__(server, parent, idx, name)
        if name is None:
            self._name = "ExclusiveLimitStateMachine"
        self._state_machine_type = ua.NodeId(9318, 0)
        self.low_low_limit = 0.0
        self.low_limit = 0.0
        self.high_limit = 0.0
        self.high_high_limit = 0.0
        self._states_by_name: dict[str, State] = {}

    async def install(self, optionals: bool = False) -> None:
        await super().install(optionals)
        await self._initialize_states(
            {
                "LowLowLimitExceeded": 4,
                "LowLimitExceeded": 3,
                "HighLimitExceeded": 2,
                "HighHighLimitExceeded": 1,
            }
        )
        await self.change_state(self._states_by_name["LowLimitExceeded"])
        # The concrete type defines only adjacent limit transitions.  It is used
        # as a sub-state machine by an active parent, so direct changes are
        # controlled by the parent alarm state machine.
        self.transition_map = None
        await self._initialize_transition(
            "LowLowToLow",
            43,
            self._states_by_name["LowLowLimitExceeded"],
            self._states_by_name["LowLimitExceeded"],
            optionals,
        )
        await self._initialize_transition(
            "LowToLowLow",
            34,
            self._states_by_name["LowLimitExceeded"],
            self._states_by_name["LowLowLimitExceeded"],
            optionals,
        )
        await self._initialize_transition(
            "HighToHighHigh",
            21,
            self._states_by_name["HighLimitExceeded"],
            self._states_by_name["HighHighLimitExceeded"],
            optionals,
        )
        await self._initialize_transition(
            "HighHighToHigh",
            12,
            self._states_by_name["HighHighLimitExceeded"],
            self._states_by_name["HighLimitExceeded"],
            optionals,
        )

    async def _initialize_states(self, names: dict[str, int]) -> None:
        address_names = {
            "LowLowLimitExceeded": ("LowLow", "LowLowLimitExceeded"),
            "LowLimitExceeded": ("Low", "LowLimitExceeded"),
            "HighLimitExceeded": ("High", "HighLimitExceeded"),
            "HighHighLimitExceeded": ("HighHigh", "HighHighLimitExceeded"),
        }
        for logical_name, number in names.items():
            node = None
            for candidate in address_names[logical_name]:
                try:
                    node = await self._state_machine_node.get_child_from_string(f"0:{candidate}")
                    break
                except ua.UaStatusCodeError:
                    continue
            if node is None:
                state = State(f"{logical_name}-Id", logical_name, number)
                node = await self.add_state(state)
            else:
                try:
                    state_number_node = await node.get_child_from_string("0:StateNumber")
                    await state_number_node.write_value(number, ua.VariantType.UInt32)
                except ua.UaStatusCodeError:
                    pass
                state = State(node.nodeid, logical_name, number, node=node)
                self._states[node.nodeid] = state
            self._states_by_name[logical_name] = state
        await self.set_available_states([state.node.nodeid for state in self._states_by_name.values()])

    async def set_limits(
        self,
        low_low: float,
        low: float,
        high: float,
        high_high: float,
    ) -> None:
        if not low_low <= low <= high <= high_high:
            raise ValueError("Limits must satisfy low_low <= low <= high <= high_high")
        self.low_low_limit = low_low
        self.low_limit = low
        self.high_limit = high
        self.high_high_limit = high_high

    async def set_value(self, value: float) -> State:
        if value <= self.low_low_limit:
            name = "LowLowLimitExceeded"
        elif value <= self.low_limit:
            name = "LowLimitExceeded"
        elif value >= self.high_high_limit:
            name = "HighHighLimitExceeded"
        elif value >= self.high_limit:
            name = "HighLimitExceeded"
        else:
            return await self.read_current_state()
        state = self._states_by_name[name]
        from_state = await self.read_current_state()
        if from_state.node is not None and state.node is not None and from_state.node.nodeid != state.node.nodeid:
            transition = self._get_transition(from_state, state)
            await self.change_state(state, transition)
        else:
            await self.change_state(state)
        return state


class FileTransferStateMachine(FiniteStateMachine):
    """File transfer state machine with read/write and error paths."""

    def __init__(
        self,
        server: Server | None = None,
        parent: Node | None = None,
        idx: int | None = None,
        name: str | None = None,
    ) -> None:
        super().__init__(server, parent, idx, name)
        if name is None:
            self._name = "FileTransferStateMachine"
        self._state_machine_type = ua.NodeId(15803, 0)
        self._states_by_name: dict[str, State] = {}
        self.file_handle: ua.NodeId | None = None
        self.progress = 0
        self._last_error: str | None = None

    async def install(self, optionals: bool = False) -> None:
        await super().install(optionals)
        await self._initialize_states()
        await self.change_state(self._states_by_name["Idle"])
        transition_map = StateTransitionMap()
        for from_name, to_name in (
            ("Idle", "ReadPrepare"),
            ("ReadPrepare", "ReadTransfer"),
            ("ReadPrepare", "Error"),
            ("ReadTransfer", "Idle"),
            ("ReadTransfer", "Error"),
            ("Idle", "ApplyWrite"),
            ("ApplyWrite", "Idle"),
            ("ApplyWrite", "Error"),
            ("Error", "Idle"),
        ):
            transition_map.allow_transition(
                self._states_by_name[from_name],
                self._states_by_name[to_name],
            )
        self.transition_map = transition_map
        for name, number, source, destination in (
            ("IdleToReadPrepare", 12, "Idle", "ReadPrepare"),
            ("ReadPrepareToReadTransfer", 23, "ReadPrepare", "ReadTransfer"),
            ("ReadTransferToIdle", 31, "ReadTransfer", "Idle"),
            ("IdleToApplyWrite", 14, "Idle", "ApplyWrite"),
            ("ApplyWriteToIdle", 41, "ApplyWrite", "Idle"),
            ("ReadPrepareToError", 25, "ReadPrepare", "Error"),
            ("ReadTransferToError", 35, "ReadTransfer", "Error"),
            ("ApplyWriteToError", 45, "ApplyWrite", "Error"),
            ("ErrorToIdle", 51, "Error", "Idle"),
        ):
            await self._initialize_transition(
                name,
                number,
                self._states_by_name[source],
                self._states_by_name[destination],
                optionals,
            )
        await self._link_method("Reset", self.reset)

    async def _initialize_states(self) -> None:
        states = (
            ("Idle", 1, 15815),
            ("ReadPrepare", 2, 15817),
            ("ReadTransfer", 3, 15819),
            ("ApplyWrite", 4, 15821),
            ("Error", 5, 15823),
        )
        for name, number, standard_nodeid in states:
            state_id = ua.NodeId(standard_nodeid, 0)
            try:
                node = await self._state_machine_node.get_child_from_string(f"0:{name}")
                await (await node.get_child_from_string("0:StateNumber")).write_value(number, ua.VariantType.UInt32)
                state = State(state_id, name, number, node=node)
                self._states[state_id] = state
            except ua.UaStatusCodeError:
                state = State(state_id, name, number)
                await self.add_state(state)
            self._states_by_name[name] = state
        await self.set_available_states(
            [nodeid for state in self._states_by_name.values() if (nodeid := _state_nodeid(state)) is not None]
        )

    async def _link_method(self, name: str, callback: Any) -> None:
        try:
            method = await self._state_machine_node.get_child_from_string(f"0:{name}")
        except ua.UaStatusCodeError:
            method = await self._state_machine_node.add_method(self._idx, name, callback)
        self._server.link_method(method, callback)

    async def generate_file_for_read(self, parent: ua.NodeId) -> list[Any]:
        read_prepare = self._states_by_name["ReadPrepare"]
        read_transfer = self._states_by_name["ReadTransfer"]
        from_state = await self.read_current_state()
        await self.change_state(
            read_prepare,
            self._get_transition(from_state, read_prepare),
        )
        await self.change_state(
            read_transfer,
            self._get_transition(read_prepare, read_transfer),
        )
        self.progress = 100
        return []

    async def generate_file_for_write(self, parent: ua.NodeId) -> list[Any]:
        state = self._states_by_name["ApplyWrite"]
        from_state = await self.read_current_state()
        await self.change_state(state, self._get_transition(from_state, state))
        return []

    async def request_file_transfer(self, parent: ua.NodeId) -> list[Any]:
        from_state = await self.read_current_state()
        if from_state.name in ("ReadTransfer", "ApplyWrite"):
            idle = self._states_by_name["Idle"]
            await self.change_state(idle, self._get_transition(from_state, idle))
        return []

    async def fail(self, error: str) -> None:
        self._last_error = error
        error_state = self._states_by_name["Error"]
        from_state = await self.read_current_state()
        await self.change_state(error_state, self._get_transition(from_state, error_state))

    async def reset(self, parent: ua.NodeId | None = None) -> list[Any]:
        self.progress = 0
        self.file_handle = None
        self._last_error = None
        idle = self._states_by_name["Idle"]
        from_state = await self.read_current_state()
        await self.change_state(idle, self._get_transition(from_state, idle))
        return []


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
            self._name = "ProgramStateMachine"
        self._state_machine_type = ua.NodeId(2391, 0)
        self.evtype = ProgramTransitionEvent()
        self._states_by_name: dict[str, State] = {}
        self.execution_history: list[dict[str, Any]] = []
        self.intermediate_result: Any = None

    async def install(self, optionals: bool = False) -> None:
        await super().install(optionals)
        await self._initialize_states()
        await self.change_state(self._states_by_name["Halted"])
        transition_map = StateTransitionMap()
        for from_name, to_name in (
            ("Halted", "Ready"),
            ("Ready", "Running"),
            ("Ready", "Halted"),
            ("Running", "Suspended"),
            ("Running", "Ready"),
            ("Running", "Halted"),
            ("Suspended", "Running"),
            ("Suspended", "Ready"),
            ("Suspended", "Halted"),
        ):
            transition_map.allow_transition(
                self._states_by_name[from_name],
                self._states_by_name[to_name],
            )
        self.transition_map = transition_map
        for name, number, source, destination in (
            ("HaltedToReady", 1, "Halted", "Ready"),
            ("ReadyToRunning", 2, "Ready", "Running"),
            ("RunningToHalted", 3, "Running", "Halted"),
            ("RunningToReady", 4, "Running", "Ready"),
            ("RunningToSuspended", 5, "Running", "Suspended"),
            ("SuspendedToRunning", 6, "Suspended", "Running"),
            ("SuspendedToHalted", 7, "Suspended", "Halted"),
            ("SuspendedToReady", 8, "Suspended", "Ready"),
            ("ReadyToHalted", 9, "Ready", "Halted"),
        ):
            await self._initialize_transition(
                name,
                number,
                self._states_by_name[source],
                self._states_by_name[destination],
                optionals,
            )
        for name in ("Start", "Suspend", "Resume", "Halt", "Reset"):
            try:
                method = await self._state_machine_node.get_child_from_string(f"0:{name}")
            except ua.UaStatusCodeError:
                method = await self._state_machine_node.add_method(
                    self._idx,
                    name,
                    getattr(self, name.lower()),
                )
            self._server.link_method(method, getattr(self, name.lower()))

    async def _initialize_states(self) -> None:
        states = (
            ("Halted", 11, 2406),
            ("Ready", 12, 2400),
            ("Running", 13, 2402),
            ("Suspended", 14, 2404),
        )
        for name, number, standard_nodeid in states:
            state_id = ua.NodeId(standard_nodeid, 0)
            try:
                node = await self._state_machine_node.get_child_from_string(f"0:{name}")
                await (await node.get_child_from_string("0:StateNumber")).write_value(number, ua.VariantType.UInt32)
                state = State(state_id, name, number, node=node)
                self._states[state_id] = state
            except ua.UaStatusCodeError:
                state = State(state_id, name, number)
                await self.add_state(state)
            self._states_by_name[name] = state
        await self.set_available_states(
            [nodeid for state in self._states_by_name.values() if (nodeid := _state_nodeid(state)) is not None]
        )

    def _record_transition(self, from_name: str, to_name: str) -> None:
        self.execution_history.append(
            {
                "from": from_name,
                "to": to_name,
                "time": datetime.datetime.now(datetime.UTC),
            }
        )

    async def _change_program_state(
        self,
        destination: State,
        transition: Transition | None,
        event_msg: str,
        intermediate_result: str,
    ) -> None:
        setattr(self._evgen.event, "IntermediateResult", ua.Variant(intermediate_result, ua.VariantType.String))
        try:
            await self.change_state(destination, transition, event_msg=event_msg)
        finally:
            setattr(self._evgen.event, "IntermediateResult", None)

    async def start(self, parent: ua.NodeId) -> list[Any]:
        current_state = await self.read_current_state()
        if current_state.name != "Ready":
            raise ua.UaStatusCodeError(ua.StatusCodes.BadInvalidState)
        running = self._states_by_name["Running"]
        await self._change_program_state(
            running,
            self._get_transition(current_state, running),
            "Program started",
            "Running",
        )
        self._record_transition("Ready", "Running")
        return []

    async def suspend(self, parent: ua.NodeId) -> list[Any]:
        current_state = await self.read_current_state()
        if current_state.name != "Running":
            raise ua.UaStatusCodeError(ua.StatusCodes.BadInvalidState)
        suspended = self._states_by_name["Suspended"]
        await self._change_program_state(
            suspended,
            self._get_transition(current_state, suspended),
            "Program suspended",
            "Suspended",
        )
        self._record_transition("Running", "Suspended")
        return []

    async def resume(self, parent: ua.NodeId) -> list[Any]:
        current_state = await self.read_current_state()
        if current_state.name != "Suspended":
            raise ua.UaStatusCodeError(ua.StatusCodes.BadInvalidState)
        running = self._states_by_name["Running"]
        await self._change_program_state(
            running,
            self._get_transition(current_state, running),
            "Program resumed",
            "Running",
        )
        self._record_transition("Suspended", "Running")
        return []

    async def halt(self, parent: ua.NodeId) -> list[Any]:
        current_state = await self.read_current_state()
        if current_state.name not in ("Running", "Ready", "Suspended"):
            raise ua.UaStatusCodeError(ua.StatusCodes.BadInvalidState)
        from_name = current_state.name or "Unknown"
        halted = self._states_by_name["Halted"]
        await self._change_program_state(
            halted,
            self._get_transition(current_state, halted),
            "Program halted",
            "Halted",
        )
        self._record_transition(from_name, "Halted")
        return []

    async def reset(self, parent: ua.NodeId) -> list[Any]:
        current_state = await self.read_current_state()
        if current_state.name != "Halted":
            raise ua.UaStatusCodeError(ua.StatusCodes.BadInvalidState)
        ready = self._states_by_name["Ready"]
        await self._change_program_state(
            ready,
            self._get_transition(current_state, ready),
            "Program reset",
            "Ready",
        )
        self.execution_history.clear()
        self.intermediate_result = None
        return []

    async def terminate(self, intermediate_result: Any = None) -> State:
        raise ua.UaStatusCodeError(ua.StatusCodes.BadInvalidState)


class ShelvedStateMachine(FiniteStateMachine):
    """Alarm shelving state machine with timed and one-shot shelving."""

    def __init__(
        self,
        server: Server | None = None,
        parent: Node | None = None,
        idx: int | None = None,
        name: str | None = None,
    ) -> None:
        super().__init__(server, parent, idx, name)
        if name is None:
            self._name = "ShelvedStateMachine"
        self._state_machine_type = ua.NodeId(2929, 0)
        self._states_by_name: dict[str, State] = {}
        self._shelve_task: asyncio.Task[Any] | None = None
        self._unshelve_time_node: Node | None = None

    async def install(self, optionals: bool = False) -> None:
        await super().install(optionals)
        try:
            self._unshelve_time_node = await self._state_machine_node.get_child_from_string("0:UnshelveTime")
        except ua.UaStatusCodeError:
            self._unshelve_time_node = await self._state_machine_node.add_property(
                0,
                "UnshelveTime",
                0.0,
                ua.VariantType.Double,
            )
        await self._initialize_states()
        await self.change_state(self._states_by_name["Unshelved"])
        transition_map = StateTransitionMap()
        for from_name, to_name in (
            ("Unshelved", "TimedShelved"),
            ("Unshelved", "OneShotShelved"),
            ("TimedShelved", "Unshelved"),
            ("TimedShelved", "OneShotShelved"),
            ("OneShotShelved", "Unshelved"),
            ("OneShotShelved", "TimedShelved"),
        ):
            transition_map.allow_transition(
                self._states_by_name[from_name],
                self._states_by_name[to_name],
            )
        self.transition_map = transition_map
        for name, number, source, destination in (
            ("UnshelvedToTimedShelved", 12, "Unshelved", "TimedShelved"),
            ("TimedShelvedToUnshelved", 21, "TimedShelved", "Unshelved"),
            ("TimedShelvedToOneShotShelved", 23, "TimedShelved", "OneShotShelved"),
            ("UnshelvedToOneShotShelved", 13, "Unshelved", "OneShotShelved"),
            ("OneShotShelvedToUnshelved", 31, "OneShotShelved", "Unshelved"),
            ("OneShotShelvedToTimedShelved", 32, "OneShotShelved", "TimedShelved"),
        ):
            await self._initialize_transition(
                name,
                number,
                self._states_by_name[source],
                self._states_by_name[destination],
                optionals,
            )
        for name in ("Unshelve", "OneShotShelve", "TimedShelve"):
            try:
                method = await self._state_machine_node.get_child_from_string(f"0:{name}")
            except ua.UaStatusCodeError:
                continue
            callback = getattr(self, name[0].lower() + name[1:])
            self._server.link_method(method, callback)

    async def _initialize_states(self) -> None:
        states = (
            ("Unshelved", 1, 2930),
            ("TimedShelved", 2, 2932),
            ("OneShotShelved", 3, 2933),
        )
        for name, number, standard_nodeid in states:
            state_id = ua.NodeId(standard_nodeid, 0)
            try:
                node = await self._state_machine_node.get_child_from_string(f"0:{name}")
                await (await node.get_child_from_string("0:StateNumber")).write_value(number, ua.VariantType.UInt32)
                state = State(state_id, name, number, node=node)
                self._states[state_id] = state
            except ua.UaStatusCodeError:
                state = State(state_id, name, number)
                await self.add_state(state)
            self._states_by_name[name] = state
        await self.set_available_states(
            [nodeid for state in self._states_by_name.values() if (nodeid := _state_nodeid(state)) is not None]
        )

    async def unshelve(self, parent: ua.NodeId) -> list[Any]:
        unshelved = self._states_by_name["Unshelved"]
        from_state = await self.read_current_state()
        await self.change_state(unshelved, self._get_transition(from_state, unshelved))
        self._cancel_shelve_task()
        if self._unshelve_time_node:
            await self._unshelve_time_node.write_value(0.0, ua.VariantType.Double)
        return []

    async def oneShotShelve(self, parent: ua.NodeId) -> list[Any]:
        one_shot = self._states_by_name["OneShotShelved"]
        from_state = await self.read_current_state()
        await self.change_state(one_shot, self._get_transition(from_state, one_shot))
        self._cancel_shelve_task()
        if self._unshelve_time_node:
            await self._unshelve_time_node.write_value(0.0, ua.VariantType.Double)
        return []

    async def timedShelve(self, parent: ua.NodeId, *args: Any) -> list[Any]:
        duration_ms = None
        if args:
            duration_ms = args[0].Value if isinstance(args[0], ua.Variant) else args[0]
        timed_shelved = self._states_by_name["TimedShelved"]
        from_state = await self.read_current_state()
        await self.change_state(timed_shelved, self._get_transition(from_state, timed_shelved))
        self._cancel_shelve_task()
        if duration_ms is not None:
            duration_ms = max(0.0, float(duration_ms))
            if self._unshelve_time_node:
                await self._unshelve_time_node.write_value(duration_ms, ua.VariantType.Double)
            self._shelve_task = asyncio.create_task(self._unshelve_after(duration_ms / 1000))
        return []

    async def _unshelve_after(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
        if (await self.read_current_state()).name != "TimedShelved":
            return
        if self._unshelve_time_node:
            await self._unshelve_time_node.write_value(0.0, ua.VariantType.Double)
        unshelved = self._states_by_name["Unshelved"]
        from_state = await self.read_current_state()
        await self.change_state(unshelved, self._get_transition(from_state, unshelved))

    def _cancel_shelve_task(self) -> None:
        if self._shelve_task is not None:
            self._shelve_task.cancel()
            self._shelve_task = None
