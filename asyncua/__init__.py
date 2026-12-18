"""
Pure Python OPC-UA library
"""

import sys

from .common import Node, uamethod
from .client import Client
from .server import Server
from .common.instantiate_util import instantiate
from .common.statemachine import (
    ExclusiveLimitStateMachine,
    FileTransferStateMachine,
    FiniteStateMachine,
    ProgramStateMachine,
    ShelvedStateMachine,
    State,
    StateMachine,
    StateTransitionMap,
    Transition,
    TransitionGuard,
)
from .common.structures104 import new_enum, new_enum_with_id, new_struct, new_struct_field, new_struct_with_id
from .common.subscription import DataChangeNotif, Subscription
from .common.xmlexporter import XmlExporter
from .crypto.uacrypto import CertProperties


def __getattr__(name: str) -> str:
    if name != "__version__":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import metadata

    version = globals()["__version__"] = metadata.version("asyncua")
    return version
