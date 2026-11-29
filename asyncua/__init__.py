"""
Pure Python OPC-UA library
"""

import sys

from .common import Node, uamethod
from .client import Client
from .server import Server


def __getattr__(name: str) -> str:
    if name != "__version__":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import metadata

    version = globals()["__version__"] = metadata.version("asyncua")
    return version
