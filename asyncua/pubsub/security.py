"""
UADP message security for the PubSub security policies of OPC Unified
Architecture, Part 14 7.2.4.4.3: PubSub-Aes128-CTR and PubSub-Aes256-CTR.

The writer side seals each UadpNetworkMessage: a SecurityHeader with a fresh
MessageNonce, the encrypted payload region and an HMAC-SHA256 signature over
every byte before the trailing signature. The reader side verifies and
decrypts before any payload is processed. Keys live in a UadpKeyStore grouped
by SecurityGroupId; S3 fills the store programmatically, S4 adds the pull
from the SKS.
"""

from __future__ import annotations

import hmac
import os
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

_UADP_SIGNING_KEY_SIZE = 32  # HMAC-SHA256 signing key for both CTR policies
_UADP_KEY_NONCE_SIZE = 4  # Part 14 7.2.4.4.3.2 Table 157: KeyNonce
_UADP_MESSAGE_RANDOM_SIZE = 4  # Part 14 7.2.4.4.3.1 Table 156: Random part of the MessageNonce
_UADP_SEQUENCE_SIZE = 4  # Part 14 Table 156: SequenceNumber part of the MessageNonce
_UADP_SIGNATURE_SIZE = 32  # HMAC-SHA256 tag length
_UADP_BLOCK_COUNTER_START = 1  # Part 14 Table 157: the BlockCounter starts at 1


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
        if len(self.SigningKey) != _UADP_SIGNING_KEY_SIZE:
            raise UaError("UADP signing key must be 32 bytes for HMAC-SHA256")
        if len(self.EncryptingKey) != policy.EncryptingKeySize:
            raise UaError(
                f"UADP encrypting key must be {policy.EncryptingKeySize} bytes for policy {self.SecurityPolicyUri}"
            )
        if len(self.KeyNonce) != _UADP_KEY_NONCE_SIZE:
            raise UaError("UADP KeyNonce must be 4 bytes")


class UadpKeyStore:
    """
    Installed UADP message security keys, grouped by SecurityGroupId.

    The writer side seals with the most recently installed key of a group.
    The reader side verifies against every installed key with the received
    SecurityTokenId, so keys stay usable for in-flight messages while a
    rotation is in progress.
    """

    def __init__(self) -> None:
        self._keys: dict[str, list[UadpSecurityKey]] = {}

    def add_key(self, security_group_id: str, key: UadpSecurityKey) -> None:
        self._keys.setdefault(security_group_id, []).append(key)

    def get_current_key(self, security_group_id: str) -> UadpSecurityKey:
        keys = self._keys.get(security_group_id)
        if not keys:
            raise UaError(f"No UADP security key installed for SecurityGroupId '{security_group_id}'")
        return keys[-1]

    def candidate_keys(self, security_token_id: int) -> list[UadpSecurityKey]:
        """
        All installed keys with the given SecurityTokenId, most recently
        installed first.
        """
        candidates: list[UadpSecurityKey] = []
        for keys in self._keys.values():
            candidates.extend(key for key in reversed(keys) if int(key.SecurityTokenId) == security_token_id)
        return candidates


class UadpMessageProtector:
    """
    Seals the UadpNetworkMessages of one writer group (Part 14 7.2.4.4.3).

    Every message gets a fresh MessageNonce: four pseudo-random bytes plus a
    per-key sequence number that starts at 1 and resets when the
    SecurityTokenId changes (Table 156). When the sequence space is exhausted
    the FORCE_KEY_RESET flag is set and stays set until a new key is used
    (Table 154 bit 3), asking the peer to force a key reset.
    """

    def __init__(
        self,
        security_group_id: str,
        security_mode: MessageSecurityMode,
        key_store: UadpKeyStore,
        rng: Callable[[int], bytes] | None = None,
    ) -> None:
        if security_mode not in (MessageSecurityMode.Sign, MessageSecurityMode.SignAndEncrypt):
            raise UaError(f"UADP message protection requires Sign or SignAndEncrypt, got {security_mode.name}")
        self._security_group_id = security_group_id
        self._encrypted = security_mode == MessageSecurityMode.SignAndEncrypt
        self._key_store = key_store
        self._rng: Callable[[int], bytes] = rng if rng is not None else os.urandom
        self._token_id: int | None = None
        self._sequence_number = 1
        self._force_key_reset = False

    def seal(self, msg: UadpNetworkMessage) -> None:
        """
        Attach the SecurityHeader, encrypt the payload region if required
        and sign the message; the prepared wire bytes are in msg.Sealed.
        """
        key = self._key_store.get_current_key(self._security_group_id)
        policy = get_uadp_security_policy(key.SecurityPolicyUri)
        token_id = int(key.SecurityTokenId)
        if self._token_id != token_id:
            self._token_id = token_id
            self._sequence_number = 1
            self._force_key_reset = False
        seq, force = self._next_sequence()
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
    Messages that fail verification raise UaError and must be dropped.
    The FORCE_KEY_RESET flag is authenticated like the rest of the
    SecurityHeader; acting on it (forcing a key pull) is part of the S4
    state integration.
    """

    def __init__(self, key_store: UadpKeyStore) -> None:
        self._key_store = key_store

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
        return Buffer(region[: len(region) - footer_size])

    def _find_key(self, prefix: bytes, region: bytes, signature: bytes, token_id: int) -> UadpSecurityKey:
        for key in self._key_store.candidate_keys(token_id):
            if hmac.compare_digest(hmac_sha256(key.SigningKey, prefix + region), signature):
                return key
        raise UaError("UADP message signature verification failed")
