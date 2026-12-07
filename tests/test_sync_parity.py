"""
Every public method of the async Client, Server, Node, Subscription and EventGenerator has a sync counterpart
with the same parameters, defaults and annotations, after mapping async classes to their sync wrappers.
"""

import inspect
import re
import typing
from collections.abc import Callable
from typing import Any

import pytest

from asyncua import Client, Node, Server, Subscription, sync
from asyncua.common import subscription
from asyncua.server.event_generator import EventGenerator

PAIRS: list[tuple[type, type]] = [
    (Client, sync.Client),
    (Server, sync.Server),
    (Node, sync.SyncNode),
    (Subscription, sync.Subscription),
    (EventGenerator, sync.EventGenerator),
]

SKIPPED: dict[tuple[type, str], str] = {
    (Client, "subscribe_state"): "returns an async context manager",
    (Server, "init"): "the sync Server constructor calls it",
    (Server, "get_pubsub"): "there is no sync PubSub wrapper",
    (Node, "new_node"): "takes an async session; sync.new_node covers it",
    (Subscription, "init"): "create_subscription calls it",
    (Subscription, "publish_callback"): "called by the client publish loop",
    (EventGenerator, "init"): "get_event_generator calls it",
    (EventGenerator, "init_from_event"): "get_event_generator_from_event calls it",
}

SYNC_NAMES: dict[str, str] = {
    re.escape(str(subscription.SubscriptionHandler)): str(sync.SubscriptionHandler),
    r"asyncua\.common\.node\.Node\b": "asyncua.sync.SyncNode",
    r"asyncua\.common\.subscription\.Subscription\b": "asyncua.sync.Subscription",
    r"asyncua\.server\.server\.Server\b": "asyncua.sync.Server",
    r"asyncua\.client\.client\.Client\b": "asyncua.sync.Client",
    r"asyncua\.server\.event_generator\.EventGenerator\b": "asyncua.sync.EventGenerator",
}


def public_methods(cls: type) -> list[str]:
    return [
        name
        for name, member in inspect.getmembers(cls)
        if not name.startswith("_") and callable(member) and not isinstance(member, type)
    ]


def to_sync_annotation(annotation: Any) -> str:
    text = str(annotation)
    for pattern, replacement in SYNC_NAMES.items():
        text = re.sub(pattern, replacement, text)
    return text


def parameters(func: Callable[..., Any]) -> list[tuple[str, Any, Any]]:
    return [(p.name, p.kind, p.default) for p in inspect.signature(func).parameters.values()]


def annotations(func: Callable[..., Any]) -> dict[str, str]:
    return {name: to_sync_annotation(hint) for name, hint in typing.get_type_hints(func).items()}


METHODS = [
    pytest.param(aio_cls, sync_cls, name, id=f"{aio_cls.__name__}.{name}")
    for aio_cls, sync_cls in PAIRS
    for name in public_methods(aio_cls)
    if (aio_cls, name) not in SKIPPED
]


@pytest.mark.parametrize(("aio_cls", "sync_cls", "name"), METHODS)
def test_sync_method_matches_async(aio_cls: type, sync_cls: type, name: str) -> None:
    assert hasattr(sync_cls, name), f"{sync_cls.__name__} has no sync stub for {aio_cls.__name__}.{name}"
    aio_method = getattr(aio_cls, name)
    sync_method = getattr(sync_cls, name)
    assert parameters(sync_method) == parameters(aio_method)
    assert {k: str(v) for k, v in typing.get_type_hints(sync_method).items()} == annotations(aio_method)


@pytest.mark.parametrize(("aio_cls", "name"), list(SKIPPED))
def test_skipped_method_still_exists(aio_cls: type, name: str) -> None:
    assert name in public_methods(aio_cls)
