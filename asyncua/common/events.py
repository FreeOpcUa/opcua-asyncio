import copy
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from typing import TYPE_CHECKING, Any

import asyncua
from asyncua import ua

from ..ua.uaerrors import UaError
from .ua_utils import get_node_subtypes, is_subtype

if TYPE_CHECKING:
    from asyncua.common.node import Node


_BROWSE_MASK = (
    ua.BrowseResultMask.NodeClass
    | ua.BrowseResultMask.ReferenceTypeId
    | ua.BrowseResultMask.BrowseName
    | ua.BrowseResultMask.TypeDefinition
)


class Event:
    """
    OPC UA Event object.
    This is class in inherited by the common event objects such as BaseEvent,
    other auto standard events and custom events
    Events are used to trigger events on server side and are
    sent to clients for every events from server

    Developer Warning:
    On server side the data type of attributes should be known, thus
    add properties using the add_property method!!!
    """

    def __init__(self, emitting_node: ua.NodeId | int = ua.ObjectIds.Server) -> None:
        self.server_handle: int | None = None
        self.select_clauses: list[ua.SimpleAttributeOperand] | None = None
        self.event_fields: list[ua.Variant] | None = None
        self.data_types: dict[str, ua.VariantType] = {}
        self.emitting_node: ua.NodeId
        if isinstance(emitting_node, ua.NodeId):
            self.emitting_node = emitting_node
        else:
            self.emitting_node = ua.NodeId.numeric(emitting_node)
        # save current attributes
        self.internal_properties: list[str] = [*self.__dict__.keys(), "internal_properties"]

    def __str__(self) -> str:
        return "{0}({1})".format(
            self.__class__.__name__,
            [str(k) + ":" + str(v) for k, v in self.__dict__.items() if k not in self.internal_properties],
        )

    __repr__ = __str__

    if TYPE_CHECKING:

        def __getattr__(self, name: str) -> Any: ...

        def __setattr__(self, name: str, value: Any) -> None: ...

    def add_property(self, name: str, val: Any, datatype: ua.VariantType) -> None:
        setattr(self, name, val)
        self.data_types[name] = datatype

    def add_variable(self, name: str, val: Any, datatype: ua.VariantType) -> None:
        setattr(self, name, val)
        self.data_types[name] = datatype

    def get_event_props_as_fields_dict(self) -> dict[str, ua.Variant]:
        field_vars: dict[str, ua.Variant] = {}
        for key, value in vars(self).items():
            if not key.startswith("__") and key not in self.internal_properties:
                field_vars[key] = ua.Variant(value, self.data_types[key])
        return field_vars

    @staticmethod
    def from_field_dict(fields: dict[str, ua.Variant]) -> "Event":
        ev = Event()
        for k, v in fields.items():
            ev.add_property(k, v.Value, v.VariantType)
        return ev

    def to_event_fields_using_subscription_fields(
        self, select_clauses: list[ua.SimpleAttributeOperand]
    ) -> list[ua.Variant]:
        fields: list[ua.Variant] = []
        if self.select_clauses is None or self.event_fields is None:
            return fields
        for sattr in select_clauses:
            for idx, o_sattr in enumerate(self.select_clauses):
                if sattr.BrowsePath == o_sattr.BrowsePath and sattr.AttributeId == o_sattr.AttributeId:
                    fields.append(self.event_fields[idx])
                    break
        return fields

    def to_event_fields(self, select_clauses: list[ua.SimpleAttributeOperand]) -> list[ua.Variant]:
        fields: list[ua.Variant] = []
        for sattr in select_clauses:
            if len(sattr.BrowsePath) == 0:
                name = ua.AttributeIds(sattr.AttributeId).name
            else:
                name = self.browse_path_to_attribute_name(sattr.BrowsePath)
            try:
                val = getattr(self, name)
            except AttributeError:
                field = ua.Variant(None)
            else:
                if val is None:
                    field = ua.Variant(None)
                else:
                    field = ua.Variant(copy.deepcopy(val), self.data_types[name])
            fields.append(field)
        return fields

    @staticmethod
    def from_event_fields(select_clauses: list[ua.SimpleAttributeOperand], fields: list[ua.Variant]) -> "Event":
        """
        Build an event from the fields of a notification. A standard event type gives an instance of its
        class in `event_objects`, where the fields that were not selected are None; other types give an Event.
        """
        names = [Event.select_clause_name(sattr) for sattr in select_clauses]
        ev = _empty_event(_event_type_field(names, fields))
        ev.select_clauses = select_clauses
        ev.event_fields = fields
        for name, field in zip(names, fields, strict=True):
            ev.add_property(name, field.Value, field.VariantType)
        return ev

    @staticmethod
    def select_clause_name(sattr: ua.SimpleAttributeOperand) -> str:
        if not sattr.BrowsePath:
            return ua.AttributeIds(sattr.AttributeId).name
        return Event.browse_path_to_attribute_name(sattr.BrowsePath)

    @staticmethod
    def browse_path_to_attribute_name(browsePath: list[ua.QualifiedName]) -> str:
        name = browsePath[0].Name
        iter_paths = iter(browsePath)
        next(iter_paths)
        for path in iter_paths:
            name += "/" + path.Name
        return name


def _event_type_field(names: list[str], fields: list[ua.Variant]) -> ua.NodeId | None:
    if "EventType" not in names:
        return None
    value = fields[names.index("EventType")].Value
    return value if isinstance(value, ua.NodeId) else None


def _empty_event(evtype: ua.NodeId | None) -> Event:
    if evtype is None or evtype.NamespaceIndex != 0 or not isinstance(evtype.Identifier, int):
        return Event()
    event_class = asyncua.common.event_objects.IMPLEMENTED_EVENTS.get(evtype.Identifier)
    if event_class is None:
        return Event()
    ev = event_class()
    for name in ev.data_types:
        ev.add_property(name, None, ua.VariantType.Null)
    return ev


async def get_filter_from_event_type(
    eventtypes: Sequence["Node"], where_clause_generation: bool = True
) -> ua.EventFilter:
    """
    Build an event filter selecting every field of the event types and their supertypes,
    including the children of their variables and objects, recursively.
    """
    return await _event_filter(await select_clauses_from_evtype(eventtypes), eventtypes, where_clause_generation)


async def get_default_filter_from_event_type(
    eventtypes: Sequence["Node"], where_clause_generation: bool = True
) -> ua.EventFilter:
    """
    Build an event filter selecting the variables that the event types and their supertypes declare,
    plus the Id of those that are state or transition variables. Optional properties are left out,
    except those of BaseEventType, so that a standard alarm type needs at most 64 select clauses.
    """
    clauses = await default_select_clauses_from_evtype(eventtypes)
    return await _event_filter(clauses, eventtypes, where_clause_generation)


async def _event_filter(
    select_clauses: list[ua.SimpleAttributeOperand], eventtypes: Sequence["Node"], where_clause_generation: bool
) -> ua.EventFilter:
    evfilter = ua.EventFilter()
    evfilter.SelectClauses = select_clauses
    if where_clause_generation:
        evfilter.WhereClause = await where_clause_from_evtype(eventtypes)
    return evfilter


async def _append_new_attribute_to_select_clauses(
    select_clauses: list[ua.SimpleAttributeOperand],
    already_selected: dict[str, str],
    browse_path: list[ua.QualifiedName],
    type_definition_id: ua.NodeId,
) -> None:
    string_path = "/".join(map(str, browse_path))
    if string_path not in already_selected:
        already_selected[string_path] = string_path
        op = ua.SimpleAttributeOperand()
        op.AttributeId = ua.AttributeIds.Value
        op.BrowsePath = browse_path
        op.TypeDefinitionId = type_definition_id
        select_clauses.append(op)


async def _select_clause_from_childs(
    child: "Node",
    refs: list[ua.ReferenceDescription],
    select_clauses: list[ua.SimpleAttributeOperand],
    already_selected: dict[str, str],
    browse_path: list[ua.QualifiedName],
    type_definition_id: ua.NodeId,
) -> None:
    for ref in refs:
        if ref.NodeClass == ua.NodeClass.Variable:
            if ref.ReferenceTypeId == ua.ObjectIds.HasProperty:
                await _append_new_attribute_to_select_clauses(
                    select_clauses, already_selected, [*browse_path, ref.BrowseName], type_definition_id
                )
            else:
                await _append_new_attribute_to_select_clauses(
                    select_clauses, already_selected, [*browse_path, ref.BrowseName], type_definition_id
                )
                var = child.new_node(child.session, ref.NodeId)
                refs = await var.get_references(
                    ua.NodeIds.Aggregates,
                    ua.BrowseDirection.Forward,
                    ua.NodeClass.Object | ua.NodeClass.Variable,
                    True,
                    _BROWSE_MASK,
                )
                await _select_clause_from_childs(
                    var, refs, select_clauses, already_selected, [*browse_path, ref.BrowseName], type_definition_id
                )
        elif ref.NodeClass == ua.NodeClass.Object:
            obj = child.new_node(child.session, ref.NodeId)
            refs = await obj.get_references(
                ua.NodeIds.Aggregates,
                ua.BrowseDirection.Forward,
                ua.NodeClass.Object | ua.NodeClass.Variable,
                True,
                _BROWSE_MASK,
            )
            await _select_clause_from_childs(
                obj, refs, select_clauses, already_selected, [*browse_path, ref.BrowseName], type_definition_id
            )


async def _event_type_nodes_up_to_base(evtype: "Node") -> list["Node"]:
    """Return EventTypes from BaseEventType to evtype (introducing types first)."""
    nodes: list["Node"] = []
    curr_node = evtype
    while True:
        nodes.append(curr_node)
        if curr_node.nodeid == ua.NodeIds.BaseEventType:
            break
        parents = await curr_node.get_referenced_nodes(refs=ua.NodeIds.HasSubtype, direction=ua.BrowseDirection.Inverse)
        if len(parents) != 1:
            return []
        curr_node = parents[0]
    nodes.reverse()
    return nodes


async def select_clauses_from_evtype(evtypes: Sequence["Node"]) -> list[ua.SimpleAttributeOperand]:
    return await _select_clauses(evtypes, _select_all_fields)


async def default_select_clauses_from_evtype(evtypes: Sequence["Node"]) -> list[ua.SimpleAttributeOperand]:
    if not evtypes:
        return []
    id_types = await _types_with_id(evtypes[0])

    async def select_fields(
        type_node: "Node", clauses: list[ua.SimpleAttributeOperand], selected: dict[str, str]
    ) -> None:
        await _select_direct_variables(type_node, clauses, selected, id_types)

    return await _select_clauses(evtypes, select_fields)


async def _select_clauses(
    evtypes: Sequence["Node"],
    select_fields: Callable[["Node", list[ua.SimpleAttributeOperand], dict[str, str]], Awaitable[None]],
) -> list[ua.SimpleAttributeOperand]:
    select_clauses: list[ua.SimpleAttributeOperand] = []
    already_selected: dict[str, str] = {}
    add_condition_id = False
    for evtype in evtypes:
        if not add_condition_id and await is_subtype(evtype, ua.NodeIds.ConditionType):
            add_condition_id = True
        for type_node in await _event_type_nodes_up_to_base(evtype):
            await select_fields(type_node, select_clauses, already_selected)
    if add_condition_id:
        op = ua.SimpleAttributeOperand()
        op.AttributeId = ua.AttributeIds.NodeId
        op.TypeDefinitionId = ua.NodeIds.ConditionType
        select_clauses.append(op)
    return select_clauses


async def _aggregated_children(node: "Node") -> list[ua.ReferenceDescription]:
    return await node.get_references(
        ua.NodeIds.Aggregates,
        ua.BrowseDirection.Forward,
        ua.NodeClass.Object | ua.NodeClass.Variable,
        True,
        _BROWSE_MASK,
    )


async def _select_all_fields(
    type_node: "Node", select_clauses: list[ua.SimpleAttributeOperand], already_selected: dict[str, str]
) -> None:
    refs = await _aggregated_children(type_node)
    await _select_clause_from_childs(type_node, refs, select_clauses, already_selected, [], type_node.nodeid)


async def _select_direct_variables(
    type_node: "Node",
    select_clauses: list[ua.SimpleAttributeOperand],
    already_selected: dict[str, str],
    id_types: set[ua.NodeId],
) -> None:
    variables = [ref for ref in await _aggregated_children(type_node) if ref.NodeClass == ua.NodeClass.Variable]
    optional_properties = await _optional_properties(type_node, variables)
    for ref in variables:
        if _plain_nodeid(ref.NodeId) in optional_properties:
            continue
        path = [ref.BrowseName]
        await _append_new_attribute_to_select_clauses(select_clauses, already_selected, path, type_node.nodeid)
        if _plain_nodeid(ref.TypeDefinition) in id_types:
            id_path = [*path, ua.QualifiedName("Id")]
            await _append_new_attribute_to_select_clauses(select_clauses, already_selected, id_path, type_node.nodeid)


async def _optional_properties(type_node: "Node", refs: list[ua.ReferenceDescription]) -> set[ua.NodeId]:
    if type_node.nodeid == ua.NodeIds.BaseEventType:
        return set()
    properties = [_plain_nodeid(ref.NodeId) for ref in refs if ref.ReferenceTypeId == ua.NodeIds.HasProperty]
    if not properties:
        return set()
    params = ua.BrowseParameters()
    params.NodesToBrowse = [_modelling_rule_browse(nodeid) for nodeid in properties]
    results = await type_node.session.browse(params)
    return {
        nodeid
        for nodeid, result in zip(properties, results, strict=True)
        if any(ref.NodeId == ua.NodeIds.ModellingRule_Optional for ref in result.References)
    }


def _modelling_rule_browse(nodeid: ua.NodeId) -> ua.BrowseDescription:
    return ua.BrowseDescription(
        NodeId=nodeid,
        BrowseDirection=ua.BrowseDirection.Forward,
        ReferenceTypeId=ua.NodeIds.HasModellingRule,
        IncludeSubtypes=False,
        ResultMask=ua.BrowseResultMask.None_,
    )


async def _types_with_id(node: "Node") -> set[ua.NodeId]:
    roots = (ua.NodeIds.StateVariableType, ua.NodeIds.TransitionVariableType)
    return {subtype.nodeid for root in roots for subtype in await get_node_subtypes(node.new_node(node.session, root))}


def _plain_nodeid(nodeid: ua.NodeId) -> ua.NodeId:
    return ua.NodeId(nodeid.Identifier, nodeid.NamespaceIndex, nodeid.NodeIdType)


async def where_clause_from_evtype(evtypes: Sequence["Node"]) -> ua.ContentFilter:
    cf = ua.ContentFilter()
    el = ua.ContentFilterElement()

    op = ua.SimpleAttributeOperand()
    op.BrowsePath.append(ua.QualifiedName("EventType", 0))
    op.AttributeId = ua.AttributeIds.Value
    op.TypeDefinitionId = ua.NodeIds.BaseEventType
    el.FilterOperands.append(op)

    subtypes: list[ua.NodeId] = []
    for evtype in evtypes:
        for st in await get_node_subtypes(evtype):
            subtypes.append(st.nodeid)
    subtypes = list(set(subtypes))
    for subtypeid in subtypes:
        el.FilterOperands.append(ua.LiteralOperand(Value=ua.Variant(subtypeid, ua.VariantType.NodeId)))
    el.FilterOperator = ua.FilterOperator.InList
    cf.Elements.append(el)
    return cf


async def select_event_attributes_from_type_node(
    node: "Node",
    attributeSelector: Callable[["Node"], Coroutine[Any, Any, list["Node"]]],
) -> list["Node"] | None:
    attributes: list["Node"] = []
    curr_node = node
    while True:
        attributes.extend(await attributeSelector(curr_node))
        if curr_node.nodeid == ua.NodeIds.BaseEventType:
            break
        parents = await curr_node.get_referenced_nodes(refs=ua.NodeIds.HasSubtype, direction=ua.BrowseDirection.Inverse)
        if len(parents) != 1:
            return None
        curr_node = parents[0]
    return attributes


async def get_event_properties_from_type_node(node: "Node") -> list["Node"] | None:
    return await select_event_attributes_from_type_node(node, lambda n: n.get_properties())


async def get_event_variables_from_type_node(node: "Node") -> list["Node"] | None:
    return await select_event_attributes_from_type_node(node, lambda n: n.get_variables())


async def get_event_objects_from_type_node(node: "Node") -> list["Node"] | None:
    return await select_event_attributes_from_type_node(
        node, lambda n: n.get_children(refs=ua.NodeIds.HasComponent, nodeclassmask=ua.NodeClass.Object)
    )


async def get_event_obj_from_type_node(node: "Node") -> Event:
    if node.nodeid.NamespaceIndex == 0:
        if node.nodeid.Identifier in asyncua.common.event_objects.IMPLEMENTED_EVENTS:
            return asyncua.common.event_objects.IMPLEMENTED_EVENTS[node.nodeid.Identifier]()  # type: ignore[index]

    parent_nodeid, parent_eventtype = await _find_parent_eventtype(node)

    class CustomEvent(parent_eventtype):  # type: ignore[valid-type, misc]
        def __init__(self) -> None:
            parent_eventtype.__init__(self)
            self.EventType = node.nodeid

        async def _add_new_property(self, property: "Node", parent_variable: "Node | None") -> None:
            name = (await property.read_browse_name()).Name
            if parent_variable:
                parent_name = (await parent_variable.read_browse_name()).Name
                name = f"{parent_name}/{name}"
            val = await property.read_data_value()
            if val.Value is not None:
                self.add_property(name, val.Value.Value, val.Value.VariantType)

        async def _add_new_variable(self, variable: "Node") -> None:
            name = (await variable.read_browse_name()).Name
            val = await variable.read_data_value()
            if val.Value is not None:
                self.add_variable(name, val.Value.Value, await variable.read_data_type_as_variant_type())

        async def init(self) -> None:
            curr_node = node
            while curr_node.nodeid != parent_nodeid:
                for prop in await curr_node.get_properties():
                    await self._add_new_property(prop, None)
                for var in await curr_node.get_variables():
                    await self._add_new_variable(var)
                    for prop in await var.get_properties():
                        await self._add_new_property(prop, var)
                parents = await curr_node.get_referenced_nodes(
                    refs=ua.NodeIds.HasSubtype, direction=ua.BrowseDirection.Inverse
                )
                if len(parents) != 1:
                    raise UaError("Parent of event type could not be found")
                curr_node = parents[0]

            self._freeze = True

    ce = CustomEvent()
    await ce.init()
    return ce


async def _find_parent_eventtype(node: "Node") -> tuple[ua.NodeId, type[Event]]:
    """ """
    parents = await node.get_referenced_nodes(refs=ua.NodeIds.HasSubtype, direction=ua.BrowseDirection.Inverse)
    if len(parents) != 1:
        raise UaError("Parent of event type could not be found")
    if parents[0].nodeid.NamespaceIndex == 0:
        if parents[0].nodeid.Identifier in asyncua.common.event_objects.IMPLEMENTED_EVENTS:
            return parents[0].nodeid, asyncua.common.event_objects.IMPLEMENTED_EVENTS[parents[0].nodeid.Identifier]  # type: ignore[index]
    return await _find_parent_eventtype(parents[0])
