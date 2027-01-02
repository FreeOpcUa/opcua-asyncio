"""
UADP message security for the PubSub security policies of OPC Unified
Architecture, Part 14 7.2.4.4.3: PubSub-Aes128-CTR and PubSub-Aes256-CTR.

The writer side seals each UadpNetworkMessage: a SecurityHeader with a fresh
MessageNonce, the encrypted payload region and an HMAC-SHA256 signature over
every byte before the trailing signature. The reader side verifies and
decrypts before any payload is processed. Keys live in a UadpKeyStore grouped
by SecurityGroupId; S3 fills the store programmatically, S4 adds the pull
from the SKS with the key validity windows of 8.3.2.
"""

from __future__ import annotations

import hmac
import os
import time
from collections.abc import Callable
from dataclasses import dataclass

from ..common.utils import Buffer
from ..crypto.uacrypto import aes_ctr_crypt, hmac_sha256
from ..ua.uaerrors import UaError
from ..ua.uaprotocol_auto import MessageSecurityMode
from ..ua.uatypes import Byte, UInt32
from .uadp import UadpNetworkMessage, UadpSecurityFlags, UadpSecurityHeader

SECURITY_POLICY_PUBSUB_AES128_CTR = "http://opcfoundation.org/UA/SecurityPolicy#PubSub-Aes128-CTR"
SECURITY_POLICY_PUBSUB_AES256_CTR = "http://opcfoundation.org/UA/SecurityPolicy#PubSub-Aes256-CTR"

UADP_SIGNING_KEY_SIZE = 32  # HMAC-SHA256 signing key for both CTR policies
UADP_KEY_NONCE_SIZE = 4  # Part 14 7.2.4.4.3.2 Table 157: KeyNonce
_UADP_MESSAGE_RANDOM_SIZE = 4  # Part 14 7.2.4.4.3.2 Table 156: Random part of the MessageNonce
_UADP_SEQUENCE_SIZE = 4  # Part 14 Table 156: SequenceNumber part of the MessageNonce
_UADP_SIGNATURE_SIZE = 32  # HMAC-SHA256 tag length
_UADP_BLOCK_COUNTER_START = 1  # Part 14 Table 157: the BlockCounter starts at 1
_UADP_TOKEN_ID_MAX = 0xFFFFFFFF  # Part 14 8.3.2: the token ids wrap past UInt32 back to 1
_FORCE_KEY_RESET_GRACE_FACTOR = 5  # Part 14 Table 154 bit 3: minimum 5x KeepAliveTime
_UADP_STALE_KEY_FACTOR = 2  # Part 14 6.2.12.2: stop processing keys older than 2x KeyLifetime


class UadpUnknownSecurityTokenError(UaError):
    """
    A received message references a SecurityTokenId that is not installed.

    Part 14 8.3.2: an unknown token shall trigger a key pull; the message is
    dropped afterwards.
    """

    def __init__(self, token_id: int) -> None:
        super().__init__(f"Unknown UADP security token id {token_id}")
        self.token_id = token_id


class UadpKeyNotAvailableError(UaError):
    """
    No key material is installed for a SecurityGroupId.

    Part 14 5.4.5.3: a PubSub component whose initial key pull failed stays
    in the PreOperational state.
    """


class UadpKeyExpiredError(UadpKeyNotAvailableError):
    """
    The installed key material does not cover the current time.

    Part 14 5.4.5.3: a PubSub component without up-to-date key material
    changes to the Error state.
    """


class UadpKeyStaleError(UaError):
    """
    The matched key is older than two times its KeyLifetime.

    Part 14 6.2.12.2: a Subscriber receiving messages for a key longer than
    two times the KeyLifetime shall stop processing them; the message is
    dropped.
    """

    def __init__(self, token_id: int) -> None:
        super().__init__(f"UADP security token id {token_id} is older than two times the KeyLifetime")
        self.token_id = token_id


def _next_token_id(token_id: int) -> int:
    """
    The token id following ``token_id``; the first token id is 1 and the
    sequence wraps past UInt32 back to 1 (Part 14 8.3.2).
    """
    return token_id + 1 if token_id < _UADP_TOKEN_ID_MAX else 1


@dataclass(frozen=True)
class UadpSecurityPolicy:
    """
    Parameters of a PubSub UADP security policy (Part 14 7.2.4.4.3).
    """

    Uri: str
    EncryptingKeySize: int
    MessageNonceSize: int = 8


_UADP_SECURITY_POLICIES = {
    SECURITY_POLICY_PUBSUB_AES128_CTR: UadpSecurityPolicy(SECURITY_POLICY_PUBSUB_AES128_CTR, 16),
    SECURITY_POLICY_PUBSUB_AES256_CTR: UadpSecurityPolicy(SECURITY_POLICY_PUBSUB_AES256_CTR, 32),
}


def get_uadp_security_policy(uri: str) -> UadpSecurityPolicy:
    try:
        return _UADP_SECURITY_POLICIES[uri]
    except KeyError:
        raise UaError(f"Unsupported UADP security policy {uri}") from None


@dataclass(frozen=True)
class UadpSecurityKey:
    """
    Key material for one SecurityTokenId (Part 14 7.2.4.4.3.1 Table 155).
    """

    SecurityTokenId: int
    SecurityPolicyUri: str
    SigningKey: bytes
    EncryptingKey: bytes
    KeyNonce: bytes

    def __post_init__(self) -> None:
        policy = get_uadp_security_policy(self.SecurityPolicyUri)
        if not 0 <= self.SecurityTokenId <= 0xFFFFFFFF:
            raise UaError("UADP SecurityTokenId does not fit into a UInt32")
        if len(self.SigningKey) != UADP_SIGNING_KEY_SIZE:
            raise UaError("UADP signing key must be 32 bytes for HMAC-SHA256")
        if len(self.EncryptingKey) != policy.EncryptingKeySize:
            raise UaError(
                f"UADP encrypting key must be {policy.EncryptingKeySize} bytes for policy {self.SecurityPolicyUri}"
            )
        if len(self.KeyNonce) != UADP_KEY_NONCE_SIZE:
            raise UaError("UADP KeyNonce must be 4 bytes")


@dataclass
class _InstalledKey:
    """
    One installed key with its validity window (Part 14 8.3.2).

    The window is the half-open interval [valid_from, valid_until) of clock
    values; keys installed programmatically without timing carry no window
    and never expire.
    """

    key: UadpSecurityKey
    valid_from: float | None = None
    valid_until: float | None = None
    key_lifetime: float | None = None

    def covers(self, now: float) -> bool:
        """
        True when the validity window contains ``now``; windowless keys
        never cover (they are handled by the callers).
        """
        if self.valid_from is None or self.valid_until is None:
            return False
        return self.valid_from <= now < self.valid_until

    def is_stale(self, now: float) -> bool:
        """
        True when the key is older than two times its KeyLifetime (Part 14
        6.2.12.2); keys installed without timing never become stale.
        """
        if self.valid_from is None or self.key_lifetime is None:
            return False
        return now >= self.valid_from + _UADP_STALE_KEY_FACTOR * self.key_lifetime


_MAX_INSTALLED_KEYS = 16  # bounds the store while keeping the rotation overlap window


class UadpKeyStore:
    """
    Installed UADP message security keys, grouped by SecurityGroupId.

    The writer side seals with the key whose validity window covers the
    current time; keys pulled from a key service carry the timing of Part 14
    8.3.2 (TimeToNextKey/KeyLifetime), keys added programmatically have no
    window and keep the most-recently-installed semantics. The reader side
    verifies against every installed key with the received SecurityTokenId,
    so keys stay usable for in-flight messages while a rotation is in
    progress.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._keys: dict[str, list[_InstalledKey]] = {}

    def add_key(self, security_group_id: str, key: UadpSecurityKey) -> None:
        self._keys.setdefault(security_group_id, []).append(_InstalledKey(key))

    def install_key_set(
        self,
        security_group_id: str,
        keys: list[UadpSecurityKey],
        first_token_id: int,
        time_to_next_key: float,
        key_lifetime: float,
    ) -> None:
        """
        Installs one GetSecurityKeys response (Part 14 8.3.2).

        The FirstTokenId matches against the existing list: a known token
        replaces the list from that position on (eliminating duplicates), the
        token following the last installed one appends, and an unknown token
        discards and replaces the list. Every installed key gets a validity
        window anchored at the install time: the first key is current until
        TimeToNextKey elapses, every following key is current for
        KeyLifetime.
        """
        if not keys:
            return
        now = self._clock()
        entries = [
            _InstalledKey(
                key,
                valid_from=now if index == 0 else now + time_to_next_key + (index - 1) * key_lifetime,
                valid_until=(now + time_to_next_key) if index == 0 else now + time_to_next_key + index * key_lifetime,
                key_lifetime=key_lifetime,
            )
            for index, key in enumerate(keys)
        ]
        existing = self._keys.get(security_group_id, [])
        existing_tokens = [int(entry.key.SecurityTokenId) for entry in existing]
        if first_token_id in existing_tokens:
            merged = existing[: existing_tokens.index(first_token_id)] + entries
        elif existing and first_token_id == _next_token_id(existing_tokens[-1]):
            merged = existing + entries
        else:
            merged = entries
        self._keys[security_group_id] = merged[-_MAX_INSTALLED_KEYS:]

    def get_current_key(self, security_group_id: str) -> UadpSecurityKey:
        entries = self._keys.get(security_group_id)
        if not entries:
            raise UadpKeyNotAvailableError(f"No UADP security key installed for SecurityGroupId '{security_group_id}'")
        now = self._clock()
        active = [entry for entry in entries if entry.covers(now)]
        if active:
            return max(active, key=lambda entry: entry.valid_from or 0.0).key
        if all(entry.valid_from is None for entry in entries):
            # Programmatically installed keys carry no validity window and
            # keep the most-recently-installed semantics.
            return entries[-1].key
        raise UadpKeyExpiredError(f"No current UADP security key for SecurityGroupId '{security_group_id}'")

    def has_keys(self, security_group_id: str) -> bool:
        return bool(self._keys.get(security_group_id))

    def candidate_keys(self, security_token_id: int) -> list[UadpSecurityKey]:
        """
        All installed keys with the given SecurityTokenId, most recently
        installed first.
        """
        candidates: list[UadpSecurityKey] = []
        for keys in self._keys.values():
            candidates.extend(
                entry.key for entry in reversed(keys) if int(entry.key.SecurityTokenId) == security_token_id
            )
        return candidates

    def is_stale(self, key: UadpSecurityKey) -> bool:
        """
        True when an installed entry for ``key`` is older than two times its
        KeyLifetime (Part 14 6.2.12.2); the Subscriber shall then stop
        processing messages secured with that key.
        """
        now = self._clock()
        return any(entry.key is key and entry.is_stale(now) for keys in self._keys.values() for entry in keys)


class UadpMessageProtector:
    """
    Seals the UadpNetworkMessages of one writer group (Part 14 7.2.4.4.3).

    Every message gets a fresh MessageNonce: four pseudo-random bytes plus a
    per-key sequence number that starts at 1 and resets when the key material
    changes (Table 156). When the sequence space is exhausted the
    FORCE_KEY_RESET flag is set and stays set until a new key is used
    (Table 154 bit 3); the pinned old key keeps being used until the grace
    period of five times KeepAliveTime has elapsed, giving subscribers time
    to request new keys.
    """

    def __init__(
        self,
        security_group_id: str,
        security_mode: MessageSecurityMode,
        key_store: UadpKeyStore,
        rng: Callable[[int], bytes] | None = None,
        keep_alive_time: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if security_mode not in (MessageSecurityMode.Sign, MessageSecurityMode.SignAndEncrypt):
            raise UaError(f"UADP message protection requires Sign or SignAndEncrypt, got {security_mode.name}")
        self._security_group_id = security_group_id
        self._encrypted = security_mode == MessageSecurityMode.SignAndEncrypt
        self._key_store = key_store
        self._rng: Callable[[int], bytes] = rng if rng is not None else os.urandom
        self._keep_alive_time = keep_alive_time
        self._clock = clock
        self._key_fingerprint: tuple[int, bytes, bytes] | None = None
        self._sequence_number = 1
        self._force_key_reset = False
        self._pinned_key: UadpSecurityKey | None = None
        self._reset_signaled_at: float | None = None

    def keys_available(self) -> bool:
        """
        True when the key store holds material for this group; a writer group
        without key material stays PreOperational (Part 14 5.4.5.3).
        """
        return self._key_store.has_keys(self._security_group_id)

    def seal(self, msg: UadpNetworkMessage) -> None:
        """
        Attach the SecurityHeader, encrypt the payload region if required
        and sign the message; the prepared wire bytes are in msg.Sealed.
        """
        key = self._select_key()
        policy = get_uadp_security_policy(key.SecurityPolicyUri)
        token_id = int(key.SecurityTokenId)
        fingerprint = (token_id, key.SigningKey, key.EncryptingKey)
        if self._key_fingerprint != fingerprint:
            self._key_fingerprint = fingerprint
            self._sequence_number = 1
        seq, force = self._next_sequence()
        if force and self._pinned_key is None:
            self._pinned_key = key
            self._reset_signaled_at = self._clock()
        flags = UadpSecurityFlags.SIGNED
        if force:
            flags |= UadpSecurityFlags.FORCE_KEY_RESET
        if self._encrypted:
            flags |= UadpSecurityFlags.ENCRYPTED
        message_nonce = self._rng(policy.MessageNonceSize - _UADP_MESSAGE_RANDOM_SIZE)
        message_nonce += seq.to_bytes(_UADP_SEQUENCE_SIZE, "little")
        msg.SecurityHeader = UadpSecurityHeader(
            SecurityFlags=flags,
            SecurityTokenId=UInt32(token_id),
            NonceLength=Byte(policy.MessageNonceSize),
            MessageNonce=message_nonce,
        )
        prefix = msg._pack_prefix()
        region = msg._pack_payload_bytes()
        if self._encrypted:
            counter_block = key.KeyNonce + message_nonce + _UADP_BLOCK_COUNTER_START.to_bytes(4, "big")
            region = aes_ctr_crypt(key.EncryptingKey, counter_block, region)
        msg.Signature = hmac_sha256(key.SigningKey, prefix + region)
        msg.Sealed = prefix + region + msg.Signature

    def _select_key(self) -> UadpSecurityKey:
        if self._force_key_reset and self._pinned_key is not None and self._reset_signaled_at is not None:
            grace = _FORCE_KEY_RESET_GRACE_FACTOR * self._keep_alive_time
            if grace > 0 and self._clock() < self._reset_signaled_at + grace:
                return self._pinned_key
            current = self._key_store.get_current_key(self._security_group_id)
            if current != self._pinned_key:
                # Table 154 bit 3: the new key is used once the grace period elapsed.
                self._force_key_reset = False
                self._pinned_key = None
                self._reset_signaled_at = None
                return current
            # No new key yet: keep the pinned key and the flag set.
            return self._pinned_key
        return self._key_store.get_current_key(self._security_group_id)

    def _next_sequence(self) -> tuple[int, bool]:
        seq = self._sequence_number
        if seq > 0xFFFFFFFF:
            seq = 1
            self._force_key_reset = True
        self._sequence_number = seq + 1
        return seq, self._force_key_reset


class UadpSecurityContext:
    """
    Verifies and decrypts received secured UadpNetworkMessages (reader side).

    The SecurityTokenId of the SecurityHeader selects candidate keys across
    all installed SecurityGroupIds; the HMAC match identifies the key.
    Messages that fail verification raise UaError and must be dropped; an
    unknown SecurityTokenId raises UadpUnknownSecurityTokenError so the
    application can pull new keys first (Part 14 8.3.2). The FORCE_KEY_RESET
    flag is authenticated like the rest of the SecurityHeader; once the
    message verified and was accepted, the optional callback reports the
    SecurityTokenId so the application can force a key pull (Table 154 bit 3).
    """

    def __init__(
        self,
        key_store: UadpKeyStore,
        on_force_key_reset: Callable[[int], None] | None = None,
    ) -> None:
        self._key_store = key_store
        self._on_force_key_reset = on_force_key_reset

    def unprotect(self, msg: UadpNetworkMessage, data: Buffer) -> Buffer:
        """
        Verify the signature, decrypt the secured region and return a Buffer
        with the decrypted payload; SecurityFooter and Signature are set on
        msg. Raises UaError when verification or decryption fails.
        """
        header = msg.SecurityHeader
        if header is None:
            raise UaError("UADP message without SecurityHeader cannot be unprotected")
        flags = header.SecurityFlags
        if UadpSecurityFlags.SIGNED not in flags:
            raise UaError("UADP message with SecurityHeader but without signature")
        region_with_signature = bytes(data)
        if len(region_with_signature) < _UADP_SIGNATURE_SIZE:
            raise UaError("Truncated UADP message: SecurityFooter or Signature missing")
        signature = region_with_signature[-_UADP_SIGNATURE_SIZE:]
        region = region_with_signature[:-_UADP_SIGNATURE_SIZE]
        prefix = data.consumed()
        key = self._find_key(prefix, region, signature, int(header.SecurityTokenId))
        policy = get_uadp_security_policy(key.SecurityPolicyUri)
        if UadpSecurityFlags.ENCRYPTED in flags:
            if int(header.NonceLength) != policy.MessageNonceSize:
                raise UaError("UADP MessageNonce length does not match the security policy")
            counter_block = key.KeyNonce + header.MessageNonce + _UADP_BLOCK_COUNTER_START.to_bytes(4, "big")
            region = aes_ctr_crypt(key.EncryptingKey, counter_block, region)
        footer_size = 0
        if UadpSecurityFlags.SECURITY_FOOTER in flags:
            if header.SecurityFooterSize is None:
                raise UaError("UADP SecurityHeader SECURITY_FOOTER flag set without SecurityFooterSize")
            footer_size = int(header.SecurityFooterSize)
        if footer_size > len(region):
            raise UaError("UADP SecurityFooterSize exceeds the secured region")
        msg.SecurityFooter = region[len(region) - footer_size :] if footer_size else b""
        msg.Signature = signature
        # Table 154 bit 3: act on the flag only once the message verified and
        # was fully accepted; a later drop must not trigger a key pull.
        if UadpSecurityFlags.FORCE_KEY_RESET in flags and self._on_force_key_reset is not None:
            self._on_force_key_reset(int(header.SecurityTokenId))
        return Buffer(region[: len(region) - footer_size])

    def _find_key(self, prefix: bytes, region: bytes, signature: bytes, token_id: int) -> UadpSecurityKey:
        candidates = self._key_store.candidate_keys(token_id)
        if not candidates:
            raise UadpUnknownSecurityTokenError(token_id)
        for key in candidates:
            if hmac.compare_digest(hmac_sha256(key.SigningKey, prefix + region), signature):
                if self._key_store.is_stale(key):
                    # Part 14 6.2.12.2: stop processing messages with keys
                    # older than two times the KeyLifetime.
                    raise UadpKeyStaleError(token_id)
                return key
        raise UaError("UADP message signature verification failed")
