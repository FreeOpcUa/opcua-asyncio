"""
Known-answer tests for the low-level crypto helpers used by the PubSub
UADP security policies.

The PubSub-Aes128-CTR / PubSub-Aes256-CTR vectors reproduce the known-answer
constants of the open62541 test suite
(tests/encryption/check_pubsub_securitypolicy_crypto.c), which were generated
with OpenSSL from the NIST SP 800-38A F.5 plaintexts and a counter block of
``keyNonce || messageNonce || 00000001`` (Part 14 7.2.4.4.3.2 Table 157 fixes
the block counter to 1).
"""

from asyncua.crypto.uacrypto import aes_ctr_crypt, hmac_sha256

# NIST SP 800-38A F.5 plaintext, four AES blocks.
_KAT_PLAINTEXT = bytes.fromhex(
    "6bc1bee22e409f96e93d7e117393172a"
    "ae2d8a571e03ac9c9eb76fac45af8e51"
    "30c81c46a35ce411e5fbc1191a0a52ef"
    "f69f2445df4f9b17ad2b417be66c3710"
)

# keyNonce f0f1f2f3, messageNonce f4f5f6f7f8f9fafb, block counter 00000001.
_KAT_INIT_VEC = bytes.fromhex("f0f1f2f3f4f5f6f7f8f9fafb00000001")

_KAT_AES128_KEY = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
_KAT_AES128_CIPHERTEXT = bytes.fromhex(
    "288028c71599c5a8dd53c2671b86b813"
    "ab25397ad21f8b4b94892b65cf891edd"
    "d47cfd8d0ecd23a4eb8c0558454a6344"
    "11420717b4d2cc75b72399a9c5897f66"
)

_KAT_AES256_KEY = bytes.fromhex("603deb1015ca71be2b73aef0857d77811f352c073b6108d72d9810a30914dff4")
_KAT_AES256_CIPHERTEXT = bytes.fromhex(
    "7b7a7d8385f881f33233d9fb0473d42f"
    "70de903ed0a9938a91f3b5294d2a74d0"
    "dc4e5c9b9724d802feab38e87351297e"
    "f1f94078b1047a78610747e68c0fa876"
)


def test_aes_ctr_aes128_known_answer() -> None:
    assert aes_ctr_crypt(_KAT_AES128_KEY, _KAT_INIT_VEC, _KAT_PLAINTEXT) == _KAT_AES128_CIPHERTEXT


def test_aes_ctr_aes256_known_answer() -> None:
    assert aes_ctr_crypt(_KAT_AES256_KEY, _KAT_INIT_VEC, _KAT_PLAINTEXT) == _KAT_AES256_CIPHERTEXT


def test_aes_ctr_partial_last_block() -> None:
    # Stream cipher: a 37-byte input uses only the keystream prefix of the
    # first and last counter blocks and must never pad.
    data = _KAT_PLAINTEXT[:37]
    expected = _KAT_AES128_CIPHERTEXT[:37]
    assert aes_ctr_crypt(_KAT_AES128_KEY, _KAT_INIT_VEC, data) == expected


def test_aes_ctr_roundtrip() -> None:
    for key in (_KAT_AES128_KEY, _KAT_AES256_KEY):
        assert aes_ctr_crypt(key, _KAT_INIT_VEC, aes_ctr_crypt(key, _KAT_INIT_VEC, _KAT_PLAINTEXT)) == _KAT_PLAINTEXT


def test_aes_ctr_nist_initial_counter_vector() -> None:
    # NIST SP 800-38A F.5.1 CTR-AES128.Encrypt block #1 with the NIST initial
    # counter block; pins that the whole 128-bit init_vec is used as-is.
    init_vec = bytes.fromhex("f0f1f2f3f4f5f6f7f8f9fafbfcfdfeff")
    ciphertext = bytes.fromhex("874d6191b620e3261bef6864990db6ce")
    assert aes_ctr_crypt(_KAT_AES128_KEY, init_vec, _KAT_PLAINTEXT[:16]) == ciphertext


def test_hmac_sha256_known_answer() -> None:
    signing_key = bytes(range(32))
    expected = bytes.fromhex("615ea0488ce0a5d8a602f885ce9f54b355caeb118892ef3a645eccda1c391931")
    assert hmac_sha256(signing_key, _KAT_PLAINTEXT) == expected
