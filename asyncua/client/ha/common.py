import asyncio
import hashlib
import logging
import pickle
from collections.abc import Generator, Iterable
from itertools import chain, islice
from typing import Any, TypeVar

from asyncua.common.utils import wait_for

_logger = logging.getLogger(__name__)

_T = TypeVar("_T")


class ClientNotFound(Exception):
    pass


async def event_wait(evt: asyncio.Event, timeout: float) -> bool:
    try:
        await wait_for(evt.wait(), timeout)
    except TimeoutError:
        pass
    return evt.is_set()


def get_digest(conf: Any) -> str:
    return hashlib.md5(pickle.dumps(conf)).hexdigest()


def batch(iterable: Iterable[_T], size: int) -> Generator[list[_T], None, None]:
    iterator = iter(iterable)
    while True:
        try:
            batchiter = islice(iterator, size)
            yield list(chain([next(batchiter)], batchiter))
        except StopIteration:
            break
