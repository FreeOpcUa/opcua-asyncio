"""
UADP message key pull from a Security Key Service (SKS), OPC Unified
Architecture Part 14 §5.4.5.3 and §8.3.2.

The GetSecurityKeys method of the well-known PublishSubscribe object returns
the keys of a SecurityGroupId together with their validity timing
(TimeToNextKey/KeyLifetime). Publishers using a central SKS shall call
GetSecurityKeys always with StartingTokenId 0 and at a period of half the
KeyLifetime, and retry the key exchange at a faster rate than the KeyLifetime
when a pull fails (Part 14 §5.4.5.3): UadpKeyPullSession implements that
schedule on top of an application-provided asyncua Client connected to the
SKS. The SecurityKeyServices endpoint descriptions of the PubSub groups
follow the Table 40 rules of §6.2.5.4 and are validated before the first
pull; a failed initial pull leaves the affected components PreOperational.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..client.ua_client import UaClientState
from ..ua.node_ids import NodeIds
from ..ua.uaerrors import UaError, UaStatusCodeError
from ..ua.uaprotocol_auto import ApplicationType, EndpointDescription, MessageSecurityMode
from ..ua.uatypes import String, UInt32, Variant, VariantType
from .security import (
    UADP_KEY_NONCE_SIZE,
    UADP_SIGNING_KEY_SIZE,
    UadpKeyStore,
    UadpSecurityKey,
    _next_token_id,
    get_uadp_security_policy,
)

if TYPE_CHECKING:
    from ..client.client import Client

logger = logging.getLogger(__name__)

DEFAULT_SKS_SECURITY_POLICY_URI = "http://opcfoundation.org/UA/SecurityPolicy#Basic256Sha256"
"""Channel security policy used when a SecurityKeyServices endpoint leaves
SecurityPolicyUri null or empty (Part 14 Table 40: the pull access shall use
the best available security policy that is also supported)."""

_PULL_STARTING_TOKEN_ID = 0  # Part 14 §8.3.2: publishers always pull with StartingTokenId 0
_PULL_REQUESTED_KEY_COUNT = 2  # current key + next key bridge longer unavailability of the SKS
_DEFAULT_PULL_DELAY = 5.0  # seconds, used until a successful pull reported the KeyLifetime


class UadpKeyServiceError(UaError):
    """
    A Security Key Service endpoint, response or pull failed.
    """


@dataclass
class UadpKeyServiceCredentials:
    """
    USERNAME identity for the SKS channel (Part 14 §5.4.5.3).

    Without credentials the SKS channel uses ANONYMOUS identity; the
    application configures the channel security policy and certificates on
    the Client itself.
    """

    username: str
    password: str


@dataclass(frozen=True)
class UadpKeyServiceEndpoint:
    """
    One validated SecurityKeyServices entry (Part 14 Table 40).
    """

    application_uri: str
    security_policy_uri: str
    discovery_urls: list[str]
    endpoint_url: str | None = None
    security_policy_is_default: bool = False


def validate_security_key_services(
    kind: str,
    name: String | None,
    security_key_services: list[EndpointDescription],
) -> list[UadpKeyServiceEndpoint]:
    """
    Validates SecurityKeyServices entries against Part 14 Table 40
    (§6.2.5.4) and returns the pull-capable endpoints, i.e. the entries whose
    Server.ApplicationType is Server (keys are pulled with GetSecurityKeys).

    Entries of ApplicationType Client describe a key push (SetSecurityKeys)
    which is not supported yet; they are skipped with a warning. Multiple
    pull-capable entries are redundant SKS instances.
    """
    pull_endpoints: list[UadpKeyServiceEndpoint] = []
    for endpoint in security_key_services:
        server = endpoint.Server
        application_uri = str(server.ApplicationUri or "")
        if not application_uri:
            raise UadpKeyServiceError(
                f"{kind} '{name}': SecurityKeyServices endpoint without Server.ApplicationUri "
                "(Part 14 Table 40: the SKS ApplicationUri shall not be null or empty)"
            )
        application_type = int(server.ApplicationType)
        if application_type == int(ApplicationType.Client):
            logger.warning(
                "%s '%s': skipping push-type SKS endpoint '%s' (SetSecurityKeys is not supported yet)",
                kind,
                name,
                application_uri,
            )
            continue
        if application_type != int(ApplicationType.Server):
            raise UadpKeyServiceError(
                f"{kind} '{name}': SKS endpoint '{application_uri}' has invalid Server.ApplicationType "
                f"{application_type} (Part 14 Table 40: only SERVER and CLIENT are valid values)"
            )
        if int(endpoint.SecurityMode) != int(MessageSecurityMode.SignAndEncrypt):
            raise UadpKeyServiceError(
                f"{kind} '{name}': SKS endpoint '{application_uri}' has SecurityMode "
                f"{int(endpoint.SecurityMode)}, expected SIGNANDENCRYPT (Part 14 Table 40)"
            )
        if int(endpoint.SecurityLevel) != 0:
            raise UadpKeyServiceError(
                f"{kind} '{name}': SKS endpoint '{application_uri}' has SecurityLevel "
                f"{int(endpoint.SecurityLevel)}, expected 0 (Part 14 Table 40)"
            )
        if endpoint.EndpointUrl:
            logger.warning(
                "%s '%s': SKS endpoint '%s' sets EndpointUrl '%s' (Part 14 Table 40: shall be null or empty)",
                kind,
                name,
                application_uri,
                endpoint.EndpointUrl,
            )
        if endpoint.ServerCertificate:
            logger.warning(
                "%s '%s': SKS endpoint '%s' sets ServerCertificate (Part 14 Table 40: shall be null or empty)",
                kind,
                name,
                application_uri,
            )
        if server.GatewayServerUri:
            logger.warning(
                "%s '%s': SKS endpoint '%s' sets Server.GatewayServerUri (Part 14 Table 40: shall be null or empty)",
                kind,
                name,
                application_uri,
            )
        if server.DiscoveryProfileUri:
            logger.warning(
                "%s '%s': SKS endpoint '%s' sets Server.DiscoveryProfileUri (Part 14 Table 40: shall be null or empty)",
                kind,
                name,
                application_uri,
            )
        security_policy_uri = str(endpoint.SecurityPolicyUri or "")
        pull_endpoints.append(
            UadpKeyServiceEndpoint(
                application_uri=application_uri,
                security_policy_uri=security_policy_uri or DEFAULT_SKS_SECURITY_POLICY_URI,
                discovery_urls=[str(url) for url in server.DiscoveryUrls],
                endpoint_url=str(endpoint.EndpointUrl) if endpoint.EndpointUrl else None,
                security_policy_is_default=not security_policy_uri,
            )
        )
    if not pull_endpoints:
        raise UadpKeyServiceError(
            f"{kind} '{name}': no pull-capable SecurityKeyServices endpoint "
            "(Server.ApplicationType shall be SERVER for GetSecurityKeys)"
        )
    return pull_endpoints


@dataclass(frozen=True)
class UadpKeyPullResult:
    """
    One parsed GetSecurityKeys response (Part 14 §8.3.2).

    The durations are the wire values in milliseconds converted to seconds;
    the keys carry SecurityTokenIds starting at FirstTokenId and wrapping
    past UInt32 back to 1.
    """

    security_policy_uri: str
    first_token_id: int
    keys: list[UadpSecurityKey]
    time_to_next_key: float
    key_lifetime: float


def _variant_text(variant: Variant, name: str) -> str:
    value = variant.Value
    if not isinstance(value, str):
        raise UadpKeyServiceError(f"GetSecurityKeys output {name} is not a String")
    return value


def _variant_token_id(variant: Variant, name: str) -> int:
    value = variant.Value
    if not isinstance(value, int) or isinstance(value, bool):
        raise UadpKeyServiceError(f"GetSecurityKeys output {name} is not an integer")
    # Part 14 §8.3.2: token ids start at 1 and wrap past UInt32 back to 1.
    if not 1 <= value <= 0xFFFFFFFF:
        raise UadpKeyServiceError(f"GetSecurityKeys output {name} is out of the UInt32 token id range: {value}")
    return value


def _variant_blobs(variant: Variant, name: str) -> list[bytes]:
    value = variant.Value
    if not isinstance(value, (list, tuple)):
        raise UadpKeyServiceError(f"GetSecurityKeys output {name} is not an array")
    blobs: list[bytes] = []
    for index, item in enumerate(value):
        if not isinstance(item, (bytes, bytearray, memoryview)):
            raise UadpKeyServiceError(f"GetSecurityKeys output {name}[{index}] is not a ByteString")
        blobs.append(bytes(item))
    return blobs


def _variant_duration_ms(variant: Variant, name: str) -> float:
    value = variant.Value
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise UadpKeyServiceError(f"GetSecurityKeys output {name} is not a Duration")
    return float(value) / 1000.0


def parse_get_security_keys(security_group_id: str, outputs: list[Variant]) -> UadpKeyPullResult:
    """
    Parses the GetSecurityKeys output arguments (Part 14 §8.3.2, Table 211):
    SecurityPolicyUri, FirstTokenId, Keys, TimeToNextKey, KeyLifetime.

    The Value types are read leniently; the declared Input/OutputArguments
    DataTypes of the well-known method node are mostly custom (288, 290), so
    servers are not required to coerce the built-in types.
    """
    if len(outputs) != 5:
        raise UadpKeyServiceError(
            f"GetSecurityKeys for SecurityGroupId '{security_group_id}' returned "
            f"{len(outputs)} output arguments, expected 5"
        )
    security_policy_uri = _variant_text(outputs[0], "SecurityPolicyUri")
    try:
        policy = get_uadp_security_policy(security_policy_uri)
    except UaError as ex:
        raise UadpKeyServiceError(
            f"GetSecurityKeys for SecurityGroupId '{security_group_id}' returned an unsupported "
            f"SecurityPolicyUri: {security_policy_uri!r}"
        ) from ex
    first_token_id = _variant_token_id(outputs[1], "FirstTokenId")
    blobs = _variant_blobs(outputs[2], "Keys")
    time_to_next_key = _variant_duration_ms(outputs[3], "TimeToNextKey")
    key_lifetime = _variant_duration_ms(outputs[4], "KeyLifetime")
    # Part 14 8.3.2: the validity windows anchor at these durations; a negative
    # TimeToNextKey or non-positive KeyLifetime makes every key window
    # degenerate (immediately stale or expired).
    if time_to_next_key < 0 or key_lifetime <= 0:
        raise UadpKeyServiceError(
            f"GetSecurityKeys for SecurityGroupId '{security_group_id}' returned invalid durations: "
            f"TimeToNextKey={time_to_next_key}s, KeyLifetime={key_lifetime}s"
        )
    # Part 14 7.2.4.4.3.1 Table 155: SigningKey, EncryptingKey, KeyNonce.
    blob_size = UADP_SIGNING_KEY_SIZE + policy.EncryptingKeySize + UADP_KEY_NONCE_SIZE
    keys: list[UadpSecurityKey] = []
    token_id = first_token_id
    for index, blob in enumerate(blobs):
        if len(blob) != blob_size:
            raise UadpKeyServiceError(
                f"GetSecurityKeys for SecurityGroupId '{security_group_id}' returned key {index} with "
                f"{len(blob)} bytes, expected {blob_size} for {security_policy_uri}"
            )
        keys.append(
            UadpSecurityKey(
                SecurityTokenId=token_id,
                SecurityPolicyUri=security_policy_uri,
                SigningKey=blob[:UADP_SIGNING_KEY_SIZE],
                EncryptingKey=blob[UADP_SIGNING_KEY_SIZE : UADP_SIGNING_KEY_SIZE + policy.EncryptingKeySize],
                KeyNonce=blob[-UADP_KEY_NONCE_SIZE:],
            )
        )
        token_id = _next_token_id(token_id)
    return UadpKeyPullResult(
        security_policy_uri=security_policy_uri,
        first_token_id=first_token_id,
        keys=keys,
        time_to_next_key=time_to_next_key,
        key_lifetime=key_lifetime,
    )


class UadpKeyServiceClient:
    """
    Pulls UADP message keys from a Security Key Service (Part 14 §8.3.2).

    The Client is provided and configured by the application: it points at
    the SKS server and uses an encrypted channel security policy, because
    GetSecurityKeys shall return Bad_SecurityModeInsufficient without
    encryption. The connection connects the Client when needed and applies
    the credentials before connecting; disconnecting stays the application's
    task.
    """

    def __init__(self, client: Client, credentials: UadpKeyServiceCredentials | None = None) -> None:
        self._client = client
        self._credentials = credentials
        self._connect_lock = asyncio.Lock()

    @property
    def channel_security_policy_uri(self) -> str:
        """
        The channel security policy the application configured on the SKS
        Client (Part 14 Table 40: the SecurityKeyServices SecurityPolicyUri
        names the policy to use to connect to the SKS).
        """
        return str(self._client.security_policy.URI)

    async def _ensure_connected(self) -> None:
        async with self._connect_lock:
            if self._credentials is not None:
                self._client.set_user(self._credentials.username)
                self._client.set_password(self._credentials.password)
            if self._client.state != UaClientState.CONNECTED:
                await self._client.connect()

    async def get_security_keys(
        self,
        security_group_id: str,
        starting_token_id: int = _PULL_STARTING_TOKEN_ID,
        requested_key_count: int = _PULL_REQUESTED_KEY_COUNT,
    ) -> UadpKeyPullResult:
        """
        Calls GetSecurityKeys on the well-known PublishSubscribe object of
        the SKS server. Top-level bad status codes such as Bad_UserAccessDenied
        and Bad_SecurityModeInsufficient surface as UadpKeyServiceError.
        """
        await self._ensure_connected()
        node = self._client.get_node(NodeIds.PublishSubscribe)
        try:
            outputs = await node.call_method_with_variants(
                NodeIds.PublishSubscribe_GetSecurityKeys,
                [
                    Variant(String(security_group_id), VariantType.String),
                    Variant(UInt32(starting_token_id), VariantType.UInt32),
                    Variant(UInt32(requested_key_count), VariantType.UInt32),
                ],
            )
        except UaStatusCodeError as ex:
            raise UadpKeyServiceError(f"GetSecurityKeys for SecurityGroupId '{security_group_id}' failed: {ex}") from ex
        return parse_get_security_keys(security_group_id, outputs)


class UadpKeyPullSession:
    """
    Schedules the GetSecurityKeys pulls of one SecurityGroupId.

    The first pull runs inline in start() so the connection can place its
    components in the right state (Part 14 §5.4.5.3); afterwards the session
    pulls in the background at half the KeyLifetime and retries at a quarter
    of the KeyLifetime after a failure, which is faster than the KeyLifetime
    as required. request_pull() wakes the loop immediately (coalesced) for
    event-driven pulls such as an unknown SecurityTokenId.
    """

    def __init__(
        self,
        security_group_id: str,
        key_store: UadpKeyStore,
        fetch: Callable[[str, int], Awaitable[UadpKeyPullResult]],
        on_result: Callable[[str, UadpKeyPullResult | None], Awaitable[None]] | None = None,
    ) -> None:
        self._security_group_id = security_group_id
        self._key_store = key_store
        self._fetch = fetch
        self._on_result = on_result
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._key_lifetime: float | None = None
        self._last_pull_succeeded = False

    @property
    def last_pull_succeeded(self) -> bool:
        """
        True when the most recent pull installed keys; False before the first
        pull and after a failure (Part 14 §5.4.5.3 state mapping).
        """
        return self._last_pull_succeeded

    async def start(self) -> None:
        """
        Pulls once inline, then runs the periodic pulls in the background.
        """
        if self._task is not None:
            return
        await self._pull()
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        task = self._task
        if task is None:
            return
        self._task = None
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def request_pull(self) -> None:
        """
        Requests an immediate pull; concurrent requests are coalesced into
        one pull by the wake event.
        """
        self._wake.set()

    async def _run(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._delay_seconds())
            except TimeoutError:
                pass
            self._wake.clear()
            await self._pull()

    async def _pull(self) -> None:
        result: UadpKeyPullResult | None = None
        try:
            pulled = await self._fetch(self._security_group_id, _PULL_STARTING_TOKEN_ID)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Key pull for SecurityGroupId '%s' failed", self._security_group_id)
            self._last_pull_succeeded = False
        else:
            if pulled.keys:
                self._key_lifetime = pulled.key_lifetime
                self._last_pull_succeeded = True
                self._key_store.install_key_set(
                    self._security_group_id,
                    pulled.keys,
                    pulled.first_token_id,
                    pulled.time_to_next_key,
                    pulled.key_lifetime,
                )
                result = pulled
            else:
                # A response without keys installs nothing; the pull counts as
                # failed so the components stay PreOperational (Part 14 §5.4.5.3).
                logger.warning("GetSecurityKeys for SecurityGroupId '%s' returned no keys", self._security_group_id)
                self._last_pull_succeeded = False
        if self._on_result is not None:
            try:
                await self._on_result(self._security_group_id, result)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Key pull handler for SecurityGroupId '%s' failed", self._security_group_id)

    def _delay_seconds(self) -> float:
        # Part 14 §8.3.2: pull at half the KeyLifetime; §5.4.5.3: retry at a
        # faster rate than the KeyLifetime after a failure.
        if self._key_lifetime is None or self._key_lifetime <= 0:
            return _DEFAULT_PULL_DELAY
        return self._key_lifetime / 4 if not self._last_pull_succeeded else self._key_lifetime / 2
