from __future__ import annotations

import asyncio
import collections.abc
import dataclasses
import inspect
import logging
import math
import pickle
import shelve
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Generator, Iterator


from asyncua import ua
from asyncua.crypto.permission_rules import User, UserRole
from asyncua.server.index_range import IndexRangeError, read_index_range, write_index_range
from asyncua.ua.ua_binary import test_bit

_logger = logging.getLogger(__name__)

_NULL_NODEID = ua.NodeId(ua.ObjectIds.Null)
_HAS_SUBTYPE = ua.NodeId(ua.ObjectIds.HasSubtype)
_HAS_PROPERTY = ua.NodeId(ua.ObjectIds.HasProperty)
_HAS_TYPE_DEFINITION = ua.NodeId(ua.ObjectIds.HasTypeDefinition)
_INDEXED_REFERENCES_MIN = 32

_SIGNED_VARIANT_TYPES = frozenset(
    {ua.VariantType.SByte, ua.VariantType.Int16, ua.VariantType.Int32, ua.VariantType.Int64}
)
_UNSIGNED_VARIANT_TYPES = frozenset(
    {ua.VariantType.Byte, ua.VariantType.UInt16, ua.VariantType.UInt32, ua.VariantType.UInt64}
)
_NUMERIC_VARIANT_TYPES = _SIGNED_VARIANT_TYPES | _UNSIGNED_VARIANT_TYPES | {ua.VariantType.Float, ua.VariantType.Double}
_FLOAT_VARIANT_TYPES = frozenset({ua.VariantType.Float, ua.VariantType.Double})
_FLOAT32_MAX = 3.4028234663852886e38
_GUESSED_VARIANT_TYPES = frozenset({ua.VariantType.Int64, ua.VariantType.Double})
_INTEGER_BITS = {
    ua.VariantType.SByte: 8,
    ua.VariantType.Byte: 8,
    ua.VariantType.Int16: 16,
    ua.VariantType.UInt16: 16,
    ua.VariantType.Int32: 32,
    ua.VariantType.UInt32: 32,
    ua.VariantType.Int64: 64,
    ua.VariantType.UInt64: 64,
}
_ABSTRACT_DATA_TYPE_VARIANT_TYPES: dict[ua.NodeId, frozenset[ua.VariantType]] = {
    ua.NodeId(ua.ObjectIds.BaseDataType): frozenset(ua.VariantType),
    ua.NodeId(ua.ObjectIds.Number): _NUMERIC_VARIANT_TYPES,
    ua.NodeId(ua.ObjectIds.Integer): _SIGNED_VARIANT_TYPES,
    ua.NodeId(ua.ObjectIds.UInteger): _UNSIGNED_VARIANT_TYPES,
}

_NODE_ATTRIBUTE_TABLE = tuple(
    (name, int(ua.NodeAttributesMask[name]), ua.AttributeIds[name], vtype, is_array)
    for name, vtype, is_array in (
        ("AccessLevel", ua.VariantType.Byte, False),
        ("ArrayDimensions", ua.VariantType.UInt32, True),
        ("BrowseName", ua.VariantType.QualifiedName, False),
        ("ContainsNoLoops", ua.VariantType.Boolean, False),
        ("DataType", ua.VariantType.NodeId, False),
        ("Description", ua.VariantType.LocalizedText, False),
        ("DisplayName", ua.VariantType.LocalizedText, False),
        ("EventNotifier", ua.VariantType.Byte, False),
        ("Executable", ua.VariantType.Boolean, False),
        ("Historizing", ua.VariantType.Boolean, False),
        ("InverseName", ua.VariantType.LocalizedText, False),
        ("IsAbstract", ua.VariantType.Boolean, False),
        ("MinimumSamplingInterval", ua.VariantType.Double, False),
        ("NodeClass", ua.VariantType.Int32, False),
        ("NodeId", ua.VariantType.NodeId, False),
        ("Symmetric", ua.VariantType.Boolean, False),
        ("UserAccessLevel", ua.VariantType.Byte, False),
        ("UserExecutable", ua.VariantType.Boolean, False),
        ("ValueRank", ua.VariantType.Int32, False),
        ("WriteMask", ua.VariantType.UInt32, False),
        ("UserWriteMask", ua.VariantType.UInt32, False),
        ("DataTypeDefinition", ua.VariantType.ExtensionObject, False),
        ("Value", ua.VariantType.Variant, False),
    )
)

_MANDATORY_ATTRIBUTE_DEFAULTS: dict[int, dict[str, Any]] = {
    ua.NodeClass.Object: {"EventNotifier": 0},
    ua.NodeClass.Variable: {
        "Value": ua.Variant(),
        "DataType": ua.NodeId(ua.ObjectIds.BaseDataType),
        "ValueRank": ua.ValueRank.Any,
        "AccessLevel": ua.AccessLevel.CurrentRead.mask,
        "UserAccessLevel": ua.AccessLevel.CurrentRead.mask,
        "Historizing": False,
    },
    ua.NodeClass.Method: {"Executable": False, "UserExecutable": False},
    ua.NodeClass.ObjectType: {"IsAbstract": False},
    ua.NodeClass.VariableType: {
        "DataType": ua.NodeId(ua.ObjectIds.BaseDataType),
        "ValueRank": ua.ValueRank.Any,
        "IsAbstract": False,
    },
    ua.NodeClass.ReferenceType: {"IsAbstract": False, "Symmetric": False},
    ua.NodeClass.DataType: {"IsAbstract": False},
    ua.NodeClass.View: {"ContainsNoLoops": False, "EventNotifier": 0},
}


class AttributeValue:
    """
    The class holds the value(s) of an attribute and callbacks.
    """

    __slots__ = ("_datachange_callbacks", "value", "value_callback", "value_setter")

    def __init__(self, value: ua.DataValue) -> None:
        self.value: "ua.DataValue | None" = value
        self.value_callback: "Callable[[ua.NodeId, ua.AttributeIds], ua.DataValue] | None" = None
        self.value_setter: "Callable[[NodeData, ua.AttributeIds, ua.DataValue], None] | None" = None
        self._datachange_callbacks: dict[int, "Callable[..., Any]"] | None = None

    @property
    def datachange_callbacks(self) -> dict[int, "Callable[..., Any]"]:
        if self._datachange_callbacks is None:
            self._datachange_callbacks = {}
        return self._datachange_callbacks

    @datachange_callbacks.setter
    def datachange_callbacks(self, callbacks: dict[int, "Callable[..., Any]"]) -> None:
        self._datachange_callbacks = callbacks

    def __getstate__(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "value_callback": self.value_callback,
            "value_setter": self.value_setter,
            "datachange_callbacks": self._datachange_callbacks or {},
        }

    def __setstate__(self, state: dict[str, Any]) -> None:
        self.value = state["value"]
        self.value_callback = state["value_callback"]
        self.value_setter = state["value_setter"]
        self._datachange_callbacks = state["datachange_callbacks"] or None

    def __str__(self) -> str:
        return f"AttributeValue({self.value})" if not self.value_callback else f"AttributeValue({self.value_callback})"

    __repr__ = __str__


class _ReferenceIndex:
    """
    Lookup tables over the references of one node.
    """

    __slots__ = ("by_target", "property_names")

    def __init__(self, references: list[ua.ReferenceDescription]) -> None:
        self.by_target: dict[tuple[ua.NodeId, ua.NodeId], ua.ReferenceDescription] = {}
        self.property_names: set[str | None] = set()
        for ref in references:
            self.add(ref)

    def add(self, ref: ua.ReferenceDescription) -> None:
        self.by_target.setdefault((ref.ReferenceTypeId, ref.NodeId), ref)
        if ref.ReferenceTypeId == _HAS_PROPERTY:
            self.property_names.add(ref.BrowseName.Name)


class NodeData:
    """
    The class is internal to asyncua and holds all the information about a Node.
    """

    _reference_index: _ReferenceIndex | None = None

    def __init__(self, nodeid: ua.NodeId) -> None:
        self.nodeid: "ua.NodeId" = nodeid
        self.attributes: "dict[int, AttributeValue]" = {}
        self.references: "list[ua.ReferenceDescription]" = []
        self.call: "Callable[..., Any] | None" = None

    def __getstate__(self) -> dict[str, Any]:
        state = self.__dict__.copy()
        state.pop("_reference_index", None)
        return state

    def _indexed_references(self) -> _ReferenceIndex | None:
        """
        Return the index of the references, or None when the node has too few to be worth one.
        """
        if len(self.references) < _INDEXED_REFERENCES_MIN:
            return None
        if self._reference_index is None:
            self._reference_index = _ReferenceIndex(self.references)
        return self._reference_index

    def _forget_reference_index(self) -> None:
        self._reference_index = None

    def _find_reference(self, reftype: ua.NodeId, target: ua.NodeId) -> ua.ReferenceDescription | None:
        index = self._indexed_references()
        if index is not None:
            return index.by_target.get((reftype, target))
        for ref in self.references:
            if ref.ReferenceTypeId == reftype and ref.NodeId == target:
                return ref
        return None

    def _has_property_named(self, name: str | None) -> bool:
        index = self._indexed_references()
        if index is not None:
            return name in index.property_names
        for ref in self.references:
            if ref.ReferenceTypeId == _HAS_PROPERTY and ref.BrowseName.Name == name:
                return True
        return False

    def _append_reference(self, ref: ua.ReferenceDescription) -> None:
        if self._reference_index is not None:
            self._reference_index.add(ref)
        self.references.append(ref)

    def __str__(self) -> str:
        return f"NodeData(id:{self.nodeid}, attrs:{self.attributes}, refs:{self.references})"

    __repr__ = __str__


class AttributeService:
    """
    This class implements the attribute service set defined in the opc ua standard.
    https://reference.opcfoundation.org/v104/Core/docs/Part4/5.10.1/
    """

    def __init__(self, aspace: AddressSpace) -> None:
        self.logger = logging.getLogger(__name__)
        self._aspace: AddressSpace = aspace
        self._authenticated_read_nodes: set[ua.NodeId] = set()

    def require_authenticated_reads(self, nodeids: collections.abc.Iterable[ua.NodeId]) -> None:
        """
        Restrict reads of these nodes to non-anonymous users; anonymous reads get
        BadUserAccessDenied. Used for security-related diagnostics (Part 5 12.12).
        """
        self._authenticated_read_nodes.update(nodeids)

    def read(self, params: ua.ReadParameters, user: User = User(role=UserRole.Admin)) -> list[ua.DataValue]:
        # self.logger.debug("read %s", params)
        wants_server_timestamp = params.TimestampsToReturn in (ua.TimestampsToReturn.Server, ua.TimestampsToReturn.Both)
        res: list[ua.DataValue] = []
        for readvalue in params.NodesToRead:
            denial = self.read_denial(readvalue, user)
            if denial is not None:
                res.append(ua.DataValue(StatusCode=ua.StatusCode(denial)))
                continue
            value = self._aspace.read_attribute_value(readvalue.NodeId, readvalue.AttributeId)
            if readvalue.IndexRange:
                value = read_index_range(value, readvalue.IndexRange)
            if wants_server_timestamp and value.Value is not None and value.ServerTimestamp is None:
                value = dataclasses.replace(value, ServerTimestamp=datetime.now(UTC))
            res.append(value)
        return res

    async def write(self, params: ua.WriteParameters, user: User = User(role=UserRole.Admin)) -> list[ua.StatusCode]:
        # self.logger.debug("write %s as user %s", params, user)
        res: list[ua.StatusCode] = []
        for writevalue in params.NodesToWrite:
            if user.role != UserRole.Admin:
                denial = self._write_denial(writevalue)
                if denial is not None:
                    res.append(ua.StatusCode(denial))
                    continue
            dv = writevalue.Value
            if writevalue.IndexRange:
                current = self._aspace.read_attribute_value(writevalue.NodeId, writevalue.AttributeId)
                if current.StatusCode is not None and current.StatusCode.is_bad():
                    res.append(current.StatusCode)
                    continue
                try:
                    dv = write_index_range(current, dv, writevalue.IndexRange)
                except IndexRangeError as error:
                    res.append(ua.StatusCode(error.code))
                    continue
            if self._is_value_rank_mismatch(writevalue, dv):
                res.append(ua.StatusCode(ua.StatusCodes.BadTypeMismatch))
                continue
            if writevalue.AttributeId == ua.AttributeIds.Value and self._aspace.force_server_timestamp:
                dv = dataclasses.replace(dv, ServerTimestamp=datetime.now(UTC), ServerPicoseconds=None)
            res.append(await self._aspace.write_attribute_value(writevalue.NodeId, writevalue.AttributeId, dv))
        return res

    def _is_value_rank_mismatch(self, writevalue: ua.WriteValue, dv: ua.DataValue) -> bool:
        if writevalue.AttributeId != ua.AttributeIds.Value or not self._aspace.enforce_value_rank:
            return False
        if dv.StatusCode is not None and dv.StatusCode.is_bad():
            return False
        return not self._aspace.has_expected_value_rank(writevalue.NodeId, dv)

    def read_denial(self, readvalue: ua.ReadValueId, user: User) -> int | None:
        if user.role == UserRole.Admin:
            return None
        if user.role == UserRole.Anonymous and readvalue.NodeId in self._authenticated_read_nodes:
            return ua.StatusCodes.BadUserAccessDenied
        return self._read_denial(readvalue)

    def _read_denial(self, readvalue: ua.ReadValueId) -> int | None:
        if readvalue.AttributeId != ua.AttributeIds.Value or not self._is_variable(readvalue.NodeId):
            return None
        if not self._allows(readvalue.NodeId, ua.AttributeIds.AccessLevel, ua.AccessLevel.CurrentRead):
            return ua.StatusCodes.BadNotReadable
        if not self._allows(readvalue.NodeId, ua.AttributeIds.UserAccessLevel, ua.AccessLevel.CurrentRead):
            return ua.StatusCodes.BadUserAccessDenied
        return None

    def _is_variable(self, nodeid: ua.NodeId) -> bool:
        node_class = self._aspace.read_attribute_value(nodeid, ua.AttributeIds.NodeClass)
        return node_class.Value is not None and node_class.Value.Value == ua.NodeClass.Variable

    def _write_denial(self, writevalue: ua.WriteValue) -> int | None:
        if writevalue.NodeId not in self._aspace:
            return ua.StatusCodes.BadNodeIdUnknown
        if writevalue.AttributeId != ua.AttributeIds.Value:
            return ua.StatusCodes.BadUserAccessDenied
        if not self._allows(writevalue.NodeId, ua.AttributeIds.AccessLevel, ua.AccessLevel.CurrentWrite):
            return ua.StatusCodes.BadNotWritable
        if not self._allows(writevalue.NodeId, ua.AttributeIds.UserAccessLevel, ua.AccessLevel.CurrentWrite):
            return ua.StatusCodes.BadUserAccessDenied
        return None

    def _allows(self, nodeid: ua.NodeId, access_level_attribute: ua.AttributeIds, access: ua.AccessLevel) -> bool:
        level = self._aspace.read_attribute_value(nodeid, access_level_attribute)
        if level.Value is None or level.StatusCode is None or not level.StatusCode.is_good():
            return False
        return bool(test_bit(level.Value.Value, access))


class ViewService:
    """
    This class implements the view service set defined in the opc ua standard.
    https://reference.opcfoundation.org/v104/Core/docs/Part4/5.8.1/
    """

    def __init__(self, aspace: AddressSpace) -> None:
        self.logger = logging.getLogger(__name__)
        self._aspace: AddressSpace = aspace

    def browse(self, params: ua.BrowseParameters) -> list[ua.BrowseResult]:
        # self.logger.debug("browse %s", params)
        res: list[ua.BrowseResult] = []
        for desc in params.NodesToBrowse:
            res.append(self._browse(desc))
        return res

    def _browse(self, desc: ua.BrowseDescription) -> ua.BrowseResult:
        res = ua.BrowseResult()
        if desc.NodeId not in self._aspace:
            res.StatusCode = ua.StatusCode(ua.StatusCodes.BadNodeIdUnknown)
            return res
        node = self._aspace[desc.NodeId]
        for ref in node.references:
            if not self._is_suitable_ref(desc, ref):
                continue
            res.References.append(ref)
        return res

    def _is_suitable_ref(self, desc: ua.BrowseDescription, ref: ua.ReferenceDescription) -> bool:
        if not self._suitable_direction(desc.BrowseDirection, ref.IsForward):
            # self.logger.debug("%s is not suitable due to direction", ref)
            return False
        if not self._suitable_reftype(desc.ReferenceTypeId, ref.ReferenceTypeId, desc.IncludeSubtypes):
            # self.logger.debug("%s is not suitable due to type", ref)
            return False
        if desc.NodeClassMask and ((desc.NodeClassMask & ref.NodeClass) == 0):
            # self.logger.debug("%s is not suitable due to class", ref)
            return False
        # self.logger.debug("%s is a suitable ref for desc %s", ref, desc)
        return True

    def _suitable_reftype(self, ref1: ua.NodeId, ref2: ua.NodeId, subtypes: bool) -> bool:
        if ref1 == _NULL_NODEID:
            # If ReferenceTypeId is not specified in the BrowseDescription,
            # all References are returned and includeSubtypes is ignored.
            return True
        if ref1 == ref2:
            return True
        if subtypes and ref2 in self._aspace._reference_subtypes_of(ref1):
            return True
        return False

    def _suitable_direction(self, direction: ua.BrowseDirection, isforward: bool) -> bool:
        if direction == ua.BrowseDirection.Both:
            return True
        if direction == ua.BrowseDirection.Forward and isforward:
            return True
        if direction == ua.BrowseDirection.Inverse and not isforward:
            return True
        return False

    def translate_browsepaths_to_nodeids(self, browsepaths: list[ua.BrowsePath]) -> list[ua.BrowsePathResult]:
        # self.logger.debug("translate browsepath: %s", browsepaths)
        results: list[ua.BrowsePathResult] = []
        for path in browsepaths:
            results.append(self._translate_browsepath_to_nodeid(path))
        return results

    def _translate_browsepath_to_nodeid(self, path: ua.BrowsePath) -> ua.BrowsePathResult:
        # self.logger.debug("looking at path: %s", path)
        res = ua.BrowsePathResult()
        if not path.RelativePath.Elements:
            # OPC UA Part 4, 5.8.4: BadNothingToDo when relativePath is empty
            res.StatusCode = ua.StatusCode(ua.StatusCodes.BadNothingToDo)
            return res
        if any(not element.TargetName or not element.TargetName.Name for element in path.RelativePath.Elements):
            res.StatusCode = ua.StatusCode(ua.StatusCodes.BadBrowseNameInvalid)
            return res
        if path.StartingNode not in self._aspace:
            res.StatusCode = ua.StatusCode(ua.StatusCodes.BadNodeIdInvalid)
            return res
        target_nodeids = self._navigate(path.StartingNode, path.RelativePath.Elements)
        if not target_nodeids:
            res.StatusCode = ua.StatusCode(ua.StatusCodes.BadNoMatch)
            return res
        for nodeid in target_nodeids:
            target = ua.BrowsePathTarget()
            target.TargetId = nodeid  # FIXME <<<< Type conflict
            target.RemainingPathIndex = ua.Index(4294967295)  # FIXME: magic number, why not Index.MAX?
            res.Targets.append(target)
        # FIXME: might need to order these one way or another
        return res

    def _navigate(self, start_nodeid: ua.NodeId, elements: list[ua.RelativePathElement]) -> list[ua.NodeId]:
        current_nodeids = [start_nodeid]
        for el in elements:
            new_currents = []
            for nodeid in current_nodeids:
                tmp_nodeids = self._find_elements_in_node(el, nodeid)
                new_currents.extend(tmp_nodeids)
            if not new_currents:
                self.logger.info("element %s was not found as child of node %s", el, current_nodeids)
                return []
            current_nodeids = new_currents
        return current_nodeids

    def _find_elements_in_node(self, el: ua.RelativePathElement, nodeid: ua.NodeId) -> list[ua.NodeId]:
        nodedata: NodeData = self._aspace[nodeid]
        nodeids: list[ua.NodeId] = []
        for ref in nodedata.references:
            if ref.BrowseName != el.TargetName:
                continue
            if ref.IsForward == el.IsInverse:
                continue
            if not self._suitable_reftype(el.ReferenceTypeId, ref.ReferenceTypeId, el.IncludeSubtypes):
                continue
            nodeids.append(ref.NodeId)
        return nodeids


class NodeManagementService:
    """
    This class implements the node management service set defined in the opc ua standard.
    https://reference.opcfoundation.org/v105/Core/docs/Part4/5.7.1/
    """

    def __init__(self, aspace: AddressSpace) -> None:
        self.logger = logging.getLogger(__name__)
        self._aspace: AddressSpace = aspace

    def add_nodes(
        self, addnodeitems: list[ua.AddNodesItem], user: User = User(role=UserRole.Admin)
    ) -> list[ua.AddNodesResult]:
        results: list[ua.AddNodesResult] = []
        for item in addnodeitems:
            results.append(self._add_node(item, user))
        return results

    def try_add_nodes(
        self, addnodeitems: list[ua.AddNodesItem], user: User = User(role=UserRole.Admin), check: bool = True
    ) -> "Generator[ua.AddNodesItem, None, None]":
        for item in addnodeitems:
            ret = self._add_node(item, user, check=check)
            if not ret.StatusCode.is_good():
                yield item

    def _add_node(self, item: ua.AddNodesItem, user: User, check: bool = True) -> ua.AddNodesResult:
        # self.logger.debug("Adding node %s %s", item.RequestedNewNodeId, item.BrowseName)
        result = ua.AddNodesResult()

        if not user.role == UserRole.Admin:
            result.StatusCode = ua.StatusCode(ua.StatusCodes.BadUserAccessDenied)
            return result

        if item.RequestedNewNodeId.has_null_identifier():
            # If Identifier of requested NodeId is null we generate a new NodeId using
            # the namespace of the nodeid, this is an extention of the spec to allow
            # to requests the server to generate a new nodeid in a specified namespace
            # self.logger.debug("RequestedNewNodeId has null identifier, generating Identifier")
            item.RequestedNewNodeId = self._aspace.generate_nodeid(
                item.RequestedNewNodeId.NamespaceIndex
            )  # FIXME type conflict
        else:
            if item.RequestedNewNodeId in self._aspace:
                self.logger.warning("AddNodesItem: Requested NodeId %s already exists", item.RequestedNewNodeId)
                result.StatusCode = ua.StatusCode(ua.StatusCodes.BadNodeIdExists)
                return result

        if item.ParentNodeId.is_null():
            # self.logger.info("add_node: while adding node %s, requested parent node is null %s %s",
            # item.RequestedNewNodeId, item.ParentNodeId, item.ParentNodeId.is_null())
            if check:
                result.StatusCode = ua.StatusCode(ua.StatusCodes.BadParentNodeIdInvalid)
                return result

        parentdata = self._aspace.get(item.ParentNodeId)
        if parentdata is None and not item.ParentNodeId.is_null():
            if check:
                self.logger.info(
                    "add_node: while adding node %s, requested parent node %s does not exists",
                    item.RequestedNewNodeId,
                    item.ParentNodeId,
                )
            result.StatusCode = ua.StatusCode(ua.StatusCodes.BadParentNodeIdInvalid)
            return result

        if parentdata is not None and parentdata._has_property_named(item.BrowseName.Name):
            self.logger.warning(
                "AddNodesItem: Requested Browsename %s already exists in Parent Node. ParentID:%s --- ItemId:%s",
                item.BrowseName.Name,
                item.ParentNodeId,
                item.RequestedNewNodeId,
            )
            result.StatusCode = ua.StatusCode(ua.StatusCodes.BadBrowseNameDuplicated)
            return result

        if not item.TypeDefinition.is_null() and item.TypeDefinition not in self._aspace:
            result.StatusCode = ua.StatusCode(ua.StatusCodes.BadTypeDefinitionInvalid)
            return result

        attributes = item.NodeAttributes
        if not isinstance(attributes, ua.NodeAttributes):
            result.StatusCode = ua.StatusCode(ua.StatusCodes.BadNodeAttributesInvalid)
            return result

        nodedata = NodeData(item.RequestedNewNodeId)

        self._add_node_attributes(nodedata, item, attributes, add_timestamps=check)

        # now add our node to db
        self._aspace[nodedata.nodeid] = nodedata

        if parentdata is not None:
            is_named = attributes.SpecifiedAttributes & ua.NodeAttributesMask.DisplayName
            display_name = attributes.DisplayName if is_named else ua.LocalizedText(item.BrowseName.Name)
            self._add_ref_from_parent(nodedata, item, display_name, parentdata)
            self._add_ref_to_parent(nodedata, item, parentdata)

        # add type definition
        if not item.TypeDefinition.is_null():
            self._add_type_definition(nodedata, item)

        result.StatusCode = ua.StatusCode()
        result.AddedNodeId = nodedata.nodeid

        return result

    def _add_node_attributes(
        self, nodedata: NodeData, item: ua.AddNodesItem, attributes: ua.NodeAttributes, add_timestamps: bool
    ) -> None:
        # add common attrs
        nodedata.attributes[ua.AttributeIds.NodeId] = AttributeValue(
            ua.DataValue(ua.Variant(nodedata.nodeid, ua.VariantType.NodeId))
        )
        nodedata.attributes[ua.AttributeIds.BrowseName] = AttributeValue(
            ua.DataValue(ua.Variant(item.BrowseName, ua.VariantType.QualifiedName))
        )
        nodedata.attributes[ua.AttributeIds.NodeClass] = AttributeValue(
            ua.DataValue(ua.Variant(item.NodeClass, ua.VariantType.Int32))
        )
        # add requested attrs
        defaults = {
            "DisplayName": ua.LocalizedText(item.BrowseName.Name),
            **_MANDATORY_ATTRIBUTE_DEFAULTS.get(item.NodeClass, {}),
        }
        self._add_nodeattributes(attributes, defaults, nodedata, add_timestamps)

    def _add_unique_reference(self, nodedata: NodeData, desc: ua.ReferenceDescription) -> ua.StatusCode:
        existing = nodedata._find_reference(desc.ReferenceTypeId, desc.NodeId)
        if existing is None:
            nodedata._append_reference(desc)
            if desc.ReferenceTypeId == _HAS_SUBTYPE:
                self._aspace._forget_reference_subtypes()
        elif existing.IsForward != desc.IsForward:
            self.logger.error("Cannot add conflicting reference %s ", str(desc))
            return ua.StatusCode(ua.StatusCodes.BadReferenceNotAllowed)
        return ua.StatusCode()

    def _add_ref_from_parent(
        self, nodedata: NodeData, item: ua.AddNodesItem, display_name: ua.LocalizedText, parentdata: NodeData
    ) -> None:
        desc = ua.ReferenceDescription(
            ReferenceTypeId=item.ReferenceTypeId,
            IsForward=True,
            NodeId=nodedata.nodeid,
            BrowseName=item.BrowseName,
            DisplayName=display_name,
            NodeClass=item.NodeClass,
            TypeDefinition=item.TypeDefinition,
        )
        self._add_unique_reference(parentdata, desc)  # FIXME return StatusCode is not evaluated

    def _add_ref_to_parent(self, nodedata: NodeData, item: ua.AddNodesItem, parentdata: NodeData) -> None:
        nodeclass_attr = parentdata.attributes[ua.AttributeIds.NodeClass].value
        if nodeclass_attr is None or nodeclass_attr.Value is None:
            return
        addref = ua.AddReferencesItem(
            SourceNodeId=nodedata.nodeid,
            ReferenceTypeId=item.ReferenceTypeId,
            IsForward=False,
            TargetNodeId=item.ParentNodeId,
            TargetNodeClass=nodeclass_attr.Value.Value,
        )
        self._add_reference_no_check(nodedata, addref)  # FIXME return StatusCode is not evaluated

    def _add_type_definition(self, nodedata: NodeData, item: ua.AddNodesItem) -> None:
        addref = ua.AddReferencesItem(
            SourceNodeId=nodedata.nodeid,
            ReferenceTypeId=ua.NodeId(ua.ObjectIds.HasTypeDefinition),
            IsForward=True,
            TargetNodeId=item.TypeDefinition,
            TargetNodeClass=ua.NodeClass.Unspecified,
        )
        self._add_reference_no_check(nodedata, addref)  # FIXME return StatusCode is not evaluated

    async def delete_nodes(
        self, deletenodeitems: ua.DeleteNodesParameters, user: User = User(role=UserRole.Admin)
    ) -> list[ua.StatusCode]:
        results: list[ua.StatusCode] = []
        callbacks: list[tuple[int, Callable[..., Any]]] = []
        for item in deletenodeitems.NodesToDelete:
            results.append(self._delete_node(item, user, callbacks))
        for handle, callback in callbacks:
            try:
                result = callback(handle, None, ua.StatusCode(ua.StatusCodes.BadNodeIdUnknown))
                if inspect.isawaitable(result):
                    await result
            except Exception:
                self.logger.exception("Error calling delete node callback %s", handle)
        return results

    def _delete_node(
        self, item: ua.DeleteNodesItem, user: User, callbacks: list[tuple[int, Callable[..., Any]]]
    ) -> ua.StatusCode:
        if user.role != UserRole.Admin:
            return ua.StatusCode(ua.StatusCodes.BadUserAccessDenied)

        if item.NodeId not in self._aspace:
            self.logger.warning("DeleteNodesItem: NodeId %s does not exists", item.NodeId)
            return ua.StatusCode(ua.StatusCodes.BadNodeIdUnknown)

        if item.DeleteTargetReferences:
            for elem in self._aspace.keys():
                for rdesc in self._aspace[elem].references[:]:
                    if rdesc.NodeId == item.NodeId:
                        self._aspace[elem].references.remove(rdesc)
                        self._aspace[elem]._forget_reference_index()

        callbacks.extend(self._delete_node_callbacks(self._aspace[item.NodeId]))

        del self._aspace[item.NodeId]

        return ua.StatusCode()

    def _delete_node_callbacks(self, nodedata: NodeData) -> list[tuple[int, Callable[..., Any]]]:
        callbacks: list[tuple[int, Callable[..., Any]]] = []
        if ua.AttributeIds.Value in nodedata.attributes:
            callbacks = list(nodedata.attributes[ua.AttributeIds.Value].datachange_callbacks.items())
            for handle, _ in callbacks:
                self._aspace.delete_datachange_callback(handle)
        return callbacks

    def add_references(
        self, refs: list[ua.AddReferencesItem], user: User = User(role=UserRole.Admin)
    ) -> list[ua.StatusCode]:
        result = [self._add_reference(ref, user) for ref in refs]
        return result

    def try_add_references(
        self, refs: list[ua.AddReferencesItem], user: User = User(role=UserRole.Admin)
    ) -> "Generator[ua.AddReferencesItem, None, None]":
        for ref in refs:
            if not self._add_reference(ref, user).is_good():
                yield ref

    def _add_reference(self, addref: ua.AddReferencesItem, user: User) -> ua.StatusCode:
        sourcedata = self._aspace.get(addref.SourceNodeId)
        if sourcedata is None:
            return ua.StatusCode(ua.StatusCodes.BadSourceNodeIdInvalid)
        if addref.TargetNodeId not in self._aspace:
            return ua.StatusCode(ua.StatusCodes.BadTargetNodeIdInvalid)
        if user.role != UserRole.Admin:
            return ua.StatusCode(ua.StatusCodes.BadUserAccessDenied)
        return self._add_reference_no_check(sourcedata, addref)

    def _add_reference_no_check(self, sourcedata: NodeData, addref: ua.AddReferencesItem) -> ua.StatusCode:
        nodeclass = addref.TargetNodeClass
        if nodeclass == ua.NodeClass.Unspecified:
            nodeclass_dv = self._aspace.read_attribute_value(addref.TargetNodeId, ua.AttributeIds.NodeClass)
            if nodeclass_dv.Value is not None:
                nodeclass = nodeclass_dv.Value.Value
        fields: dict[str, Any] = {
            "ReferenceTypeId": addref.ReferenceTypeId,
            "IsForward": addref.IsForward,
            "NodeId": addref.TargetNodeId,
            "NodeClass": nodeclass,
        }
        bname_dv = self._aspace.read_attribute_value(addref.TargetNodeId, ua.AttributeIds.BrowseName)
        bname = bname_dv.Value.Value if bname_dv.Value is not None else None
        if bname:
            fields["BrowseName"] = bname
        dname_dv = self._aspace.read_attribute_value(addref.TargetNodeId, ua.AttributeIds.DisplayName)
        dname = dname_dv.Value.Value if dname_dv.Value is not None else None
        if dname:
            fields["DisplayName"] = dname
        if nodeclass in (ua.NodeClass.Object, ua.NodeClass.Variable):
            targetdata = self._aspace.get(addref.TargetNodeId)
            if targetdata is not None:
                for target_ref in targetdata.references:
                    if target_ref.IsForward and target_ref.ReferenceTypeId == _HAS_TYPE_DEFINITION:
                        fields["TypeDefinition"] = target_ref.NodeId
                        break
        return self._add_unique_reference(sourcedata, ua.ReferenceDescription(**fields))

    def delete_references(
        self, refs: list[ua.DeleteReferencesItem], user: User = User(role=UserRole.Admin)
    ) -> list[ua.StatusCode]:
        result: list[ua.StatusCode] = []
        for ref in refs:
            result.append(self._delete_reference(ref, user))
        return result

    def _delete_unique_reference(self, item: ua.DeleteReferencesItem, invert: bool = False) -> ua.StatusCode:
        if invert:
            source, target, forward = item.TargetNodeId, item.SourceNodeId, not item.IsForward
        else:
            source, target, forward = item.SourceNodeId, item.TargetNodeId, item.IsForward
        for rdesc in self._aspace[source].references:
            if rdesc.NodeId == target and rdesc.ReferenceTypeId == item.ReferenceTypeId:
                if rdesc.IsForward == forward:
                    self._aspace[source].references.remove(rdesc)
                    self._aspace[source]._forget_reference_index()
                    if item.ReferenceTypeId == _HAS_SUBTYPE:
                        self._aspace._forget_reference_subtypes()
                    return ua.StatusCode()
        return ua.StatusCode(ua.StatusCodes.BadNotFound)

    def _delete_reference(self, item: ua.DeleteReferencesItem, user: User) -> ua.StatusCode:
        if item.SourceNodeId not in self._aspace:
            return ua.StatusCode(ua.StatusCodes.BadSourceNodeIdInvalid)
        if item.TargetNodeId not in self._aspace:
            return ua.StatusCode(ua.StatusCodes.BadTargetNodeIdInvalid)
        if item.ReferenceTypeId not in self._aspace:
            return ua.StatusCode(ua.StatusCodes.BadReferenceTypeIdInvalid)
        if user.role != UserRole.Admin:
            return ua.StatusCode(ua.StatusCodes.BadUserAccessDenied)

        if item.DeleteBidirectional:
            self._delete_unique_reference(item, True)
        return self._delete_unique_reference(item)

    def _add_nodeattributes(
        self, node_attributes: ua.NodeAttributes, defaults: dict[str, Any], nodedata: NodeData, add_timestamps: bool
    ) -> None:
        specified = node_attributes.SpecifiedAttributes
        for name, mask, attribute_id, vtype, is_array in _NODE_ATTRIBUTE_TABLE:
            if specified & mask and hasattr(node_attributes, name):
                value = getattr(node_attributes, name)
            elif name in defaults:
                value = defaults[name]
            else:
                continue
            if name == "DataTypeDefinition" and not isinstance(value, ua.DataTypeDefinition):
                variant = ua.Variant(None, ua.VariantType.Null)
            elif name == "Value":
                variant = dataclasses.replace(value)
            else:
                variant = ua.Variant(value, vtype, is_array=is_array)
            if name == "Value" and add_timestamps:
                dv = ua.DataValue(
                    variant,
                    SourceTimestamp=datetime.now(UTC),
                    ServerTimestamp=datetime.now(UTC) if self._aspace.force_server_timestamp else None,
                )
            else:
                dv = ua.DataValue(variant)
            nodedata.attributes[attribute_id] = AttributeValue(dv)


class MethodService:
    """
    This class implements the method service set defined in the opc ua standard.
    https://reference.opcfoundation.org/v104/Core/docs/Part4/5.11.1/
    """

    def __init__(self, aspace: AddressSpace) -> None:
        self.logger = logging.getLogger(__name__)
        self._aspace: AddressSpace = aspace
        self._pool = ThreadPoolExecutor()

    def stop(self) -> None:
        self._pool.shutdown()

    async def call(self, methods: list[ua.CallMethodRequest]) -> list[ua.CallMethodResult]:
        results = []
        for method in methods:
            res = await self._call(method)
            results.append(res)
        return results

    async def _call(self, method: ua.CallMethodRequest) -> ua.CallMethodResult:
        self.logger.info("Calling: %s", method)
        res = ua.CallMethodResult()
        if method.ObjectId not in self._aspace:
            res.StatusCode = ua.StatusCode(ua.StatusCodes.BadNodeIdUnknown)
        elif method.MethodId not in self._aspace:
            res.StatusCode = ua.StatusCode(ua.StatusCodes.BadMethodInvalid)
        else:
            node = self._aspace[method.MethodId]
            if method.InputArguments is None:
                method.InputArguments = []
            arguments_error = self._input_arguments_error(node, method.InputArguments)
            if node.call is None:
                res.StatusCode = ua.StatusCode(ua.StatusCodes.BadNothingToDo)
            elif not self._is_executable(node):
                res.StatusCode = ua.StatusCode(ua.StatusCodes.BadNotExecutable)
            elif arguments_error is not None:
                res = arguments_error
            else:
                try:
                    result = await self._run_method(node.call, method.ObjectId, *method.InputArguments)
                except ua.UaStatusCodeError as e:
                    self.logger.warning("Method call %s failed with %s", method, e)
                    res.StatusCode = ua.StatusCode(e.code)
                except Exception:
                    self.logger.exception("Error executing method call %s, an exception was raised: ", method)
                    res.StatusCode = ua.StatusCode(ua.StatusCodes.BadUnexpectedError)
                else:
                    if isinstance(result, ua.CallMethodResult):
                        res = result
                    elif isinstance(result, ua.StatusCode):
                        res.StatusCode = result
                    else:
                        res.OutputArguments = result
                    self._apply_declared_output_types(node, res.OutputArguments)
                    while len(res.InputArgumentResults) < len(method.InputArguments):
                        res.InputArgumentResults.append(ua.StatusCode())
        return res

    def _is_executable(self, method: NodeData) -> bool:
        for attribute_id in (ua.AttributeIds.Executable, ua.AttributeIds.UserExecutable):
            value = self._aspace.read_attribute_value(method.nodeid, attribute_id).Value
            if value is not None and value.Value is False:
                return False
        return True

    def _declared_input_arguments(self, method: NodeData) -> list[ua.Argument] | None:
        return self._declared_arguments(method, "InputArguments")

    def _declared_arguments(self, method: NodeData, name: str) -> list[ua.Argument] | None:
        arguments = self._aspace.read_property_value(method, ua.QualifiedName(name, 0))
        return arguments if isinstance(arguments, list) else None

    @staticmethod
    def _argument_count_error(declared: list[ua.Argument], given: int) -> int | None:
        if given == len(declared):
            return None
        if given < len(declared):
            return ua.StatusCodes.BadArgumentsMissing
        return ua.StatusCodes.BadTooManyArguments

    @staticmethod
    def _builtin_variant_type(data_type: ua.NodeId) -> ua.VariantType | None:
        if data_type.NamespaceIndex != 0 or not isinstance(data_type.Identifier, int):
            return None
        if not 0 < data_type.Identifier <= 25 or data_type.Identifier == ua.ObjectIds.BaseDataType:
            return None
        return ua.VariantType(data_type.Identifier)

    @staticmethod
    def _is_argument_type_mismatch(declared: ua.Argument, given: Any) -> bool:
        if not isinstance(given, ua.Variant) or given.VariantType == ua.VariantType.Null:
            return False
        declared_type = MethodService._builtin_variant_type(declared.DataType)
        if declared_type is None:
            return False
        if declared_type in _NUMERIC_VARIANT_TYPES and given.VariantType in _NUMERIC_VARIANT_TYPES:
            return False
        return given.VariantType != declared_type

    def _input_arguments_error(self, method: NodeData, given: list[Any]) -> ua.CallMethodResult | None:
        declared = self._declared_input_arguments(method)
        if declared is None:
            return None
        count_error = self._argument_count_error(declared, len(given))
        if count_error is not None:
            return ua.CallMethodResult(StatusCode=ua.StatusCode(count_error))
        mismatches = [self._is_argument_type_mismatch(arg, value) for arg, value in zip(declared, given, strict=True)]
        if not any(mismatches):
            return None
        return ua.CallMethodResult(
            StatusCode=ua.StatusCode(ua.StatusCodes.BadInvalidArgument),
            InputArgumentResults=[
                ua.StatusCode(ua.StatusCodes.BadTypeMismatch if mismatch else ua.StatusCodes.Good)
                for mismatch in mismatches
            ],
        )

    def _apply_declared_output_types(self, method: NodeData, outputs: Any) -> None:
        """
        A method returning Python numbers gets Int64 and Double variants. Give them the declared
        built-in numeric type when the scalar value fits it exactly, else leave them as they are.
        """
        if not isinstance(outputs, list) or not any(
            isinstance(v, ua.Variant) and not v.is_array and v.VariantType in _GUESSED_VARIANT_TYPES for v in outputs
        ):
            return
        declared = self._declared_arguments(method, "OutputArguments")
        if declared is None:
            return
        for i, (arg, var) in enumerate(zip(declared, outputs, strict=False)):
            if not isinstance(var, ua.Variant) or var.is_array or var.VariantType not in _GUESSED_VARIANT_TYPES:
                continue
            target = self._builtin_variant_type(arg.DataType)
            if target is None or target == var.VariantType or target not in _NUMERIC_VARIANT_TYPES:
                continue
            if self._fits(var.Value, target):
                outputs[i] = ua.Variant(float(var.Value) if target in _FLOAT_VARIANT_TYPES else int(var.Value), target)

    @staticmethod
    def _fits(value: Any, target: ua.VariantType) -> bool:
        if target in _FLOAT_VARIANT_TYPES:
            limit = _FLOAT32_MAX if target == ua.VariantType.Float else math.inf
            return isinstance(value, float | int) and math.isfinite(value) and abs(value) <= limit
        if isinstance(value, float) and not value.is_integer():
            return False
        bits = _INTEGER_BITS[target]
        low, high = (
            (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if target in _SIGNED_VARIANT_TYPES else (0, (1 << bits) - 1)
        )
        return low <= value <= high

    async def _run_method(self, func: "Callable[..., Any]", parent: ua.NodeId, *args: Any) -> Any:
        if inspect.iscoroutinefunction(func):
            return await func(parent, *args)
        p = partial(func, parent, *args)
        res = await asyncio.get_event_loop().run_in_executor(self._pool, p)
        return res


class AddressSpace:
    """
    The address space object stores all the nodes of the OPC-UA server and helper methods.
    The methods are thread safe

    https://reference.opcfoundation.org/Core/docs/Part3/
    """

    def __init__(self) -> None:
        self.logger = logging.getLogger(__name__)
        self.force_server_timestamp: bool = True
        self.enforce_value_rank: bool = True
        self._nodes: collections.abc.MutableMapping[ua.NodeId, NodeData] = {}
        self._datachange_callback_counter = 200
        self._handle_to_attribute_map: dict[int, tuple[ua.NodeId, int]] = {}
        self._default_idx = 2
        self._nodeid_counter = {0: 20000, 1: 2000}
        self._reference_subtypes: dict[tuple[int, Any], frozenset[ua.NodeId]] = {}

    def __getitem__(self, nodeid: ua.NodeId) -> NodeData:
        return self._nodes.__getitem__(nodeid)

    def get(self, nodeid: ua.NodeId) -> NodeData | None:
        return self._nodes.get(
            nodeid, None
        )  # Fixme This is another behaviour than __getitem__ where an KeyError exception is thrown, right?

    def __setitem__(self, nodeid: ua.NodeId, value: NodeData) -> None:
        self._forget_reference_subtypes()
        return self._nodes.__setitem__(nodeid, value)

    def __contains__(self, nodeid: ua.NodeId) -> bool:
        return self._nodes.__contains__(nodeid)

    def __delitem__(self, nodeid: ua.NodeId) -> None:
        self._forget_reference_subtypes()
        self._nodes.__delitem__(nodeid)

    def _reference_subtypes_of(self, reftype: ua.NodeId) -> frozenset[ua.NodeId]:
        """
        Return all direct and indirect subtypes of a reference type.
        """
        key = (reftype.NamespaceIndex, reftype.Identifier)
        subtypes = self._reference_subtypes.get(key)
        if subtypes is None:
            subtypes = frozenset(self._walk_reference_subtypes(reftype))
            if reftype in self._nodes:
                self._reference_subtypes[key] = subtypes
        return subtypes

    def _walk_reference_subtypes(self, reftype: ua.NodeId) -> set[ua.NodeId]:
        found: set[ua.NodeId] = set()
        pending = [reftype]
        while pending:
            nodedata = self._nodes.get(pending.pop())
            if nodedata is None:
                continue
            for ref in nodedata.references:
                if ref.IsForward and ref.ReferenceTypeId == _HAS_SUBTYPE and ref.NodeId not in found:
                    found.add(ref.NodeId)
                    pending.append(ref.NodeId)
        return found

    def _forget_reference_subtypes(self) -> None:
        self._reference_subtypes.clear()

    def generate_nodeid(self, idx: int | None = None) -> ua.NodeId:
        if idx is None:
            idx = self._default_idx
        if idx in self._nodeid_counter:
            self._nodeid_counter[idx] += 1
        else:
            # get the biggest identifier number from the existed nodes in address space
            identifier_list = sorted(
                [
                    nodeid.Identifier
                    for nodeid in self._nodes.keys()
                    if nodeid.NamespaceIndex == idx
                    and nodeid.NodeIdType in (ua.NodeIdType.Numeric, ua.NodeIdType.TwoByte, ua.NodeIdType.FourByte)
                    and isinstance(nodeid.Identifier, int)
                ]
            )
            if identifier_list:
                self._nodeid_counter[idx] = identifier_list[-1]
            else:
                self._nodeid_counter[idx] = 1
        nodeid = ua.NodeId(self._nodeid_counter[idx], idx)
        while True:
            if nodeid in self._nodes:
                nodeid = self.generate_nodeid(idx)
            else:
                return nodeid

    def keys(self) -> collections.abc.KeysView[ua.NodeId]:
        return self._nodes.keys()

    def clear(self) -> None:
        """Delete all nodes in address space"""
        self._forget_reference_subtypes()
        self._nodes.clear()

    def dump(self, path: str | Path) -> None:
        """
        Dump address space as binary to file; note that server must be stopped for this method to work
        DO NOT DUMP AN ADDRESS SPACE WHICH IS USING A SHELF (load_aspace_shelf), ONLY CACHED NODES WILL GET DUMPED!
        """
        self.__prepare_nodes_for_dump()

        with open(path, "wb") as f:
            pickle.dump(self._nodes, f, pickle.HIGHEST_PROTOCOL)

    def __prepare_nodes_for_dump(self) -> None:
        """
        Removes unserialisable data from nodes.
        * function calls
        """
        for nodeid, ndata in self._nodes.items():
            # if the node has a reference to a method call, remove it so the object can be serialized
            if ndata.call is not None:
                self._nodes[nodeid].call = None

    def load(self, path: str | Path) -> None:
        """
        Load address space from a binary file, overwriting everything in the current address space
        """
        with open(path, "rb") as f:
            self._nodes = pickle.load(f)
        self._forget_reference_subtypes()

    def make_aspace_shelf(self, path: Path) -> None:
        """
        Make a shelf for containing the nodes from the standard address space; this is typically only done on first
        start of the server. Subsequent server starts will load the shelf, nodes are then moved to a cache
        by the LazyLoadingDict class when they are accessed. Saving data back to the shelf
        is currently NOT supported, it is only used for the default OPC UA standard address space

        Note: Intended for slow devices, such as Raspberry Pi, to greatly improve start up time
        """
        with shelve.open(str(path), "n", protocol=pickle.HIGHEST_PROTOCOL) as s:
            for nodeid, ndata in self._nodes.items():
                s[nodeid.to_string()] = ndata

    def load_aspace_shelf(self, path: Path) -> None:
        """
        Load the standard address space nodes from a python shelve via LazyLoadingDict as needed.
        The dump() method can no longer be used if the address space is being loaded from a shelf

        Note: Intended for slow devices, such as Raspberry Pi, to greatly improve start up time
        """

        class LazyLoadingDict(collections.abc.MutableMapping[ua.NodeId, NodeData]):
            """
            Special dict that only loads nodes as they are accessed. If a node is accessed it gets copied from the
            shelf to the cache dict. All user nodes are saved in the cache ONLY. Saving data back to the shelf
            is currently NOT supported
            """

            def __init__(self, source: shelve.Shelf[NodeData]) -> None:
                self.source: shelve.Shelf[NodeData] = source
                self.cache: dict[ua.NodeId, NodeData] = {}

            def __getitem__(self, key: ua.NodeId) -> NodeData:
                try:
                    return self.cache[key]
                except KeyError:
                    node = self.cache[key] = self.source[key.to_string()]
                    return node

            def __setitem__(self, key: ua.NodeId, value: NodeData) -> None:
                self.cache[key] = value

            def __contains__(self, key: object) -> bool:
                return key in self.cache or (isinstance(key, ua.NodeId) and key.to_string() in self.source)

            def __delitem__(self, key: ua.NodeId) -> None:
                del self.cache[key]

            def __iter__(self) -> Iterator[ua.NodeId]:
                return iter(self.cache.keys())

            def __len__(self) -> int:
                return len(self.cache)

        self._nodes = LazyLoadingDict(shelve.open(str(path), "r"))
        self._forget_reference_subtypes()

    def read_property_value(self, node: NodeData, name: ua.QualifiedName) -> Any:
        for ref in node.references:
            if ref.IsForward and ref.ReferenceTypeId == _HAS_PROPERTY and ref.BrowseName == name:
                value = self.read_attribute_value(ref.NodeId, ua.AttributeIds.Value).Value
                return value.Value if value is not None else None
        return None

    def read_attribute_value(self, nodeid: ua.NodeId, attr: int) -> ua.DataValue:
        node = self._nodes.get(nodeid)
        if node is None:
            dv = ua.DataValue(StatusCode=ua.StatusCode(ua.StatusCodes.BadNodeIdUnknown))
            return dv
        if attr not in node.attributes:
            dv = ua.DataValue(StatusCode=ua.StatusCode(ua.StatusCodes.BadAttributeIdInvalid))
            return dv
        attval = node.attributes[attr]
        # TODO: async support by using inspect.iscoroutinefunction()
        if attval.value_callback:
            return attval.value_callback(nodeid, ua.AttributeIds(attr))
        if attval.value is None:
            return ua.DataValue(StatusCode=ua.StatusCode(ua.StatusCodes.BadAttributeIdInvalid))
        return attval.value

    async def write_attribute_value(self, nodeid: ua.NodeId, attr: int, value: ua.DataValue) -> ua.StatusCode:
        # self.logger.debug("set attr val: %s %s %s", nodeid, attr, value)
        node = self._nodes.get(nodeid, None)
        if node is None:
            return ua.StatusCode(ua.StatusCodes.BadNodeIdUnknown)
        attval = node.attributes.get(attr, None)
        if attval is None:
            return ua.StatusCode(ua.StatusCodes.BadAttributeIdInvalid)
        if value.StatusCode is not None and value.StatusCode.is_bad():
            # https://reference.opcfoundation.org/v104/Core/docs/Part4/7.7.1/
            # If the StatusCode indicates an error then the value is to be ignored and the Server shall set it to null.
            value = dataclasses.replace(value, Value=ua.Variant(None, ua.VariantType.Null))
        elif not self._is_expected_variant_type(attr, value, attval, node):
            # Only check datatype if no bad StatusCode is set
            return ua.StatusCode(ua.StatusCodes.BadTypeMismatch)

        if attval.value_setter is not None:
            attval.value_setter(node, ua.AttributeIds(attr), value)
        else:
            attval.value = value
            attval.value_callback = None

        if attr in (ua.AttributeIds.BrowseName, ua.AttributeIds.DisplayName):
            self._sync_reference_names(nodeid, node, attr, value)

        if attval._datachange_callbacks:
            for k, v in attval._datachange_callbacks.items():
                try:
                    await v(k, value)
                except Exception as ex:
                    self.logger.exception("Error calling datachange callback %s, %s, %s", k, v, ex)

        return ua.StatusCode()

    def _sync_reference_names(self, nodeid: ua.NodeId, node: NodeData, attr: int, value: ua.DataValue) -> None:
        # ReferenceDescriptions hold a name snapshot taken at creation time; keep the
        # copies stored on referencing nodes in sync so Browse returns the new name
        if value.Value is None or value.Value.Value is None:
            return
        field = "BrowseName" if attr == ua.AttributeIds.BrowseName else "DisplayName"
        new_name = value.Value.Value
        for ref in node.references:
            neighbor = self._nodes.get(ref.NodeId)
            if neighbor is None or neighbor is node:
                continue
            for back_ref in neighbor.references:
                if back_ref.NodeId == nodeid and getattr(back_ref, field) != new_name:
                    setattr(back_ref, field, new_name)
                    neighbor._forget_reference_index()

    def _is_expected_variant_type(self, attr: int, value: ua.DataValue, attval: AttributeValue, node: NodeData) -> bool:
        if attval.value is None or attval.value.Value is None:
            return True  # None data value can be overwritten anytime.
        if value.Value is None:
            return True

        declared = self._declared_data_type(node) if attr == ua.AttributeIds.Value else None
        abstract_types = _ABSTRACT_DATA_TYPE_VARIANT_TYPES.get(declared) if declared is not None else None
        if abstract_types is not None:
            return self._accept_variant_type(value, abstract_types)

        vtype = attval.value.Value.VariantType
        if vtype == ua.VariantType.Null:
            # Node had a null value, many nodes are initialized with that value
            # we should check what the real type is
            if declared is None:
                return True
            builtin_vtype = self._builtin_variant_type(declared)
            if builtin_vtype is None:
                # FIXME: should find the correct variant type given data type but
                # this is a bit complicated so trusting the first write
                return True
            vtype = builtin_vtype
        return self._accept_variant_type(value, {vtype})

    def has_expected_value_rank(self, nodeid: ua.NodeId, value: ua.DataValue) -> bool:
        node = self._nodes.get(nodeid)
        return node is None or self._is_expected_value_rank(value, node)

    @staticmethod
    def _is_expected_value_rank(value: ua.DataValue, node: NodeData) -> bool:
        variant = value.Value
        if variant is None or variant.Value is None or variant.VariantType == ua.VariantType.Null:
            return True
        rank_av = node.attributes.get(ua.AttributeIds.ValueRank)
        if rank_av is None or rank_av.value is None or rank_av.value.Value is None:
            return True
        value_rank = rank_av.value.Value.Value
        if not isinstance(value_rank, int):
            return True
        if not variant.is_array:
            dimensions = 0
        else:
            dimensions = len(variant.Dimensions) if variant.Dimensions else 1
        if value_rank == ua.ValueRank.Scalar:
            return dimensions == 0
        if value_rank == ua.ValueRank.ScalarOrOneDimension:
            return dimensions <= 1
        if value_rank == ua.ValueRank.OneOrMoreDimensions:
            return dimensions >= 1
        if value_rank > 0:
            return dimensions == value_rank
        return True

    @staticmethod
    def _declared_data_type(node: NodeData) -> ua.NodeId | None:
        dtype_av = node.attributes.get(ua.AttributeIds.DataType)
        if dtype_av is None or dtype_av.value is None or dtype_av.value.Value is None:
            return None
        dtype = dtype_av.value.Value.Value
        return dtype if isinstance(dtype, ua.NodeId) else None

    @staticmethod
    def _builtin_variant_type(dtype: ua.NodeId) -> ua.VariantType | None:
        identifier = dtype.Identifier
        if (
            dtype.NamespaceIndex == 0
            and isinstance(identifier, int)
            and identifier <= 25
            and identifier != ua.ObjectIds.BaseDataType
        ):
            return ua.VariantType(identifier)
        return None

    @staticmethod
    def _accept_variant_type(value: ua.DataValue, accepted: Collection[ua.VariantType]) -> bool:
        assert value.Value is not None
        if value.Value.VariantType in accepted:
            return True
        _logger.warning(
            "Write refused: Variant: %s with type %s does not have expected type: %s",
            value.Value,
            value.Value.VariantType,
            accepted,
        )
        return False

    def set_attribute_value_callback(
        self,
        nodeid: ua.NodeId,
        attr: ua.AttributeIds,
        callback: Callable[[ua.NodeId, ua.AttributeIds], ua.DataValue],
    ) -> ua.StatusCode:
        node = self._nodes.get(nodeid, None)
        if node is None:
            return ua.StatusCode(ua.StatusCodes.BadNodeIdUnknown)
        attval = node.attributes.get(attr, None)
        if attval is None:
            return ua.StatusCode(ua.StatusCodes.BadAttributeIdInvalid)

        attval.value = None
        attval.value_callback = callback

        # Note: It does not trigger the datachange_callbacks unlike write_attribute_value.

        return ua.StatusCode()

    def set_attribute_value_setter(
        self,
        nodeid: ua.NodeId,
        attr: ua.AttributeIds,
        setter: Callable[[NodeData, ua.AttributeIds, ua.DataValue], None],
    ) -> ua.StatusCode:
        node = self._nodes.get(nodeid, None)
        if node is None:
            return ua.StatusCode(ua.StatusCodes.BadNodeIdUnknown)
        attval = node.attributes.get(attr, None)
        if attval is None:
            return ua.StatusCode(ua.StatusCodes.BadAttributeIdInvalid)
        attval.value_setter = setter
        return ua.StatusCode()

    def add_datachange_callback(
        self, nodeid: ua.NodeId, attr: int, callback: Callable[..., Any]
    ) -> tuple[ua.StatusCode, int]:
        # self.logger.debug("set attr callback: %s %s %s", nodeid, attr, callback)
        if nodeid not in self._nodes:
            return ua.StatusCode(ua.StatusCodes.BadNodeIdUnknown), 0
        node = self._nodes[nodeid]
        if attr not in node.attributes:
            return ua.StatusCode(ua.StatusCodes.BadAttributeIdInvalid), 0
        attval = node.attributes[attr]
        self._datachange_callback_counter += 1
        handle = self._datachange_callback_counter
        attval.datachange_callbacks[handle] = callback
        self._handle_to_attribute_map[handle] = (nodeid, attr)
        return ua.StatusCode(), handle

    def delete_datachange_callback(self, handle: int) -> None:
        if handle in self._handle_to_attribute_map:
            nodeid, attr = self._handle_to_attribute_map.pop(handle)
            self._nodes[nodeid].attributes[attr].datachange_callbacks.pop(handle)

    def add_method_callback(self, methodid: ua.NodeId, callback: "Callable[..., Any]") -> ua.StatusCode:
        node = self._nodes[methodid]
        node.call = callback
        return ua.StatusCode()
