# mypy: disable-error-code="empty-body"
"""
sync API of asyncua
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Callable, Coroutine, Iterable, Sequence
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from threading import Condition, Thread
from types import TracebackType
from typing import Any, ParamSpec, Protocol, Self, TypeVar

from cryptography import x509

from asyncua import client, common, server, ua
from asyncua.client.ua_session import UaSession
from asyncua.common import (
    copy_node_util,
    instantiate_util,
    node,
    shortcuts,
    structures104,
    subscription,
    type_dictionary_builder,
    ua_utils,
    xmlexporter,
)
from asyncua.common.callback import CallbackType
from asyncua.common.event_objects import BaseEvent
from asyncua.common.events import Event
from asyncua.common.session_interface import AbstractSession
from asyncua.common.structures import StructGenerator
from asyncua.crypto import security_policies, uacrypto, validator
from asyncua.crypto.permission_rules import PermissionRuleset
from asyncua.server.address_space import NodeData
from asyncua.server.user_managers import UserManager

_logger = logging.getLogger(__name__)

_T = TypeVar("_T")
_R = TypeVar("_R")
_P = ParamSpec("_P")


class ThreadLoopNotRunning(Exception): ...


class ThreadLoop(Thread):
    def __init__(self, timeout: float | None = 120) -> None:
        Thread.__init__(self)
        self.loop: asyncio.AbstractEventLoop | None = None
        self._cond: Condition = Condition()
        self.timeout: float | None = timeout

    def start(self) -> None:
        with self._cond:
            Thread.start(self)
            self._cond.wait()

    def run(self) -> None:
        with asyncio.Runner() as runner:
            self.loop = runner.get_loop()
            _logger.debug("Threadloop: %s", self.loop)
            self.loop.call_soon_threadsafe(self._notify_start)
            self.loop.run_forever()

    def _notify_start(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def stop(self) -> None:
        if self.loop is None or self.loop.is_closed():
            return
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.join()

    def post(self, coro: Coroutine[Any, Any, _T]) -> _T:
        if not self.loop or not self.loop.is_running() or not self.is_alive():
            raise ThreadLoopNotRunning(
                f"could not post {coro} since asyncio loop in thread has not been started or has been stopped"
            )
        future = asyncio.run_coroutine_threadsafe(coro, loop=self.loop)
        return future.result(self.timeout)

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(
        self, exc_t: type[BaseException] | None, exc_v: BaseException | None, trace: TracebackType | None
    ) -> None:
        self.stop()


_PRIMITIVE_TYPES = frozenset({type(None), bool, int, float, str, bytes, datetime})


def _holds_only_primitives(items: tuple[Any, ...] | list[Any]) -> bool:
    return _PRIMITIVE_TYPES.issuperset(map(type, items))


def _convert_items(convert: Callable[[Any], Any], items: tuple[Any, ...] | list[Any]) -> tuple[Any, ...] | list[Any]:
    if _holds_only_primitives(items):
        return list(items) if isinstance(items, list) else items
    converted = [convert(item) for item in items]
    return tuple(converted) if isinstance(items, tuple) else converted


def _arg_to_async(arg: Any) -> Any:
    if isinstance(arg, (SyncNode, Client, Server)):
        return arg.aio_obj
    if isinstance(arg, (list, tuple)):
        return _convert_items(_arg_to_async, arg)
    return arg


def _to_async(args: tuple[Any, ...] | list[Any], kwargs: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
    return [_arg_to_async(arg) for arg in args], {k: _arg_to_async(v) for k, v in kwargs.items()}


def _to_sync(tloop: ThreadLoop, result: Any) -> Any:
    if isinstance(result, node.Node):
        return SyncNode(tloop, result)
    if isinstance(result, (list, tuple)):
        return _convert_items(functools.partial(_to_sync, tloop), result)
    if isinstance(result, server.event_generator.EventGenerator):
        return EventGenerator(tloop, result)
    if isinstance(result, subscription.Subscription):
        return Subscription(tloop, result)
    return result


_IsOwned = bool


def init_tloop(tloop: ThreadLoop | None, sync_wrapper_timeout: float | None) -> tuple[_IsOwned, ThreadLoop]:
    if tloop:
        return False, tloop
    tloop = ThreadLoop(sync_wrapper_timeout)
    tloop.start()
    return True, tloop


def syncmethod(func: Callable[_P, _R]) -> Callable[_P, _R]:
    """
    decorator for sync methods
    """

    @functools.wraps(func)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        sync_obj: Any = args[0]
        aio_args, aio_kwargs = _to_async(args[1:], kwargs)
        aio_func = getattr(sync_obj.aio_obj, func.__name__)
        result = sync_obj.tloop.post(aio_func(*aio_args, **aio_kwargs))
        return _to_sync(sync_obj.tloop, result)

    return wrapper


def sync_wrapper(aio_func: Callable[..., Any]) -> Callable[..., Any]:
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if not args:
            raise RuntimeError("first argument of function must a ThreadLoop object")
        if isinstance(args[0], ThreadLoop):
            tloop = args[0]
            args = args[1:]
        elif hasattr(args[0], "tloop"):
            tloop = args[0].tloop
        else:
            raise RuntimeError("first argument of function must a ThreadLoop object")
        aio_args, aio_kwargs = _to_async(args, kwargs)
        result = tloop.post(aio_func(*aio_args, **aio_kwargs))
        return _to_sync(tloop, result)

    return wrapper


def syncfunc(aio_func: Callable[..., Any]) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]:
    """
    decorator for sync function
    """

    def decorator(func: Callable[_P, _R]) -> Callable[_P, _R]:
        return functools.wraps(func)(sync_wrapper(aio_func))

    return decorator


def sync_uaclient_method(aio_func: Callable[..., Any]) -> Callable[[Client], functools.partial[Any]]:
    """
    Usage:

    ```python
    from asyncua.client.ua_client import UaClient
    from asyncua.sync import Client

    with Client('otp.tcp://localhost') as client:
        read_attributes = sync_uaclient_method(UaClient.read_attributes)(client)
        results = read_attributes(...)
        ...
    ```
    """

    def sync_method(client: Client) -> functools.partial[Any]:
        uaclient = client.aio_obj.uaclient
        return functools.partial(sync_wrapper(aio_func), client.tloop, uaclient)

    return sync_method


def sync_async_client_method(aio_func: Callable[..., Any]) -> Callable[[Client], functools.partial[Any]]:
    """
    Usage:

    ```python
    from asyncua.client import Client as AsyncClient
    from asyncua.sync import Client

    with Client('otp.tcp://localhost') as client:
        read_attributes = sync_async_client_method(AsyncClient.read_attributes)(client)
        results = read_attributes(...)
        ...
    ```
    """

    def sync_method(client: Client) -> functools.partial[Any]:
        return functools.partial(sync_wrapper(aio_func), client.tloop, client)

    return sync_method


@syncfunc(aio_func=common.methods.call_method_full)
def call_method_full(parent: SyncNode, methodid: ua.NodeId, *args: Any) -> ua.CallMethodResult: ...


@syncfunc(aio_func=ua_utils.data_type_to_variant_type)
def data_type_to_variant_type(dtype_node: SyncNode) -> ua.VariantType: ...


@syncfunc(aio_func=copy_node_util.copy_node)
def copy_node(
    parent: SyncNode, node: SyncNode, nodeid: ua.NodeId | None = None, recursive: bool = True
) -> list[SyncNode]: ...


@syncfunc(aio_func=instantiate_util.instantiate)
def instantiate(
    parent: SyncNode,
    node_type: SyncNode,
    nodeid: ua.NodeId | None = None,
    bname: ua.QualifiedName | None = None,
    dname: ua.LocalizedText | None = None,
    ns: int = 0,
    instantiate_optional: bool = True,
) -> list[SyncNode]: ...


class DataChangeNotificationHandler(Protocol):
    def datachange_notification(self, node: SyncNode, val: Any, data: subscription.DataChangeNotif) -> None: ...


class EventNotificationHandler(Protocol):
    def event_notification(self, event: Event) -> None: ...


class StatusChangeNotificationHandler(Protocol):
    def status_change_notification(self, status: ua.StatusChangeNotification) -> None: ...


SubscriptionHandler = DataChangeNotificationHandler | EventNotificationHandler | StatusChangeNotificationHandler


class _SubHandler:
    def __init__(self, tloop: ThreadLoop, sync_handler: SubscriptionHandler) -> None:
        self.tloop: ThreadLoop = tloop
        self.sync_handler: Any = sync_handler

    def datachange_notification(self, node: node.Node, val: Any, data: subscription.DataChangeNotif) -> None:
        self.sync_handler.datachange_notification(SyncNode(self.tloop, node), val, data)

    def event_notification(self, event: Event) -> None:
        self.sync_handler.event_notification(event)

    def status_change_notification(self, status: ua.StatusChangeNotification) -> None:
        self.sync_handler.status_change_notification(status)


def _wrap_handler(tloop: ThreadLoop, handler: SubscriptionHandler | None) -> _SubHandler | None:
    return _SubHandler(tloop, handler) if handler is not None else None


class Client:
    """
    Sync Client, see doc for async Client
    the sync client has one extra parameter: sync_wrapper_timeout.
    if no ThreadLoop is provided this timeout is used to define how long the sync wrapper
    waits for an async call to return. defualt is 120s and hopefully should fit most applications
    """

    def __init__(
        self,
        url: str,
        timeout: float = 4,
        tloop: ThreadLoop | None = None,
        sync_wrapper_timeout: float | None = 120,
        watchdog_intervall: float = 1.0,
    ) -> None:
        self.close_tloop, self.tloop = init_tloop(tloop, sync_wrapper_timeout)
        try:
            self.aio_obj: client.Client = client.Client(url, timeout, watchdog_intervall)
            self.nodes: Shortcuts = Shortcuts(self.tloop, self.aio_obj.uaclient.session)
        except Exception:
            self._stop_own_tloop()
            raise

    def _stop_own_tloop(self) -> None:
        if self.close_tloop:
            self.tloop.stop()

    def __str__(self) -> str:
        return "Sync" + self.aio_obj.__str__()

    __repr__ = __str__

    @property
    def application_uri(self) -> str:
        return self.aio_obj.application_uri

    @application_uri.setter
    def application_uri(self, value: str) -> None:
        self.aio_obj.application_uri = value

    @property
    def session_id(self) -> ua.NodeId | None:
        return self.aio_obj.session_id

    @syncmethod
    def connect(
        self,
        *,
        auto_reconnect: bool | None = None,
        reconnect_max_delay: float | None = None,
        reconnect_request_timeout: float | None = None,
    ) -> None: ...

    def disconnect(self) -> None:
        try:
            self.tloop.post(self.aio_obj.disconnect())
        finally:
            self._stop_own_tloop()

    @syncmethod
    def connect_sessionless(self) -> None: ...

    def disconnect_sessionless(self) -> None:
        try:
            self.tloop.post(self.aio_obj.disconnect_sessionless())
        finally:
            self._stop_own_tloop()

    @syncmethod
    def connect_socket(self) -> None: ...

    def disconnect_socket(self) -> None:
        try:
            self.aio_obj.disconnect_socket()
        finally:
            self._stop_own_tloop()

    def set_user(self, username: str) -> None:
        self.aio_obj.set_user(username)

    def set_password(self, pwd: str) -> None:
        self.aio_obj.set_password(pwd)

    def set_locale(self, locale: Sequence[str]) -> None:
        self.aio_obj.set_locale(locale)

    def set_max_concurrent_requests(self, max_concurrent_requests: int) -> None:
        self.aio_obj.set_max_concurrent_requests(max_concurrent_requests)

    @syncmethod
    def load_private_key(
        self, path: bytes | str | Path, password: str | bytes | None = None, extension: str | None = None
    ) -> None: ...

    @syncmethod
    def load_client_certificate(self, path: bytes | str | Path, extension: str | None = None) -> None: ...

    @syncmethod
    def setup_self_signed_certificate(
        self,
        key_file: Path,
        cert_file: Path,
        subject_attrs: dict[str, str] | None = None,
        extended: list[x509.ObjectIdentifier] | None = None,
        host_name: str | None = None,
    ) -> tuple[Path, Path]: ...

    @syncmethod
    def load_client_chain(self, certs: Iterable[uacrypto.CertProperties]) -> None: ...

    @syncmethod
    def load_type_definitions(
        self, nodes: list[SyncNode] | None = None
    ) -> tuple[list[StructGenerator], dict[str, Any]]: ...

    @syncmethod
    def load_data_type_definitions(
        self, node: SyncNode | None = None, overwrite_existing: bool = False
    ) -> dict[str, type[Any]]: ...

    @syncmethod
    def get_namespace_array(self) -> list[str]: ...

    @syncmethod
    def set_security(
        self,
        policy: type[security_policies.SecurityPolicy],
        certificate: str | uacrypto.CertProperties | bytes | Path,
        private_key: str | uacrypto.CertProperties | bytes | Path,
        private_key_password: str | bytes | None = None,
        server_certificate: str | uacrypto.CertProperties | bytes | Path | None = None,
        mode: ua.MessageSecurityMode = ua.MessageSecurityMode.SignAndEncrypt,
        certificate_chain: Sequence[str | uacrypto.CertProperties | bytes | Path] | None = None,
    ) -> None: ...

    @syncmethod
    def set_security_string(self, string: str) -> None: ...

    @syncmethod
    def load_enums(self) -> dict[str, type[Any]]: ...

    def create_subscription(
        self,
        period: float,
        handler: SubscriptionHandler | None = None,
        publishing: bool = True,
        *,
        queue_maxsize: int = 1000,
    ) -> Subscription:
        wrapped = _wrap_handler(self.tloop, handler)
        aio_sub = self.tloop.post(
            self.aio_obj.create_subscription(period, wrapped, publishing, queue_maxsize=queue_maxsize)
        )
        return Subscription(self.tloop, aio_sub)

    def create_subscription_with_params(
        self,
        params: ua.CreateSubscriptionParameters,
        handler: SubscriptionHandler | None = None,
        *,
        queue_maxsize: int = 1000,
    ) -> Subscription:
        wrapped = _wrap_handler(self.tloop, handler)
        aio_sub = self.tloop.post(
            self.aio_obj.create_subscription_with_params(params, wrapped, queue_maxsize=queue_maxsize)
        )
        return Subscription(self.tloop, aio_sub)

    @syncmethod
    def get_event_filter(
        self, evtypes: Sequence[ua.NodeId], where_clause_generation: bool = True
    ) -> ua.EventFilter: ...

    @syncmethod
    def get_default_event_filter(
        self, evtypes: Sequence[ua.NodeId], where_clause_generation: bool = True
    ) -> ua.EventFilter: ...

    def get_subscription_revised_params(
        self, params: ua.CreateSubscriptionParameters, results: ua.CreateSubscriptionResult
    ) -> ua.ModifySubscriptionParameters | None:
        return self.aio_obj.get_subscription_revised_params(params, results)

    @syncmethod
    def delete_subscriptions(self, subscription_ids: Iterable[int]) -> list[ua.StatusCode]: ...

    @syncmethod
    def get_namespace_index(self, uri: str) -> int: ...

    def get_node(self, nodeid: ua.NodeId) -> SyncNode:
        return SyncNode(self.tloop, self.aio_obj.get_node(nodeid))

    def get_node_from_string(self, nodeid: str) -> SyncNode:
        return SyncNode(self.tloop, self.aio_obj.get_node_from_string(nodeid))

    def get_root_node(self) -> SyncNode:
        return SyncNode(self.tloop, self.aio_obj.get_root_node())

    @staticmethod
    def find_endpoint(
        endpoints: Iterable[ua.EndpointDescription], security_mode: ua.MessageSecurityMode, policy_uri: str
    ) -> ua.EndpointDescription:
        return client.Client.find_endpoint(endpoints, security_mode, policy_uri)

    def get_objects_node(self) -> SyncNode:
        return SyncNode(self.tloop, self.aio_obj.get_objects_node())

    def get_server_node(self) -> SyncNode:
        return SyncNode(self.tloop, self.aio_obj.get_server_node())

    @syncmethod
    def connect_and_get_server_endpoints(self) -> list[ua.EndpointDescription]: ...

    @syncmethod
    def connect_and_find_servers(self) -> list[ua.ApplicationDescription]: ...

    @syncmethod
    def connect_and_find_servers_on_network(self) -> ua.FindServersOnNetworkResult: ...

    @syncmethod
    def send_hello(self) -> None: ...

    @syncmethod
    def open_secure_channel(self, renew: bool = False) -> None: ...

    @syncmethod
    def close_secure_channel(self) -> None: ...

    @syncmethod
    def get_endpoints(self) -> list[ua.EndpointDescription]: ...

    @syncmethod
    def register_server(
        self,
        server: Server,
        discovery_configuration: ua.DiscoveryConfiguration | None = None,
    ) -> None: ...

    @syncmethod
    def unregister_server(
        self,
        server: Server,
        discovery_configuration: ua.DiscoveryConfiguration | None = None,
    ) -> None: ...

    @syncmethod
    def find_servers(self, uris: Iterable[str] | None = None) -> list[ua.ApplicationDescription]: ...

    @syncmethod
    def find_servers_on_network(self) -> ua.FindServersOnNetworkResult: ...

    @syncmethod
    def create_session(self) -> ua.CreateSessionResult: ...

    @syncmethod
    def check_connection(self) -> None: ...

    def server_policy(self, token_type: ua.UserTokenType) -> ua.UserTokenPolicy:
        return self.aio_obj.server_policy(token_type)

    @syncmethod
    def activate_session(
        self,
        username: str | None = None,
        password: str | None = None,
        certificate: x509.Certificate | None = None,
    ) -> ua.ActivateSessionResult: ...

    def build_activate_session_parameters(
        self,
        session: UaSession | None = None,
        *,
        username: str | None = None,
        password: str | None = None,
        certificate: x509.Certificate | None = None,
    ) -> ua.ActivateSessionParameters:
        """Build activation parameters for the given session or the default session."""
        return self.aio_obj.build_activate_session_parameters(
            session, username=username, password=password, certificate=certificate
        )

    @syncmethod
    def close_session(self) -> None: ...

    def get_keepalive_count(self, period: float) -> int:
        return self.aio_obj.get_keepalive_count(period)

    @syncmethod
    def delete_nodes(
        self, nodes: Sequence[SyncNode], recursive: bool = False
    ) -> tuple[list[SyncNode], list[ua.StatusCode]]: ...

    @syncmethod
    def import_xml(
        self, path: str | Path, strict_mode: bool = True, auto_load_definitions: bool = True
    ) -> list[ua.NodeId]: ...

    @syncmethod
    def import_xml_string(
        self, xml: str, strict_mode: bool = True, auto_load_definitions: bool = True
    ) -> list[ua.NodeId]: ...

    @syncmethod
    def export_xml(self, nodes: Iterable[SyncNode], path: str, export_values: bool = False) -> None: ...

    @syncmethod
    def register_namespace(self, uri: str) -> int: ...

    @syncmethod
    def register_nodes(self, nodes: Sequence[SyncNode]) -> list[SyncNode]: ...

    @syncmethod
    def unregister_nodes(self, nodes: Sequence[SyncNode]) -> None: ...

    @syncmethod
    def read_attributes(
        self, nodes: Sequence[SyncNode], attr: ua.AttributeIds = ua.AttributeIds.Value
    ) -> list[ua.DataValue]: ...

    @syncmethod
    def read_values(self, nodes: Sequence[SyncNode]) -> list[Any]: ...

    @syncmethod
    def write_values(self, nodes: Sequence[SyncNode], values: Iterable[Any]) -> None: ...

    get_values = read_values
    set_values = write_values

    @syncmethod
    def try_write_values(self, nodes: Sequence[SyncNode], values: Iterable[Any]) -> list[ua.StatusCode]: ...

    @syncmethod
    def write_data_values(self, nodes: Sequence[SyncNode], values: Sequence[ua.DataValue]) -> None: ...

    @syncmethod
    def try_write_data_values(
        self, nodes: Sequence[SyncNode], values: Sequence[ua.DataValue]
    ) -> list[ua.StatusCode]: ...

    @syncmethod
    def browse_nodes(self, nodes: Sequence[SyncNode]) -> list[tuple[SyncNode, ua.BrowseResult]]: ...

    @syncmethod
    def translate_browsepaths(
        self, starting_node: ua.NodeId, relative_paths: Sequence[ua.RelativePath]
    ) -> list[ua.BrowsePathResult]: ...

    def __enter__(self) -> Self:
        try:
            self.connect()
        except Exception as ex:
            self.disconnect()
            raise ex
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc_value: BaseException | None, traceback: TracebackType | None
    ) -> None:
        self.disconnect()


class RCClient(Client):
    """Sync wrapper for `client.reverse_connect.RCClient`.

    If you just want a single reverse-connect client or you are ok with starting the RC server for each client
    connection, instantiate with `client.reverse_connect.RCServer`: `RCClient(RCServer(host, port), ...)`.
    If you want to use a single server to create multiple clients, use `SyncRCServer`.
    """

    def __init__(
        self,
        rc_server: client.reverse_connect.RCServer,
        *,
        rc_timeout: float | None = 30.0,
        timeout: float = 4,
        tloop: ThreadLoop | None = None,
        sync_wrapper_timeout: float | None = 120,
        watchdog_intervall: float = 1.0,
    ) -> None:
        self.close_tloop, self.tloop = init_tloop(tloop, sync_wrapper_timeout)
        try:
            self.aio_obj = client.reverse_connect.RCClient(
                rc_server, rc_timeout=rc_timeout, timeout=timeout, watchdog_intervall=watchdog_intervall
            )
            self.nodes: Shortcuts = Shortcuts(self.tloop, self.aio_obj.uaclient.session)
        except Exception:
            self._stop_own_tloop()
            raise


class SyncRCServer:
    def __init__(
        self,
        host: str,
        port: int,
        *,
        tloop: ThreadLoop | None = None,
        sync_wrapper_timeout: float | None = 120,
        rc_validation_hook: client.reverse_connect.RCValidateHook | None = None,
        slow_connection_timeout: float | None = None,
        reuse_address: bool | None = None,
    ) -> None:
        self.close_tloop, self.tloop = init_tloop(tloop, sync_wrapper_timeout)
        try:
            self.aio_obj = client.reverse_connect.RCServer(
                host,
                port,
                rc_validation_hook=rc_validation_hook,
                slow_connection_timeout=slow_connection_timeout,
                reuse_address=reuse_address,
            )
        except Exception:
            self._stop_own_tloop()
            raise

    def _stop_own_tloop(self) -> None:
        if self.close_tloop:
            self.tloop.stop()

    @property
    def is_listening(self) -> bool:
        return self.aio_obj.is_listening

    @syncmethod
    def start(self) -> None: ...

    def stop(self) -> None:
        try:
            self.tloop.post(self.aio_obj.stop())
        finally:
            if self.close_tloop:
                self.tloop.stop()

    @syncmethod
    def next_rc(self) -> client.reverse_connect.ReverseConnection: ...

    def create_client(
        self, *, rc_timeout: float | None = 30.0, timeout: float = 4, watchdog_intervall: float = 1.0
    ) -> RCClient:
        return RCClient(
            self.aio_obj,
            tloop=self.tloop,
            rc_timeout=rc_timeout,
            timeout=timeout,
            watchdog_intervall=watchdog_intervall,
        )

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc_value: BaseException | None, traceback: TracebackType | None
    ) -> None:
        self.stop()


class Shortcuts:
    root: SyncNode
    objects: SyncNode
    server: SyncNode
    base_object_type: SyncNode
    base_data_type: SyncNode
    base_event_type: SyncNode
    base_variable_type: SyncNode
    folder_type: SyncNode
    enum_data_type: SyncNode
    option_set_type: SyncNode
    types: SyncNode
    data_types: SyncNode
    event_types: SyncNode
    reference_types: SyncNode
    variable_types: SyncNode
    object_types: SyncNode
    namespace_array: SyncNode
    namespaces: SyncNode
    opc_binary: SyncNode
    base_structure_type: SyncNode
    base_union_type: SyncNode
    server_state: SyncNode
    service_level: SyncNode
    HasComponent: SyncNode
    HasProperty: SyncNode
    Organizes: SyncNode
    HasEncoding: SyncNode

    def __init__(self, tloop: ThreadLoop, aio_server: AbstractSession) -> None:
        self.tloop: ThreadLoop = tloop
        self.aio_obj: shortcuts.Shortcuts = shortcuts.Shortcuts(aio_server)
        for k, v in self.aio_obj.__dict__.items():
            setattr(self, k, SyncNode(self.tloop, v))


class Server:
    """
    Sync Server, see doc for async Server
    the sync server has one extra parameter: sync_wrapper_timeout.
    if no ThreadLoop is provided this timeout is used to define how long the sync wrapper
    waits for an async call to return. defualt is 120s and hopefully should fit most applications
    """

    def __init__(
        self,
        shelf_file: Path | None = None,
        tloop: ThreadLoop | None = None,
        sync_wrapper_timeout: float | None = 120,
        user_manager: UserManager | None = None,
    ) -> None:
        self.close_tloop, self.tloop = init_tloop(tloop, sync_wrapper_timeout)
        try:
            self.aio_obj: server.Server = server.Server(user_manager=user_manager)
            self.tloop.post(self.aio_obj.init(shelf_file))
            self.nodes: Shortcuts = Shortcuts(self.tloop, self.aio_obj.iserver.isession)
        except Exception:
            self._stop_own_tloop()
            raise

    def _stop_own_tloop(self) -> None:
        if self.close_tloop:
            self.tloop.stop()

    def __str__(self) -> str:
        return "Sync" + self.aio_obj.__str__()

    __repr__ = __str__

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc_value: BaseException | None, traceback: TracebackType | None
    ) -> None:
        self.stop()

    @syncmethod
    def load_certificate(self, path_or_content: str | bytes | Path, format: str | None = None) -> None: ...

    @syncmethod
    def load_private_key(
        self, path_or_content: str | Path | bytes, password: str | bytes | None = None, format: str | None = None
    ) -> None: ...

    def set_endpoint(self, url: str) -> None:
        return self.aio_obj.set_endpoint(url)

    def set_server_name(self, name: str) -> None:
        return self.aio_obj.set_server_name(name)

    def get_application_uri(self) -> str:
        return self.aio_obj.get_application_uri()

    @syncmethod
    def set_application_uri(self, uri: str) -> None: ...

    def set_security_policy(
        self, security_policy: list[ua.SecurityPolicyType], permission_ruleset: PermissionRuleset | None = None
    ) -> None:
        return self.aio_obj.set_security_policy(security_policy, permission_ruleset)

    def set_security_IDs(self, policy_ids: list[str]) -> None:
        return self.aio_obj.set_security_IDs(policy_ids)

    def set_identity_tokens(self, tokens: list[type]) -> None:
        return self.aio_obj.set_identity_tokens(tokens)

    def disable_clock(self, val: bool = True) -> None:
        return self.aio_obj.disable_clock(val)

    @syncmethod
    def enable_diagnostics(self) -> None: ...

    @syncmethod
    def disable_diagnostics(self) -> None: ...

    @syncmethod
    def register_namespace(self, uri: str) -> int: ...

    @syncmethod
    def get_namespace_array(self) -> list[str]: ...

    @syncmethod
    def start(self) -> None: ...

    def stop(self) -> None:
        try:
            self.tloop.post(self.aio_obj.stop())
        finally:
            self._stop_own_tloop()

    def link_method(self, node: SyncNode, callback: Callable[..., Any]) -> None:
        return self.aio_obj.link_method(node.aio_obj, callback)

    @syncmethod
    def get_event_generator(
        self, etype: ua.NodeId = ua.NodeIds.BaseEventType, emitting_node: ua.NodeId = ua.NodeIds.Server
    ) -> EventGenerator: ...

    @syncmethod
    def get_event_generator_from_event(
        self, event: BaseEvent, emitting_node: ua.NodeId = ua.NodeIds.Server
    ) -> EventGenerator: ...

    def get_node(self, nodeid: ua.NodeId) -> SyncNode:
        return SyncNode(self.tloop, self.aio_obj.get_node(nodeid))

    def get_node_from_string(self, nodeid: str) -> SyncNode:
        return SyncNode(self.tloop, self.aio_obj.get_node_from_string(nodeid))

    @syncmethod
    def import_xml(
        self, path: str | Path, strict_mode: bool = True, auto_load_definitions: bool = True
    ) -> list[ua.NodeId]: ...

    @syncmethod
    def import_xml_string(
        self, xml: str, strict_mode: bool = True, auto_load_definitions: bool = True
    ) -> list[ua.NodeId]: ...

    @syncmethod
    def get_namespace_index(self, uri: str) -> int: ...

    @syncmethod
    def load_enums(self) -> dict[str, type[Any]]: ...

    @syncmethod
    def load_type_definitions(
        self, nodes: list[SyncNode] | None = None
    ) -> tuple[list[StructGenerator], dict[str, Any]]: ...

    @syncmethod
    def load_data_type_definitions(self, node: SyncNode | None = None) -> dict[str, type[Any]]: ...

    @syncmethod
    def write_attribute_value(
        self, nodeid: ua.NodeId, datavalue: ua.DataValue, attr: ua.AttributeIds = ua.AttributeIds.Value
    ) -> None: ...

    def set_attribute_value_callback(
        self,
        nodeid: ua.NodeId,
        callback: Callable[[ua.NodeId, ua.AttributeIds], ua.DataValue],
        attr: ua.AttributeIds = ua.AttributeIds.Value,
    ) -> None:
        self.aio_obj.set_attribute_value_callback(nodeid, callback, attr)

    def create_subscription(
        self, period: float, handler: SubscriptionHandler | None = None, *, queue_maxsize: int = 1000
    ) -> Subscription:
        wrapped = _wrap_handler(self.tloop, handler)
        aio_sub = self.tloop.post(self.aio_obj.create_subscription(period, wrapped, queue_maxsize=queue_maxsize))
        return Subscription(self.tloop, aio_sub)

    def create_subscription_with_params(
        self,
        params: ua.CreateSubscriptionParameters,
        handler: SubscriptionHandler | None = None,
        *,
        queue_maxsize: int = 1000,
    ) -> Subscription:
        wrapped = _wrap_handler(self.tloop, handler)
        aio_sub = self.tloop.post(
            self.aio_obj.create_subscription_with_params(params, wrapped, queue_maxsize=queue_maxsize)
        )
        return Subscription(self.tloop, aio_sub)

    @syncmethod
    def get_event_filter(
        self, evtypes: Sequence[ua.NodeId], where_clause_generation: bool = True
    ) -> ua.EventFilter: ...

    @syncmethod
    def get_default_event_filter(
        self, evtypes: Sequence[ua.NodeId], where_clause_generation: bool = True
    ) -> ua.EventFilter: ...

    def get_root_node(self) -> SyncNode:
        return SyncNode(self.tloop, self.aio_obj.get_root_node())

    def get_objects_node(self) -> SyncNode:
        return SyncNode(self.tloop, self.aio_obj.get_objects_node())

    def allow_remote_admin(self, allow: bool) -> None:
        self.aio_obj.allow_remote_admin(allow)

    def set_match_discovery_endpoint_url(self, match_discovery_endpoint_url: bool) -> None:
        self.aio_obj.set_match_discovery_endpoint_url(match_discovery_endpoint_url)

    def set_match_discovery_client_ip(self, match_discovery_client_ip: bool) -> None:
        self.aio_obj.set_match_discovery_client_ip(match_discovery_client_ip)

    def set_force_server_timestamp(self, force_server_timestamp: bool) -> None:
        self.aio_obj.set_force_server_timestamp(force_server_timestamp)

    def set_enforce_value_rank(self, enforce_value_rank: bool) -> None:
        self.aio_obj.set_enforce_value_rank(enforce_value_rank)

    def set_certificate_validator(self, validator: validator.CertificateValidatorMethod) -> None:
        self.aio_obj.set_certificate_validator(validator)

    @syncmethod
    def set_build_info(
        self,
        product_uri: str,
        manufacturer_name: str,
        product_name: str,
        software_version: str,
        build_number: str,
        build_date: datetime,
    ) -> None: ...

    @syncmethod
    def find_servers(self, uris: list[str] | None = None) -> list[ua.ApplicationDescription]: ...

    @syncmethod
    def register_to_discovery(
        self,
        url: str = "opc.tcp://localhost:4840",
        period: int = 60,
        discovery_configuration: ua.DiscoveryConfiguration | None = None,
    ) -> None: ...

    @syncmethod
    def unregister_from_discovery(
        self, url: str = "opc.tcp://localhost:4840", discovery_configuration: ua.DiscoveryConfiguration | None = None
    ) -> None: ...

    @syncmethod
    def get_endpoints(self) -> list[ua.EndpointDescription]: ...

    @syncmethod
    def create_custom_data_type(
        self,
        ns: int,
        name: str,
        basetype: ua.NodeId = ua.NodeIds.BaseDataType,
        properties: list[tuple[Any, ...]] | None = None,
        description: str | None = None,
    ) -> SyncNode: ...

    @syncmethod
    def create_custom_event_type(
        self,
        ns: int,
        name: str,
        basetype: ua.NodeId = ua.NodeIds.BaseEventType,
        properties: list[tuple[Any, ...]] | None = None,
    ) -> SyncNode: ...

    @syncmethod
    def create_custom_object_type(
        self,
        ns: int,
        name: str,
        basetype: ua.NodeId = ua.NodeIds.BaseObjectType,
        properties: list[tuple[Any, ...]] | None = None,
        variables: list[tuple[Any, ...]] | None = None,
        methods: list[tuple[Any, ...]] | None = None,
    ) -> SyncNode: ...

    @syncmethod
    def create_custom_variable_type(
        self,
        ns: int,
        name: str,
        basetype: ua.NodeId = ua.NodeIds.BaseVariableType,
        properties: list[tuple[Any, ...]] | None = None,
        variables: list[tuple[Any, ...]] | None = None,
        methods: list[tuple[Any, ...]] | None = None,
    ) -> SyncNode: ...

    @syncmethod
    def export_xml(self, nodes: Iterable[SyncNode], path: str, export_values: bool = False) -> None: ...

    @syncmethod
    def export_xml_by_ns(
        self, path: str, namespaces: list[str | int] | None = None, export_values: bool = False
    ) -> None: ...

    @syncmethod
    def delete_nodes(
        self, nodes: Sequence[SyncNode], recursive: bool = False
    ) -> tuple[list[SyncNode], list[ua.StatusCode]]: ...

    @syncmethod
    def historize_node_data_change(
        self, node: SyncNode, period: timedelta | None = timedelta(days=7), count: int = 0
    ) -> None: ...

    @syncmethod
    def dehistorize_node_data_change(self, node: SyncNode) -> None: ...

    @syncmethod
    def historize_node_event(
        self, node: SyncNode, period: timedelta | None = timedelta(days=7), count: int = 0
    ) -> None: ...

    @syncmethod
    def dehistorize_node_event(self, node: SyncNode) -> None: ...

    def subscribe_server_callback(self, event: CallbackType, handle: Callable[..., Any]) -> None:
        self.aio_obj.subscribe_server_callback(event, handle)

    def unsubscribe_server_callback(self, event: CallbackType, handle: Callable[..., Any]) -> None:
        self.aio_obj.unsubscribe_server_callback(event, handle)

    def read_attribute_value(self, nodeid: ua.NodeId, attr: int = ua.AttributeIds.Value) -> ua.DataValue:
        return self.aio_obj.read_attribute_value(nodeid, attr)

    @syncmethod
    def read_attributes(
        self, nodes: Sequence[SyncNode], attr: ua.AttributeIds = ua.AttributeIds.Value
    ) -> list[ua.DataValue]: ...

    def set_attribute_value_setter(
        self,
        nodeid: ua.NodeId,
        setter: Callable[[NodeData, ua.AttributeIds, ua.DataValue], None],
        attr: ua.AttributeIds = ua.AttributeIds.Value,
    ) -> None:
        self.aio_obj.set_attribute_value_setter(nodeid, setter, attr)


class EventGenerator:
    def __init__(self, tloop: ThreadLoop, aio_evgen: server.event_generator.EventGenerator) -> None:
        self.aio_obj: server.event_generator.EventGenerator = aio_evgen
        self.tloop: ThreadLoop = tloop

    @property
    def event(self) -> Event:
        return self.aio_obj.event

    def trigger(
        self, time_attr: datetime | None = None, message: str | None = None, subscription_id: int | None = None
    ) -> None:
        return self.tloop.post(self.aio_obj.trigger(time_attr, message, subscription_id))


def new_node(sync_node: SyncNode, nodeid: ua.NodeId) -> SyncNode:
    """
    given a sync node, create a new SyncNode with the given nodeid
    """
    return SyncNode(sync_node.tloop, node.Node(sync_node.aio_obj.session, nodeid))


class SyncNode:
    def __init__(self, tloop: ThreadLoop, aio_node: node.Node) -> None:
        self.aio_obj: node.Node = aio_node
        self.tloop: ThreadLoop = tloop

    def __eq__(self, other: object) -> bool:
        return other is not None and isinstance(other, SyncNode) and self.aio_obj == other.aio_obj

    def __ne__(self, other: object) -> bool:
        return not self.__eq__(other)

    def __str__(self) -> str:
        return self.aio_obj.__str__()

    def __repr__(self) -> str:
        return "Sync" + self.aio_obj.__repr__()

    def __hash__(self) -> int:
        return self.aio_obj.__hash__()

    @property
    def nodeid(self) -> ua.NodeId:
        return self.aio_obj.nodeid

    @nodeid.setter
    def nodeid(self, value: ua.NodeId) -> None:
        self.aio_obj.nodeid = value

    @syncmethod
    def read_type_definition(self) -> ua.NodeId | None: ...

    @syncmethod
    def get_parent(self) -> SyncNode | None: ...

    @syncmethod
    def read_node_class(self) -> ua.NodeClass: ...

    @syncmethod
    def read_attribute(
        self,
        attr: ua.AttributeIds,
        indexrange: str | None = None,
        raise_on_bad_status: bool = True,
    ) -> ua.DataValue: ...

    @syncmethod
    def write_attribute(
        self,
        attributeid: ua.AttributeIds,
        datavalue: ua.DataValue,
        indexrange: str | None = None,
    ) -> None: ...

    @syncmethod
    def read_browse_name(self) -> ua.QualifiedName: ...

    @syncmethod
    def read_display_name(self) -> ua.LocalizedText: ...

    @syncmethod
    def read_data_type(self) -> ua.NodeId: ...

    @syncmethod
    def read_array_dimensions(self) -> list[int]: ...

    @syncmethod
    def read_value_rank(self) -> int: ...

    @syncmethod
    def delete(self, delete_references: bool = True, recursive: bool = False) -> list[SyncNode]: ...

    @syncmethod
    def get_children(
        self,
        refs: ua.NodeId = ua.NodeIds.HierarchicalReferences,
        nodeclassmask: ua.NodeClass = ua.NodeClass.Unspecified,
    ) -> list[SyncNode]: ...

    @syncmethod
    def get_properties(self) -> list[SyncNode]: ...

    @syncmethod
    def get_children_descriptions(
        self,
        refs: ua.NodeId = ua.NodeIds.HierarchicalReferences,
        nodeclassmask: ua.NodeClass = ua.NodeClass.Unspecified,
        includesubtypes: bool = True,
        result_mask: ua.BrowseResultMask = ua.BrowseResultMask.All,
    ) -> list[ua.ReferenceDescription]: ...

    @syncmethod
    def get_user_access_level(self) -> set[ua.AccessLevel]: ...

    @syncmethod
    def get_child(self, path: ua.RelativePath) -> SyncNode: ...

    @syncmethod
    def get_child_from_string(self, path: str) -> SyncNode: ...

    @syncmethod
    def read_raw_history(
        self,
        starttime: datetime | None = None,
        endtime: datetime | None = None,
        numvalues: int = 0,
        return_bounds: bool = True,
    ) -> list[ua.DataValue]: ...

    @syncmethod
    def history_read(
        self,
        details: ua.ReadRawModifiedDetails,
        continuation_point: bytes | None = None,
    ) -> ua.HistoryReadResult: ...

    @syncmethod
    def read_event_history(
        self,
        starttime: datetime | None = None,
        endtime: datetime | None = None,
        numvalues: int = 0,
        evtypes: Sequence[ua.NodeId] = (ua.NodeIds.BaseEventType,),
    ) -> list[Event]: ...

    @syncmethod
    def read_event_history_with_filter(
        self,
        evfilter: ua.EventFilter,
        starttime: datetime | None = None,
        endtime: datetime | None = None,
        numvalues: int = 0,
    ) -> list[Event]: ...

    @syncmethod
    def history_read_events(self, details: ua.ReadEventDetails) -> ua.HistoryReadResult: ...

    @syncmethod
    def set_modelling_rule(self, mandatory: bool) -> None: ...

    @syncmethod
    def remove_modelling_rule(self) -> None: ...

    @syncmethod
    def add_variable(
        self,
        ns: int,
        name: str,
        value: Any,
        varianttype: ua.VariantType | None = None,
        datatype: ua.NodeId | None = None,
    ) -> SyncNode: ...

    @syncmethod
    def add_variable_with_id(
        self, nodeid: ua.NodeId, bname: ua.QualifiedName, value: ua.Variant, datatype: ua.NodeId | None = None
    ) -> SyncNode: ...

    @syncmethod
    def add_property(
        self,
        ns: int,
        name: str,
        value: Any,
        varianttype: ua.VariantType | None = None,
        datatype: ua.NodeId | None = None,
    ) -> SyncNode: ...

    @syncmethod
    def add_property_with_id(
        self, nodeid: ua.NodeId, bname: ua.QualifiedName, value: ua.Variant, datatype: ua.NodeId | None = None
    ) -> SyncNode: ...

    @syncmethod
    def add_object(
        self, ns: int, name: str, objecttype: ua.NodeId | None = None, instantiate_optional: bool = True
    ) -> SyncNode: ...

    @syncmethod
    def add_object_with_id(
        self,
        nodeid: ua.NodeId,
        bname: ua.QualifiedName,
        objecttype: ua.NodeId | None = None,
        instantiate_optional: bool = True,
    ) -> SyncNode: ...

    @syncmethod
    def add_object_type(self, ns: int, name: str) -> SyncNode: ...

    @syncmethod
    def add_object_type_with_id(self, nodeid: ua.NodeId, bname: ua.QualifiedName) -> SyncNode: ...

    @syncmethod
    def add_variable_type(self, ns: int, name: str, datatype: ua.NodeId) -> SyncNode: ...

    @syncmethod
    def add_variable_type_with_id(
        self, nodeid: ua.NodeId, bname: ua.QualifiedName, datatype: ua.NodeId
    ) -> SyncNode: ...

    @syncmethod
    def add_folder(self, ns: int, name: str) -> SyncNode: ...

    @syncmethod
    def add_folder_with_id(self, nodeid: ua.NodeId, bname: ua.QualifiedName) -> SyncNode: ...

    @syncmethod
    def add_method(
        self,
        ns: int,
        name: str,
        callback: Callable[..., Any],
        inputs: Sequence[ua.Argument] = (),
        outputs: Sequence[ua.Argument] = (),
    ) -> SyncNode: ...

    @syncmethod
    def add_method_with_id(
        self,
        nodeid: ua.NodeId,
        bname: ua.QualifiedName,
        callback: Callable[..., Any],
        inputs: Sequence[ua.Argument] = (),
        outputs: Sequence[ua.Argument] = (),
    ) -> SyncNode: ...

    @syncmethod
    def add_data_type(self, ns: int, name: str, description: str | None = None) -> SyncNode: ...

    @syncmethod
    def add_data_type_with_id(
        self, nodeid: ua.NodeId, bname: ua.QualifiedName, description: str | None = None
    ) -> SyncNode: ...

    @syncmethod
    def set_writable(self, writable: bool = True) -> None: ...

    @syncmethod
    def set_read_only(self) -> None: ...

    @syncmethod
    def history_update(self, details: ua.HistoryUpdateDetails) -> ua.HistoryUpdateResult: ...

    @syncmethod
    def write_value(self, value: Any, varianttype: ua.VariantType | None = None) -> None: ...

    @syncmethod
    def write_data_value(self, dv: ua.DataValue) -> None: ...

    @syncmethod
    def write_params(self, params: ua.WriteParameters) -> list[ua.StatusCode]: ...

    @syncmethod
    def read_params(self, params: ua.ReadParameters) -> list[ua.DataValue]: ...

    @syncmethod
    def read_value(self) -> Any: ...

    get_value = read_value  # legacy

    @syncmethod
    def read_value_as(self, tp: type[_T]) -> _T: ...

    @syncmethod
    def read_data_value(self, raise_on_bad_status: bool = True) -> ua.DataValue: ...

    get_data_value = read_data_value  # legacy

    @syncmethod
    def read_data_type_as_variant_type(self) -> ua.VariantType: ...

    get_data_type_as_variant_type = read_data_type_as_variant_type  # legacy

    @syncmethod
    def call_method(self, method: ua.NodeId, *args: Any) -> list[Any]: ...

    @syncmethod
    def call_method_with_variants(self, method: ua.NodeId, args: Sequence[ua.Variant]) -> list[ua.Variant]: ...

    @syncmethod
    def get_references(
        self,
        refs: ua.NodeId = ua.NodeIds.References,
        direction: ua.BrowseDirection = ua.BrowseDirection.Both,
        nodeclassmask: int = ua.NodeClass.Unspecified,
        includesubtypes: bool = True,
        result_mask: int = ua.BrowseResultMask.All,
    ) -> list[ua.ReferenceDescription]: ...

    @syncmethod
    def add_reference(
        self,
        target: ua.NodeId,
        reftype: ua.NodeId,
        forward: bool = True,
        bidirectional: bool = True,
    ) -> None: ...

    @syncmethod
    def read_description(self) -> ua.LocalizedText: ...

    @syncmethod
    def get_variables(self) -> list[SyncNode]: ...

    @syncmethod
    def get_path(self, max_length: int = 20) -> list[SyncNode]: ...

    @syncmethod
    def read_attributes(self, attrs: Iterable[ua.AttributeIds]) -> list[ua.DataValue]: ...

    @syncmethod
    def add_reference_type(
        self, ns: int, name: str, symmetric: bool = True, inversename: str | None = None
    ) -> SyncNode: ...

    @syncmethod
    def add_reference_type_with_id(
        self, nodeid: ua.NodeId, bname: ua.QualifiedName, symmetric: bool = True, inversename: str | None = None
    ) -> SyncNode: ...

    @syncmethod
    def delete_reference(
        self,
        target: ua.NodeId,
        reftype: ua.NodeId,
        forward: bool = True,
        bidirectional: bool = True,
    ) -> None: ...

    @syncmethod
    def get_access_level(self) -> set[ua.AccessLevel]: ...

    @syncmethod
    def get_description_refs(self) -> list[SyncNode]: ...

    @syncmethod
    def get_encoding_refs(self) -> list[SyncNode]: ...

    @syncmethod
    def get_methods(self) -> list[SyncNode]: ...

    @syncmethod
    def get_referenced_nodes(
        self,
        refs: ua.NodeId = ua.NodeIds.References,
        direction: ua.BrowseDirection = ua.BrowseDirection.Both,
        nodeclassmask: ua.NodeClass = ua.NodeClass.Unspecified,
        includesubtypes: bool = True,
    ) -> list[SyncNode]: ...

    @syncmethod
    def read_data_type_definition(self) -> ua.DataTypeDefinition: ...

    @syncmethod
    def read_event_notifier(self) -> set[ua.EventNotifier]: ...

    @syncmethod
    def register(self) -> None: ...

    @syncmethod
    def set_attr_bit(self, attr: ua.AttributeIds, bit: ua.AccessLevel | int) -> None: ...

    @syncmethod
    def set_event_notifier(self, values: Iterable[ua.EventNotifier]) -> None: ...

    @syncmethod
    def unregister(self) -> None: ...

    @syncmethod
    def unset_attr_bit(self, attr: ua.AttributeIds, bit: ua.AccessLevel | int) -> None: ...

    @syncmethod
    def write_array_dimensions(self, value: int) -> None: ...

    @syncmethod
    def write_data_type_definition(self, sdef: ua.DataTypeDefinition) -> None: ...

    @syncmethod
    def write_value_rank(self, value: int) -> None: ...


class Subscription:
    def __init__(self, tloop: ThreadLoop, sub: subscription.Subscription) -> None:
        self.tloop: ThreadLoop = tloop
        self.aio_obj: subscription.Subscription = sub

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc_value: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.delete()

    def __iter__(self) -> Self:
        return self

    def __next__(self) -> subscription.SubEvent:
        try:
            return self._wrap_event(self.tloop.post(self.aio_obj.__anext__()))
        except StopAsyncIteration:
            raise StopIteration from None

    def next_event(self, timeout: float | None = None) -> subscription.SubEvent | None:
        event = self.tloop.post(self.aio_obj.next_event(timeout=timeout))
        return self._wrap_event(event) if event is not None else None

    def _wrap_event(self, event: subscription.SubEvent) -> subscription.SubEvent:
        if isinstance(event, subscription.DataChangeEvent):
            return subscription.DataChangeEvent(
                node=SyncNode(self.tloop, event.node),  # type: ignore[arg-type]
                value=event.value,
                data=event.data,
            )
        return event

    @syncmethod
    def subscribe_data_change(
        self,
        node: SyncNode,
        attr: ua.AttributeIds = ua.AttributeIds.Value,
        queuesize: int = 0,
        monitoring: ua.MonitoringMode = ua.MonitoringMode.Reporting,
        sampling_interval: float = 50.0,
    ) -> int: ...

    @syncmethod
    def subscribe_data_change_many(
        self,
        nodes: Sequence[SyncNode],
        attr: ua.AttributeIds = ua.AttributeIds.Value,
        queuesize: int = 0,
        monitoring: ua.MonitoringMode = ua.MonitoringMode.Reporting,
        sampling_interval: float = 50.0,
    ) -> list[int | ua.UaStatusCodeError]: ...

    @syncmethod
    def subscribe_events(
        self,
        source: ua.NodeId = ua.NodeIds.Server,
        evtypes: Sequence[ua.NodeId] = (ua.NodeIds.BaseEventType,),
        queuesize: int = 0,
        where_clause_generation: bool = True,
    ) -> int: ...

    @syncmethod
    def subscribe_events_with_filter(self, source: ua.NodeId, evfilter: ua.EventFilter, queuesize: int = 0) -> int: ...

    def _make_monitored_item_request(
        self,
        node: SyncNode,
        attr: ua.AttributeIds,
        mfilter: ua.MonitoringFilter | None,
        queuesize: int,
        monitoring: ua.MonitoringMode,
        sampling_interval: float,
    ) -> ua.MonitoredItemCreateRequest:
        return self.aio_obj._make_monitored_item_request(
            node.aio_obj, attr, mfilter, queuesize, monitoring, sampling_interval
        )

    @syncmethod
    def unsubscribe(self, handle: int) -> None: ...

    @syncmethod
    def unsubscribe_many(self, handles: Sequence[int | ua.UaStatusCodeError]) -> list[ua.StatusCode]: ...

    @syncmethod
    def modify_monitored_item(
        self, handle: int, new_samp_time: float, new_queuesize: int = 0, mod_filter_val: int = -1
    ) -> ua.MonitoredItemModifyResult: ...

    @syncmethod
    def create_monitored_items(
        self, monitored_items: Iterable[ua.MonitoredItemCreateRequest]
    ) -> list[int | ua.StatusCode]: ...

    @syncmethod
    def subscribe_alarms_and_conditions(
        self,
        source: ua.NodeId = ua.NodeIds.Server,
        evtypes: Sequence[ua.NodeId] = (ua.NodeIds.ConditionType,),
        queuesize: int = 0,
        where_clause_generation: bool = True,
    ) -> int: ...

    @syncmethod
    def subscribe_alarms_and_conditions_with_filter(
        self, source: ua.NodeId, evfilter: ua.EventFilter, queuesize: int = 0
    ) -> int: ...

    @syncmethod
    def deadband_monitor(
        self,
        var: SyncNode,
        deadband_val: float,
        deadbandtype: int = 1,
        queuesize: int = 0,
        attr: ua.AttributeIds = ua.AttributeIds.Value,
    ) -> int: ...

    @syncmethod
    def deadband_monitor_many(
        self,
        variables: Sequence[SyncNode],
        deadband_val: float,
        deadbandtype: int = 1,
        queuesize: int = 0,
        attr: ua.AttributeIds = ua.AttributeIds.Value,
    ) -> list[int | ua.UaStatusCodeError]: ...

    @syncmethod
    def set_monitoring_mode(self, monitoring: ua.MonitoringMode) -> list[ua.StatusCode]: ...

    @syncmethod
    def set_publishing_mode(self, publishing: bool) -> list[ua.StatusCode]: ...

    @syncmethod
    def delete(self) -> None: ...

    @syncmethod
    def update(self, params: ua.ModifySubscriptionParameters) -> ua.ModifySubscriptionResult: ...

    @syncmethod
    def recreate(self) -> None: ...

    @syncmethod
    def restore(self) -> None: ...

    def is_stale(self, margin: float) -> bool:
        return self.aio_obj.is_stale(margin)


class XmlExporter:
    def __init__(self, sync_server: Server) -> None:
        self.tloop: ThreadLoop = sync_server.tloop
        self.aio_obj: xmlexporter.XmlExporter = xmlexporter.XmlExporter(sync_server.aio_obj)

    @syncmethod
    def build_etree(self, node_list: Iterable[SyncNode], add_all_namespaces: bool = False) -> None: ...

    @syncmethod
    def write_xml(self, xmlpath: Path, pretty: bool = True) -> None: ...


class DataTypeDictionaryBuilder:
    def __init__(
        self, server: Server, idx: int, ns_urn: str, dict_name: str, dict_node_id: ua.NodeId | None = None
    ) -> None:
        self.tloop: ThreadLoop = server.tloop
        self.aio_obj: type_dictionary_builder.DataTypeDictionaryBuilder = (
            type_dictionary_builder.DataTypeDictionaryBuilder(server.aio_obj, idx, ns_urn, dict_name, dict_node_id)
        )
        self.init()

    @property
    def dict_id(self) -> ua.NodeId | None:
        return self.aio_obj.dict_id

    @syncmethod
    def init(self) -> None: ...

    @syncmethod
    def create_data_type(self, type_name: str, nodeid: ua.NodeId | None = None, init: bool = True) -> Any: ...

    @syncmethod
    def set_dict_byte_string(self) -> None: ...

    def add_field(self, type_name: str | Enum, variable_name: str, struct_name: str, is_array: bool = False) -> None:
        self.aio_obj.add_field(type_name, variable_name, struct_name, is_array)


def new_struct_field(
    name: str,
    datatype: ua.NodeId,
    array: bool = False,
    optional: bool = False,
    description: str = "",
) -> ua.StructureField:
    return structures104.new_struct_field(name, datatype, array, optional, description)


@syncfunc(aio_func=structures104.new_enum)
def new_enum(
    server: Server | Client,
    ns: int,
    name: str,
    fields: list[str | ua.EnumField],
    option_set: bool = False,
) -> SyncNode: ...


@syncfunc(aio_func=structures104.new_enum_with_id)
def new_enum_with_id(
    server: Server | Client,
    nodeid: ua.NodeId,
    bname: ua.QualifiedName,
    fields: list[str | ua.EnumField],
    option_set: bool = False,
) -> SyncNode: ...


@syncfunc(aio_func=structures104.new_struct)
def new_struct(
    server: Server | Client,
    ns: int,
    name: str,
    fields: list[ua.StructureField],
    is_union: bool = False,
) -> tuple[SyncNode, list[SyncNode]]: ...


@syncfunc(aio_func=structures104.new_struct_with_id)
def new_struct_with_id(
    server: Server | Client,
    nodeid: ua.NodeId,
    bname: ua.QualifiedName,
    fields: list[ua.StructureField],
    is_union: bool = False,
) -> tuple[SyncNode, list[SyncNode]]: ...
