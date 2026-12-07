from ..ua import NodeIds
from .node import Node
from .session_interface import AbstractSession


class Shortcuts:
    """
    This object contains Node objects to some commonly used nodes
    """

    root: Node
    objects: Node
    server: Node
    base_object_type: Node
    base_data_type: Node
    base_event_type: Node
    base_variable_type: Node
    folder_type: Node
    enum_data_type: Node
    option_set_type: Node
    types: Node
    data_types: Node
    event_types: Node
    reference_types: Node
    variable_types: Node
    object_types: Node
    namespace_array: Node
    namespaces: Node
    opc_binary: Node
    base_structure_type: Node
    base_union_type: Node
    server_state: Node
    service_level: Node
    HasComponent: Node
    HasProperty: Node
    Organizes: Node
    HasEncoding: Node

    def __init__(self, server: AbstractSession) -> None:
        self.root = Node(server, NodeIds.RootFolder)
        self.objects = Node(server, NodeIds.ObjectsFolder)
        self.server = Node(server, NodeIds.Server)
        self.base_object_type = Node(server, NodeIds.BaseObjectType)
        self.base_data_type = Node(server, NodeIds.BaseDataType)
        self.base_event_type = Node(server, NodeIds.BaseEventType)
        self.base_variable_type = Node(server, NodeIds.BaseVariableType)
        self.folder_type = Node(server, NodeIds.FolderType)
        self.enum_data_type = Node(server, NodeIds.Enumeration)
        self.option_set_type = Node(server, NodeIds.OptionSet)
        self.types = Node(server, NodeIds.TypesFolder)
        self.data_types = Node(server, NodeIds.DataTypesFolder)
        self.event_types = Node(server, NodeIds.EventTypesFolder)
        self.reference_types = Node(server, NodeIds.ReferenceTypesFolder)
        self.variable_types = Node(server, NodeIds.VariableTypesFolder)
        self.object_types = Node(server, NodeIds.ObjectTypesFolder)
        self.namespace_array = Node(server, NodeIds.Server_NamespaceArray)
        self.namespaces = Node(server, NodeIds.Server_Namespaces)
        self.opc_binary = Node(server, NodeIds.OPCBinarySchema_TypeSystem)
        self.base_structure_type = Node(server, NodeIds.Structure)
        self.base_union_type = Node(server, NodeIds.Union)
        self.server_state = Node(server, NodeIds.Server_ServerStatus_State)
        self.service_level = Node(server, NodeIds.Server_ServiceLevel)
        self.HasComponent = Node(server, NodeIds.HasComponent)
        self.HasProperty = Node(server, NodeIds.HasProperty)
        self.Organizes = Node(server, NodeIds.Organizes)
        self.HasEncoding = Node(server, NodeIds.HasEncoding)
