"""
Tests for the UADP message security engine (Part 14 7.2.4.4.3, PubSub
security policies with HMAC-SHA256 signing and AES-CTR encryption).
"""

import pytest

from asyncua.common.utils import Buffer
from asyncua.crypto.uacrypto import hmac_sha256
from asyncua.pubsub.security import (
    SECURITY_POLICY_PUBSUB_AES128_CTR,
    SECURITY_POLICY_PUBSUB_AES256_CTR,
    UadpKeyExpiredError,
    UadpKeyNotAvailableError,
    UadpKeyStaleError,
    UadpKeyStore,
    UadpMessageProtector,
    UadpSecurityContext,
    UadpSecurityKey,
    UadpUnknownSecurityTokenError,
    get_uadp_security_policy,
)
from asyncua.pubsub.uadp import (
    UadpDataSetMessageHeader,
    UadpDataSetVariant,
    UadpDiscoveryProbe,
    UadpNetworkMessage,
    UadpSecurityFlags,
    UadpSecurityHeader,
)
from asyncua.ua.uaerrors import UaError
from asyncua.ua.uaprotocol_auto import MessageSecurityMode
from asyncua.ua.uatypes import Byte, UInt16, UInt32, Variant

GROUP = "SecurityGroup1"


def _key(token: int, policy_uri: str = SECURITY_POLICY_PUBSUB_AES128_CTR) -> UadpSecurityKey:
    encrypting_size = 16 if policy_uri == SECURITY_POLICY_PUBSUB_AES128_CTR else 32
    return UadpSecurityKey(
        SecurityTokenId=token,
        SecurityPolicyUri=policy_uri,
        SigningKey=bytes([token]) * 32,
        EncryptingKey=bytes([token + 1]) * encrypting_size,
        KeyNonce=bytes([token + 2]) * 4,
    )


def _fixed_rng(size: int) -> bytes:
    return b"\x5a" * size


def _probe_msg() -> UadpNetworkMessage:
    return UadpNetworkMessage(Payload=UadpDiscoveryProbe(ProbeType=Byte(2)))


def test_unknown_security_policy_is_rejected() -> None:
    with pytest.raises(UaError):
        get_uadp_security_policy("http://opcfoundation.org/UA/SecurityPolicy#Aes256-Sha256-RsaPss")


def test_key_material_sizes_are_validated() -> None:
    with pytest.raises(UaError):  # signing key must be 32 bytes
        UadpSecurityKey(
            SecurityTokenId=1,
            SecurityPolicyUri=SECURITY_POLICY_PUBSUB_AES128_CTR,
            SigningKey=bytes(16),
            EncryptingKey=bytes(16),
            KeyNonce=bytes(4),
        )
    with pytest.raises(UaError):  # AES-128-CTR takes a 16-byte encrypting key
        UadpSecurityKey(
            SecurityTokenId=1,
            SecurityPolicyUri=SECURITY_POLICY_PUBSUB_AES128_CTR,
            SigningKey=bytes(32),
            EncryptingKey=bytes(32),
            KeyNonce=bytes(4),
        )
    with pytest.raises(UaError):  # KeyNonce is 4 bytes (Table 157)
        UadpSecurityKey(
            SecurityTokenId=1,
            SecurityPolicyUri=SECURITY_POLICY_PUBSUB_AES128_CTR,
            SigningKey=bytes(32),
            EncryptingKey=bytes(16),
            KeyNonce=bytes(8),
        )


def test_protector_rejects_unsecured_mode() -> None:
    with pytest.raises(UaError):
        UadpMessageProtector(GROUP, MessageSecurityMode.None_, UadpKeyStore())


def test_seal_without_installed_key_is_rejected() -> None:
    protector = UadpMessageProtector(GROUP, MessageSecurityMode.Sign, UadpKeyStore())
    with pytest.raises(UaError):
        protector.seal(_probe_msg())


def test_nonce_layout_and_sequence_increment() -> None:
    # Table 156: MessageNonce = Random[4] + SequenceNumber[4] little-endian,
    # starting at 1 and increasing per message.
    store = UadpKeyStore()
    store.add_key(GROUP, _key(7))
    protector = UadpMessageProtector(GROUP, MessageSecurityMode.SignAndEncrypt, store, rng=_fixed_rng)
    msgs = [_probe_msg(), _probe_msg()]
    for msg in msgs:
        protector.seal(msg)
        assert msg.SecurityHeader is not None
    assert msgs[0].SecurityHeader.MessageNonce == b"\x5a" * 4 + (1).to_bytes(4, "little")
    assert msgs[1].SecurityHeader.MessageNonce == b"\x5a" * 4 + (2).to_bytes(4, "little")


def test_nonce_sequence_resets_on_key_change() -> None:
    store = UadpKeyStore()
    store.add_key(GROUP, _key(7))
    protector = UadpMessageProtector(GROUP, MessageSecurityMode.Sign, store, rng=_fixed_rng)
    msg1 = _probe_msg()
    protector.seal(msg1)
    store.add_key(GROUP, _key(8))
    msg2 = _probe_msg()
    protector.seal(msg2)
    assert msg1.SecurityHeader.SecurityTokenId == UInt32(7)
    assert msg1.SecurityHeader.MessageNonce.endswith((1).to_bytes(4, "little"))
    assert msg2.SecurityHeader.SecurityTokenId == UInt32(8)
    assert msg2.SecurityHeader.MessageNonce.endswith((1).to_bytes(4, "little"))


def test_force_key_reset_on_sequence_wrap() -> None:
    store = UadpKeyStore()
    store.add_key(GROUP, _key(7))
    protector = UadpMessageProtector(GROUP, MessageSecurityMode.Sign, store, rng=_fixed_rng)
    protector.seal(_probe_msg())  # initializes the per-key sequence with 1
    protector._sequence_number = 0xFFFFFFFF
    msg = _probe_msg()
    protector.seal(msg)
    assert msg.SecurityHeader.MessageNonce.endswith((0xFFFFFFFF).to_bytes(4, "little"))
    assert UadpSecurityFlags.FORCE_KEY_RESET not in msg.SecurityHeader.SecurityFlags
    msg = _probe_msg()
    protector.seal(msg)
    assert msg.SecurityHeader.MessageNonce.endswith((1).to_bytes(4, "little"))
    assert UadpSecurityFlags.FORCE_KEY_RESET in msg.SecurityHeader.SecurityFlags
    # Table 154 bit 3: the flag stays set until the new key is used.
    msg = _probe_msg()
    protector.seal(msg)
    assert msg.SecurityHeader.MessageNonce.endswith((2).to_bytes(4, "little"))
    assert UadpSecurityFlags.FORCE_KEY_RESET in msg.SecurityHeader.SecurityFlags
    store.add_key(GROUP, _key(8))
    msg = _probe_msg()
    protector.seal(msg)
    assert msg.SecurityHeader.SecurityTokenId == UInt32(8)
    assert UadpSecurityFlags.FORCE_KEY_RESET not in msg.SecurityHeader.SecurityFlags


@pytest.mark.parametrize("policy_uri", [SECURITY_POLICY_PUBSUB_AES128_CTR, SECURITY_POLICY_PUBSUB_AES256_CTR])
@pytest.mark.parametrize("mode", [MessageSecurityMode.Sign, MessageSecurityMode.SignAndEncrypt])
def test_protect_unprotect_roundtrip(policy_uri: str, mode: MessageSecurityMode) -> None:
    store = UadpKeyStore()
    store.add_key(GROUP, _key(7, policy_uri))
    protector = UadpMessageProtector(GROUP, mode, store, rng=_fixed_rng)
    context = UadpSecurityContext(store)
    msg = _probe_msg()
    protector.seal(msg)
    assert msg.SecurityHeader.SecurityFlags == (
        UadpSecurityFlags.SIGNED | UadpSecurityFlags.ENCRYPTED
        if mode == MessageSecurityMode.SignAndEncrypt
        else UadpSecurityFlags.SIGNED
    )
    decoded = UadpNetworkMessage.from_binary(Buffer(msg.Sealed), unprotect=context.unprotect)
    assert decoded.Payload == msg.Payload
    assert decoded.SecurityHeader.SecurityTokenId == UInt32(7)
    assert decoded.SecurityHeader.MessageNonce == msg.SecurityHeader.MessageNonce
    assert decoded.Signature == msg.Signature
    assert decoded.SecurityFooter == b""


def test_from_binary_rejects_security_header_without_unprotect_hook() -> None:
    # Part 14 7.2.4.4.3.2: a Subscriber shall verify the signature before
    # processing the payload. A protocol without an unprotect hook (e.g. the
    # discovery listener) must fail closed instead of parsing an unverified
    # payload; the hook path keeps parsing. Sign mode keeps the payload
    # cleartext, so only the missing verification — not a parse error — can
    # stop the hookless parse.
    store = UadpKeyStore()
    store.add_key(GROUP, _key(7))
    protector = UadpMessageProtector(GROUP, MessageSecurityMode.Sign, store, rng=_fixed_rng)
    msg = _probe_msg()
    protector.seal(msg)
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(msg.to_binary()))
    decoded = UadpNetworkMessage.from_binary(Buffer(msg.to_binary()), unprotect=UadpSecurityContext(store).unprotect)
    assert decoded.Payload == msg.Payload


def test_encrypted_sign_mode_keeps_payload_cleartext() -> None:
    # In Sign mode only the signature is added; the payload stays cleartext.
    store = UadpKeyStore()
    store.add_key(GROUP, _key(7))
    protector = UadpMessageProtector(GROUP, MessageSecurityMode.Sign, store, rng=_fixed_rng)
    msg = _probe_msg()
    protector.seal(msg)
    assert msg.Sealed[:-32].endswith(b"\x02")  # the Discovery Probe payload


def test_dataset_message_roundtrip_encrypted() -> None:
    # A count=1 DataSetMessage is not self-describing; the unprotect hook
    # must hand exactly the payload back or the footer/keystream would leak
    # into the DataSetMessage.
    store = UadpKeyStore()
    store.add_key(GROUP, _key(7))
    protector = UadpMessageProtector(GROUP, MessageSecurityMode.SignAndEncrypt, store, rng=_fixed_rng)
    context = UadpSecurityContext(store)
    msg = UadpNetworkMessage(Payload=[UadpDataSetVariant(UadpDataSetMessageHeader(), [Variant.from_python(42)])])
    protector.seal(msg)
    decoded = UadpNetworkMessage.from_binary(Buffer(msg.Sealed), unprotect=context.unprotect)
    assert isinstance(decoded.Payload, list)
    assert len(decoded.Payload) == 1
    assert decoded.Payload[0].Data == [Variant.from_python(42)]


def test_unprotect_splits_security_footer() -> None:
    # Neither CTR stack emits a SecurityFooter, but the reader must split it
    # from the decrypted region so a count=1 payload is not extended by it.
    store = UadpKeyStore()
    key = _key(7)
    store.add_key(GROUP, key)
    msg = UadpNetworkMessage(
        Payload=UadpDiscoveryProbe(ProbeType=Byte(2)),
        SecurityHeader=UadpSecurityHeader(
            SecurityFlags=UadpSecurityFlags.SIGNED | UadpSecurityFlags.SECURITY_FOOTER,
            SecurityTokenId=UInt32(7),
            NonceLength=Byte(8),
            MessageNonce=bytes(range(1, 9)),
            SecurityFooterSize=UInt16(2),
        ),
        SecurityFooter=b"\x01\x02",
    )
    prefix = msg._pack_prefix()
    region = msg._pack_payload_bytes() + msg.SecurityFooter
    msg.Signature = hmac_sha256(key.SigningKey, prefix + region)
    msg.Sealed = prefix + region + msg.Signature
    context = UadpSecurityContext(store)
    decoded = UadpNetworkMessage.from_binary(Buffer(msg.Sealed), unprotect=context.unprotect)
    assert decoded.Payload == msg.Payload
    assert decoded.SecurityFooter == b"\x01\x02"
    assert decoded.Signature == msg.Signature


def test_tampered_payload_is_rejected() -> None:
    store = UadpKeyStore()
    store.add_key(GROUP, _key(7))
    protector = UadpMessageProtector(GROUP, MessageSecurityMode.SignAndEncrypt, store, rng=_fixed_rng)
    context = UadpSecurityContext(store)
    msg = _probe_msg()
    protector.seal(msg)
    tampered = bytearray(msg.Sealed)
    tampered[len(tampered) - 33] ^= 0x01  # a payload byte in front of the signature
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(bytes(tampered)), unprotect=context.unprotect)


def test_tampered_signature_is_rejected() -> None:
    store = UadpKeyStore()
    store.add_key(GROUP, _key(7))
    protector = UadpMessageProtector(GROUP, MessageSecurityMode.SignAndEncrypt, store, rng=_fixed_rng)
    context = UadpSecurityContext(store)
    msg = _probe_msg()
    protector.seal(msg)
    tampered = bytearray(msg.Sealed)
    tampered[-1] ^= 0x01
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(bytes(tampered)), unprotect=context.unprotect)


def test_tampered_prefix_is_rejected() -> None:
    # The signature covers the whole message prefix (Part 14 7.2.4.4.3.1),
    # so tampering the cleartext SecurityHeader must fail as well.
    store = UadpKeyStore()
    store.add_key(GROUP, _key(7))
    protector = UadpMessageProtector(GROUP, MessageSecurityMode.SignAndEncrypt, store, rng=_fixed_rng)
    context = UadpSecurityContext(store)
    msg = _probe_msg()
    protector.seal(msg)
    tampered = bytearray(msg.Sealed)
    tampered[4] ^= 0x01  # inside the SecurityTokenId
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(bytes(tampered)), unprotect=context.unprotect)


def test_same_token_with_wrong_key_material_is_rejected() -> None:
    store = UadpKeyStore()
    store.add_key(GROUP, _key(7))
    protector = UadpMessageProtector(GROUP, MessageSecurityMode.SignAndEncrypt, store, rng=_fixed_rng)
    msg = _probe_msg()
    protector.seal(msg)
    other = UadpKeyStore()
    other.add_key(
        GROUP,
        UadpSecurityKey(
            SecurityTokenId=7,
            SecurityPolicyUri=SECURITY_POLICY_PUBSUB_AES128_CTR,
            SigningKey=b"\xee" * 32,
            EncryptingKey=bytes(16),
            KeyNonce=bytes(4),
        ),
    )
    context = UadpSecurityContext(other)
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(msg.Sealed), unprotect=context.unprotect)


def test_unknown_security_token_is_rejected() -> None:
    store = UadpKeyStore()
    store.add_key(GROUP, _key(7))
    protector = UadpMessageProtector(GROUP, MessageSecurityMode.SignAndEncrypt, store, rng=_fixed_rng)
    msg = _probe_msg()
    protector.seal(msg)
    context = UadpSecurityContext(UadpKeyStore())
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(msg.Sealed), unprotect=context.unprotect)


def test_security_header_without_signature_is_rejected() -> None:
    wire = (
        bytes([0x81, 0x90, 0x04])  # UADP version 1, SecurityHeader and ExtendedFlags2, probe payload
        + bytes([0x00])  # SecurityFlags: none
        + (7).to_bytes(4, "little")  # SecurityTokenId 7
        + bytes([0x00])  # NonceLength
        + bytes([0x02])  # Discovery Probe ProbeType
    )
    context = UadpSecurityContext(UadpKeyStore())
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(wire), unprotect=context.unprotect)


def test_two_key_overlap_window() -> None:
    # During a rotation the reader must still verify messages sealed with
    # the previous key while the writer already uses the new one.
    store = UadpKeyStore()
    store.add_key(GROUP, _key(7))
    protector = UadpMessageProtector(GROUP, MessageSecurityMode.SignAndEncrypt, store, rng=_fixed_rng)
    old = _probe_msg()
    protector.seal(old)
    store.add_key(GROUP, _key(8))  # rotation
    new = _probe_msg()
    protector.seal(new)
    context = UadpSecurityContext(store)
    decoded_old = UadpNetworkMessage.from_binary(Buffer(old.Sealed), unprotect=context.unprotect)
    decoded_new = UadpNetworkMessage.from_binary(Buffer(new.Sealed), unprotect=context.unprotect)
    assert old.SecurityHeader.SecurityTokenId == UInt32(7)
    assert new.SecurityHeader.SecurityTokenId == UInt32(8)
    assert decoded_old.Payload == old.Payload
    assert decoded_new.Payload == new.Payload


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def test_missing_security_group_has_no_key_material() -> None:
    store = UadpKeyStore()
    with pytest.raises(UadpKeyNotAvailableError):
        store.get_current_key("OtherGroup")
    assert not store.has_keys("OtherGroup")


def test_install_key_set_validity_windows() -> None:
    # Part 14 8.3.2: the first pulled key is current until TimeToNextKey
    # elapses, every following key for KeyLifetime.
    clock = _FakeClock()
    store = UadpKeyStore(clock=clock)
    store.install_key_set(GROUP, [_key(7), _key(8)], first_token_id=7, time_to_next_key=10.0, key_lifetime=20.0)
    assert store.get_current_key(GROUP).SecurityTokenId == 7
    clock.now += 9.999
    assert store.get_current_key(GROUP).SecurityTokenId == 7
    clock.now += 0.001  # t0 + TimeToNextKey: the first key expires
    assert store.get_current_key(GROUP).SecurityTokenId == 8
    clock.now += 25.0  # the second key expires as well
    with pytest.raises(UadpKeyExpiredError):
        store.get_current_key(GROUP)
    assert store.has_keys(GROUP)


def test_install_key_set_merge_rules() -> None:
    # Part 14 8.3.2: a known FirstTokenId replaces the list from that
    # position on, the token following the last installed one appends, an
    # unknown token discards and replaces the list.
    store = UadpKeyStore()

    def tokens() -> list[int]:
        return [int(entry.key.SecurityTokenId) for entry in store._keys[GROUP]]

    store.install_key_set(GROUP, [_key(7), _key(8)], first_token_id=7, time_to_next_key=10.0, key_lifetime=20.0)
    assert tokens() == [7, 8]
    # Known token 8: replace from that position on.
    store.install_key_set(GROUP, [_key(8), _key(9)], first_token_id=8, time_to_next_key=10.0, key_lifetime=20.0)
    assert tokens() == [7, 8, 9]
    # Token 10 follows the last installed token 9: append.
    store.install_key_set(GROUP, [_key(10), _key(11)], first_token_id=10, time_to_next_key=10.0, key_lifetime=20.0)
    assert tokens() == [7, 8, 9, 10, 11]
    # Unknown token 20: discard and replace.
    store.install_key_set(GROUP, [_key(20), _key(21)], first_token_id=20, time_to_next_key=10.0, key_lifetime=20.0)
    assert tokens() == [20, 21]


def test_install_key_set_caps_the_installed_list() -> None:
    store = UadpKeyStore()
    keys = [_key(token) for token in range(1, 25)]
    store.install_key_set(GROUP, keys, first_token_id=1, time_to_next_key=10.0, key_lifetime=20.0)
    assert [int(entry.key.SecurityTokenId) for entry in store._keys[GROUP]] == list(range(9, 25))


def test_protector_sequence_resets_on_windowed_key_rotation() -> None:
    # Table 156: the sequence number resets when the key material changes;
    # with pulled keys the current key changes at the validity window edge.
    clock = _FakeClock()
    store = UadpKeyStore(clock=clock)
    store.install_key_set(GROUP, [_key(7), _key(8)], first_token_id=7, time_to_next_key=10.0, key_lifetime=20.0)
    protector = UadpMessageProtector(GROUP, MessageSecurityMode.Sign, store, rng=_fixed_rng, clock=clock)
    msg1 = _probe_msg()
    protector.seal(msg1)
    clock.now += 10.0  # rotate to the next key
    msg2 = _probe_msg()
    protector.seal(msg2)
    assert msg1.SecurityHeader.SecurityTokenId == UInt32(7)
    assert msg1.SecurityHeader.MessageNonce.endswith((1).to_bytes(4, "little"))
    assert msg2.SecurityHeader.SecurityTokenId == UInt32(8)
    assert msg2.SecurityHeader.MessageNonce.endswith((1).to_bytes(4, "little"))


def test_force_key_reset_pins_key_for_the_grace_period() -> None:
    # Table 154 bit 3: after the sequence space is exhausted the old key
    # stays pinned for at least five times the KeepAliveTime; once the grace
    # period elapsed, the new key is used and the flag clears.
    clock = _FakeClock()
    store = UadpKeyStore(clock=clock)
    store.add_key(GROUP, _key(7))
    protector = UadpMessageProtector(
        GROUP, MessageSecurityMode.Sign, store, rng=_fixed_rng, keep_alive_time=2.0, clock=clock
    )
    protector.seal(_probe_msg())  # initializes the per-key sequence with 1
    protector._sequence_number = 0xFFFFFFFF
    protector.seal(_probe_msg())  # consumes the maximum sequence number
    msg = _probe_msg()
    protector.seal(msg)  # sequence wraps: flag set, key 7 pinned
    store.add_key(GROUP, _key(8))
    # Within the grace period (2 s * 5): keep the pinned key and the flag.
    msg = _probe_msg()
    protector.seal(msg)
    assert msg.SecurityHeader.SecurityTokenId == UInt32(7)
    assert UadpSecurityFlags.FORCE_KEY_RESET in msg.SecurityHeader.SecurityFlags
    # Past the grace period: switch to the new key and clear the flag.
    clock.now += 10.0
    msg = _probe_msg()
    protector.seal(msg)
    assert msg.SecurityHeader.SecurityTokenId == UInt32(8)
    assert UadpSecurityFlags.FORCE_KEY_RESET not in msg.SecurityHeader.SecurityFlags


def test_force_key_reset_keeps_pinned_key_without_new_material() -> None:
    # No new key arrived during the grace period: keep pinning the old key
    # and keep the flag set until a key rotation happens.
    clock = _FakeClock()
    store = UadpKeyStore(clock=clock)
    store.add_key(GROUP, _key(7))
    protector = UadpMessageProtector(
        GROUP, MessageSecurityMode.Sign, store, rng=_fixed_rng, keep_alive_time=1.0, clock=clock
    )
    protector.seal(_probe_msg())  # initializes the per-key sequence with 1
    protector._sequence_number = 0xFFFFFFFF
    protector.seal(_probe_msg())  # consumes the maximum sequence number
    msg = _probe_msg()
    protector.seal(msg)  # sequence wraps: flag set, key 7 pinned
    clock.now += 60.0  # grace period elapsed, but no new key
    msg = _probe_msg()
    protector.seal(msg)
    assert msg.SecurityHeader.SecurityTokenId == UInt32(7)
    assert UadpSecurityFlags.FORCE_KEY_RESET in msg.SecurityHeader.SecurityFlags


def test_unknown_security_token_raises_the_repull_error() -> None:
    # Part 14 8.3.2: an unknown SecurityTokenId must be distinguishable so
    # the application pulls new keys before the message can be verified.
    store = UadpKeyStore()
    store.add_key(GROUP, _key(7))
    protector = UadpMessageProtector(GROUP, MessageSecurityMode.SignAndEncrypt, store, rng=_fixed_rng)
    msg = _probe_msg()
    protector.seal(msg)
    context = UadpSecurityContext(UadpKeyStore())
    with pytest.raises(UadpUnknownSecurityTokenError) as exc_info:
        UadpNetworkMessage.from_binary(Buffer(msg.Sealed), unprotect=context.unprotect)
    assert exc_info.value.token_id == 7
    assert isinstance(exc_info.value, UaError)


def test_force_key_reset_callback_fires_after_verification() -> None:
    # Table 154 bit 3: the flag is authenticated like the rest of the
    # SecurityHeader; act on it only once the message verified.
    store = UadpKeyStore()
    store.add_key(GROUP, _key(7))
    protector = UadpMessageProtector(GROUP, MessageSecurityMode.Sign, store, rng=_fixed_rng)
    protector.seal(_probe_msg())  # initializes the per-key sequence with 1
    protector._sequence_number = 0xFFFFFFFF
    protector.seal(_probe_msg())  # consumes the maximum sequence number
    msg = _probe_msg()
    protector.seal(msg)  # sequence wraps: FORCE_KEY_RESET flag set
    assert UadpSecurityFlags.FORCE_KEY_RESET in msg.SecurityHeader.SecurityFlags
    seen: list[int] = []
    context = UadpSecurityContext(store, on_force_key_reset=seen.append)
    decoded = UadpNetworkMessage.from_binary(Buffer(msg.Sealed), unprotect=context.unprotect)
    assert decoded.SecurityHeader.SecurityFlags & UadpSecurityFlags.FORCE_KEY_RESET
    assert seen == [7]
    # A message that fails verification must not trigger the callback.
    tampered = bytearray(msg.Sealed)
    tampered[len(tampered) - 33] ^= 0x01  # a payload byte in front of the signature
    seen.clear()
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(bytes(tampered)), unprotect=context.unprotect)
    assert seen == []


def test_force_key_reset_callback_does_not_fire_when_message_is_dropped_after_verification() -> None:
    # Table 154 bit 3: the message verified but is still dropped (here the
    # NonceLength does not match the policy); the callback must not have fired.
    store = UadpKeyStore()
    key = _key(7)
    store.add_key(GROUP, key)
    msg = UadpNetworkMessage(
        Payload=UadpDiscoveryProbe(ProbeType=Byte(2)),
        SecurityHeader=UadpSecurityHeader(
            SecurityFlags=UadpSecurityFlags.SIGNED | UadpSecurityFlags.ENCRYPTED | UadpSecurityFlags.FORCE_KEY_RESET,
            SecurityTokenId=UInt32(7),
            NonceLength=Byte(4),
            MessageNonce=bytes(4),
        ),
    )
    prefix = msg._pack_prefix()
    region = msg._pack_payload_bytes()
    msg.Signature = hmac_sha256(key.SigningKey, prefix + region)
    msg.Sealed = prefix + region + msg.Signature
    seen: list[int] = []
    context = UadpSecurityContext(store, on_force_key_reset=seen.append)
    with pytest.raises(UaError):
        UadpNetworkMessage.from_binary(Buffer(msg.Sealed), unprotect=context.unprotect)
    assert seen == []


def test_subscriber_stops_processing_keys_older_than_two_key_lifetime() -> None:
    # Part 14 6.2.12.2: a Subscriber receiving messages for a key longer
    # than two times the KeyLifetime shall stop processing them.
    clock = _FakeClock()
    store = UadpKeyStore(clock=clock)
    store.install_key_set(GROUP, [_key(7), _key(8)], first_token_id=7, time_to_next_key=10.0, key_lifetime=20.0)
    protector = UadpMessageProtector(GROUP, MessageSecurityMode.Sign, store, rng=_fixed_rng, clock=clock)
    msg = _probe_msg()
    protector.seal(msg)
    context = UadpSecurityContext(store)
    UadpNetworkMessage.from_binary(Buffer(msg.Sealed), unprotect=context.unprotect)
    clock.now += 39.0  # the key is still younger than two times the KeyLifetime (40 s)
    UadpNetworkMessage.from_binary(Buffer(msg.Sealed), unprotect=context.unprotect)
    clock.now += 1.0
    with pytest.raises(UadpKeyStaleError) as exc_info:
        UadpNetworkMessage.from_binary(Buffer(msg.Sealed), unprotect=context.unprotect)
    assert exc_info.value.token_id == 7


def test_keys_installed_without_timing_never_become_stale() -> None:
    # Programmatically installed keys carry no KeyLifetime; the 6.2.12.2
    # deadline does not apply to them.
    clock = _FakeClock()
    store = UadpKeyStore(clock=clock)
    store.add_key(GROUP, _key(7))
    protector = UadpMessageProtector(GROUP, MessageSecurityMode.Sign, store, rng=_fixed_rng, clock=clock)
    msg = _probe_msg()
    protector.seal(msg)
    clock.now += 10_000.0
    context = UadpSecurityContext(store)
    decoded = UadpNetworkMessage.from_binary(Buffer(msg.Sealed), unprotect=context.unprotect)
    assert decoded.Payload == msg.Payload
