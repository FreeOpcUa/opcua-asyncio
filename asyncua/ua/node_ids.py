from asyncua.ua.object_ids import ObjectIds
from asyncua.ua.uatypes import NodeId


class _LazyNodeIds(type):
    def __getattr__(cls, name: str) -> NodeId:
        if name.startswith("_") or not hasattr(ObjectIds, name):
            raise AttributeError(name)
        nodeid = NodeId(getattr(ObjectIds, name))
        setattr(cls, name, nodeid)
        return nodeid

    def __dir__(cls) -> list[str]:
        return [name for name in vars(ObjectIds) if not name.startswith("_")]


class NodeIds(metaclass=_LazyNodeIds):
    """
    One NodeId per ObjectIds entry, created on first access.
    The attributes are declared in the generated node_ids.pyi.
    """
