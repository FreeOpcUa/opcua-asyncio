from __future__ import annotations

import logging
import struct
import time
from abc import ABC, ABCMeta, abstractmethod
from collections.abc import Sequence
from typing import TYPE_CHECKING, TypeVar

from cryptography.hazmat.primitives.asymmetric import rsa

from ..ua import MessageSecurityMode, SecurityPolicyType, UaError

if TYPE_CHECKING:
    from collections.abc import Callable

    from cryptography import x509
    from cryptography.hazmat.primitives.asymmetric.types import PrivateKeyTypes

    from ..crypto.permission_rules import PermissionRuleset

from ..crypto import uacrypto

_logger = logging.getLogger(__name__)

_T = TypeVar("_T")


def _required(holder: _T | None, name: str) -> _T:
    if holder is None:
        raise AttributeError(f"{name} is not set")
    return holder


def _optional_der_from_x509(cert: x509.Certificate | None) -> bytes | None:
    if cert is None:
        return None
    return uacrypto.der_from_x509(cert)


def _peer_certificate(peer_cert: bytes | x509.Certificate | None) -> x509.Certificate:
    if isinstance(peer_cert, bytes):
        peer_cert = uacrypto.x509_from_der(peer_cert)
    if peer_cert is None:
        raise UaError("This security policy needs the peer certificate")
    return peer_cert


def _rsa_private_key(host_privkey: PrivateKeyTypes | None) -> rsa.RSAPrivateKey:
    if not isinstance(host_privkey, rsa.RSAPrivateKey):
        raise UaError(f"This security policy needs an RSA private key, got {type(host_privkey).__name__}")
    return host_privkey


class Signer:
    """
    Abstract base class for cryptographic signature algorithm
    """

    __metaclass__ = ABCMeta

    @abstractmethod
    def signature_size(self) -> int:
        pass

    @abstractmethod
    def signature(self, data: bytes) -> bytes:
        pass


class Verifier:
    """
    Abstract base class for cryptographic signature verification
    """

    __metaclass__ = ABCMeta

    @abstractmethod
    def signature_size(self) -> int:
        pass

    @abstractmethod
    def verify(self, data: bytes, signature: bytes) -> None:
        pass

    def reset(self) -> None:
        attrs = self.__dict__
        for k in attrs:
            attrs[k] = None


class Encryptor:
    """
    Abstract base class for encryption algorithm
    """

    __metaclass__ = ABCMeta

    @abstractmethod
    def plain_block_size(self) -> int:
        pass

    @abstractmethod
    def encrypted_block_size(self) -> int:
        pass

    @abstractmethod
    def encrypt(self, data: bytes) -> bytes:
        pass


class Decryptor:
    """
    Abstract base class for decryption algorithm
    """

    __metaclass__ = ABCMeta

    @abstractmethod
    def plain_block_size(self) -> int:
        pass

    @abstractmethod
    def encrypted_block_size(self) -> int:
        pass

    @abstractmethod
    def decrypt(self, data: bytes) -> bytes:
        pass

    def reset(self) -> None:
        attrs = self.__dict__
        for k in attrs:
            attrs[k] = None


class CryptographyNone:
    """
    Base class for symmetric/asymmetric cryptography
    """

    def __init__(self) -> None:
        self._use_prev_key = False

    @property
    def use_prev_key(self) -> bool:
        return self._use_prev_key

    @use_prev_key.setter
    def use_prev_key(self, value: bool) -> None:
        self._use_prev_key = value

    def plain_block_size(self) -> int:
        """
        Size of plain text block for block cipher.
        """
        return 1

    def encrypted_block_size(self) -> int:
        """
        Size of encrypted text block for block cipher.
        """
        return 1

    def padding(self, size: int) -> bytes:
        """
        Create padding for a block of given size.
        plain_size = size + len(padding) + signature_size()
        plain_size = N * plain_block_size()
        """
        return b""

    def min_padding_size(self) -> int:
        return 0

    def signature_size(self) -> int:
        return 0

    def signature(self, data: bytes) -> bytes:
        return b""

    def encrypt(self, data: bytes) -> bytes:
        return data

    def decrypt(self, data: bytes) -> bytes:
        return data

    def vsignature_size(self) -> int:
        return 0

    def verify(self, data: bytes, signature: bytes) -> None:
        """
        Verify signature and raise exception if signature is invalid
        """

    def remove_padding(self, data: bytes) -> bytes:
        return data


class Cryptography(CryptographyNone):
    """
    Security policy: Sign or SignAndEncrypt
    """

    def __init__(self, mode: MessageSecurityMode = MessageSecurityMode.Sign) -> None:
        self.Signer: Signer | None = None
        self.Verifier: Verifier | None = None
        self.Prev_Verifier: Verifier | None = None
        self.Encryptor: Encryptor | None = None
        self.Decryptor: Decryptor | None = None
        self.Prev_Decryptor: Decryptor | None = None
        # we turn this flag on to fallback on previous key
        self._use_prev_key = False
        self.key_expiration = 0.0
        self.prev_key_expiration = 0.0
        if mode not in (MessageSecurityMode.Sign, MessageSecurityMode.SignAndEncrypt):
            raise ValueError(f"unknown security mode {mode}")
        self.is_encrypted = mode == MessageSecurityMode.SignAndEncrypt

    @property
    def _signer(self) -> Signer:
        return _required(self.Signer, "Signer")

    @property
    def _verifier(self) -> Verifier:
        return _required(self.Verifier, "Verifier")

    @property
    def _prev_verifier(self) -> Verifier:
        return _required(self.Prev_Verifier, "Prev_Verifier")

    @property
    def _encryptor(self) -> Encryptor:
        return _required(self.Encryptor, "Encryptor")

    @property
    def _decryptor(self) -> Decryptor:
        return _required(self.Decryptor, "Decryptor")

    @property
    def _prev_decryptor(self) -> Decryptor:
        return _required(self.Prev_Decryptor, "Prev_Decryptor")

    def plain_block_size(self) -> int:
        """
        Size of plain text block for block cipher.
        """
        if self.is_encrypted:
            return self._encryptor.plain_block_size()
        return 1

    def encrypted_block_size(self) -> int:
        """
        Size of encrypted text block for block cipher.
        """
        if self.is_encrypted:
            return self._encryptor.encrypted_block_size()
        return 1

    def padding(self, size: int) -> bytes:
        """
        Create padding for a block of given size.
        plain_size = size + len(padding) + signature_size()
        plain_size = N * plain_block_size()
        """
        if not self.is_encrypted:
            return b""
        block_size = self._encryptor.plain_block_size()
        extrapad_size = 2 if self._encryptor.encrypted_block_size() > 256 else 1
        rem = (size + self.signature_size() + extrapad_size) % block_size
        if rem != 0:
            rem = block_size - rem
        data = bytes(bytearray([rem % 256])) * (rem + 1)
        if self._encryptor.encrypted_block_size() > 256:
            data += bytes(bytearray([rem >> 8]))
        return data

    def min_padding_size(self) -> int:
        if self.is_encrypted:
            return 1
        return 0

    def signature_size(self) -> int:
        return self._signer.signature_size()

    def signature(self, data: bytes) -> bytes:
        return self._signer.signature(data)

    def vsignature_size(self) -> int:
        return self._verifier.signature_size()

    def verify(self, data: bytes, signature: bytes) -> None:
        if not self.use_prev_key:
            self._verifier.verify(data, signature)
        else:
            _logger.debug("Message verification fallback: trying with previous secure channel key")
            self._prev_verifier.verify(data, signature)

    def encrypt(self, data: bytes) -> bytes:
        if self.is_encrypted:
            if not len(data) % self._encryptor.plain_block_size() == 0:
                raise ValueError
            return self._encryptor.encrypt(data)
        return data

    def decrypt(self, data: bytes) -> bytes:
        if self.is_encrypted:
            self.revolved_expired_key()
            if self.use_prev_key:
                return self._prev_decryptor.decrypt(data)
            return self._decryptor.decrypt(data)
        return data

    def revolved_expired_key(self) -> None:
        """
        Remove expired keys as soon as possible
        """
        now = time.monotonic()
        if now > self.prev_key_expiration:
            if self.Prev_Decryptor and self.Prev_Verifier:
                self.Prev_Decryptor.reset()
                self.Prev_Decryptor = None
                self.Prev_Verifier.reset()
                self.Prev_Verifier = None
                _logger.debug("Expired secure_channel keys removed")

    @property
    def use_prev_key(self) -> bool:
        if self._use_prev_key:
            if self.Prev_Decryptor and self.Prev_Verifier:
                return True
            raise uacrypto.InvalidSignature
        return False

    @use_prev_key.setter
    def use_prev_key(self, value: bool) -> None:
        self._use_prev_key = value

    def remove_padding(self, data: bytes) -> bytes:
        decryptor = self.Decryptor if not self.use_prev_key else self.Prev_Decryptor
        if self.is_encrypted:
            if _required(decryptor, "Decryptor").encrypted_block_size() > 256:
                pad_size = struct.unpack("<h", data[-2:])[0] + 2
            else:
                pad_size = bytearray(data[-1:])[0] + 1
            return data[:-pad_size]
        return data


class SignerRsa(Signer):
    def __init__(self, host_privkey: rsa.RSAPrivateKey) -> None:
        self.host_privkey = host_privkey
        self.key_size = self.host_privkey.key_size // 8

    def signature_size(self) -> int:
        return self.key_size

    def signature(self, data: bytes) -> bytes:
        return uacrypto.sign_sha1(self.host_privkey, data)


class VerifierRsa(Verifier):
    def __init__(self, peer_cert: x509.Certificate) -> None:
        self.peer_cert = peer_cert
        self.key_size = uacrypto._rsa_public_key(self.peer_cert).key_size // 8

    def signature_size(self) -> int:
        return self.key_size

    def verify(self, data: bytes, signature: bytes) -> None:
        uacrypto.verify_sha1(self.peer_cert, data, signature)


class EncryptorRsa(Encryptor):
    def __init__(
        self, peer_cert: x509.Certificate, enc_fn: Callable[[rsa.RSAPublicKey, bytes], bytes], padding_size: int
    ) -> None:
        self.peer_cert = peer_cert
        self.key_size = uacrypto._rsa_public_key(self.peer_cert).key_size // 8
        self.encryptor = enc_fn
        self.padding_size = padding_size

    def plain_block_size(self) -> int:
        return self.key_size - self.padding_size

    def encrypted_block_size(self) -> int:
        return self.key_size

    def encrypt(self, data: bytes) -> bytes:
        encrypted = b""
        block_size = self.plain_block_size()
        for i in range(0, len(data), block_size):
            encrypted += self.encryptor(uacrypto._rsa_public_key(self.peer_cert), data[i : i + block_size])
        return encrypted


class DecryptorRsa(Decryptor):
    def __init__(
        self,
        host_privkey: rsa.RSAPrivateKey,
        dec_fn: Callable[[rsa.RSAPrivateKey, bytes], bytes],
        padding_size: int,
    ) -> None:
        self.host_privkey = host_privkey
        self.key_size = self.host_privkey.key_size // 8
        self.decryptor = dec_fn
        self.padding_size = padding_size

    def plain_block_size(self) -> int:
        return self.key_size - self.padding_size

    def encrypted_block_size(self) -> int:
        return self.key_size

    def decrypt(self, data: bytes) -> bytes:
        decrypted = b""
        block_size = self.encrypted_block_size()
        for i in range(0, len(data), block_size):
            decrypted += self.decryptor(self.host_privkey, data[i : i + block_size])
        return decrypted


class SignerAesCbc(Signer):
    def __init__(self, key: bytes) -> None:
        self.key = key

    def signature_size(self) -> int:
        return uacrypto.sha1_size()

    def signature(self, data: bytes) -> bytes:
        return uacrypto.hmac_sha1(self.key, data)


class VerifierAesCbc(Verifier):
    def __init__(self, key: bytes) -> None:
        self.key = key

    def signature_size(self) -> int:
        return uacrypto.sha1_size()

    def verify(self, data: bytes, signature: bytes) -> None:
        expected = uacrypto.hmac_sha1(self.key, data)
        if signature != expected:
            raise uacrypto.InvalidSignature


class EncryptorAesCbc(Encryptor):
    def __init__(self, key: bytes, init_vec: bytes) -> None:
        self.cipher = uacrypto.cipher_aes_cbc(key, init_vec)

    def plain_block_size(self) -> int:
        return self.cipher.algorithm.key_size // 8

    def encrypted_block_size(self) -> int:
        return self.cipher.algorithm.key_size // 8

    def encrypt(self, data: bytes) -> bytes:
        return uacrypto.cipher_encrypt(self.cipher, data)


class DecryptorAesCbc(Decryptor):
    def __init__(self, key: bytes, init_vec: bytes) -> None:
        self.cipher = uacrypto.cipher_aes_cbc(key, init_vec)

    def plain_block_size(self) -> int:
        return self.cipher.algorithm.key_size // 8

    def encrypted_block_size(self) -> int:
        return self.cipher.algorithm.key_size // 8

    def decrypt(self, data: bytes) -> bytes:
        return uacrypto.cipher_decrypt(self.cipher, data)


class SignerSha256(Signer):
    def __init__(self, host_privkey: rsa.RSAPrivateKey) -> None:
        self.host_privkey = host_privkey
        self.key_size = self.host_privkey.key_size // 8

    def signature_size(self) -> int:
        return self.key_size

    def signature(self, data: bytes) -> bytes:
        return uacrypto.sign_sha256(self.host_privkey, data)


class VerifierSha256(Verifier):
    def __init__(self, peer_cert: x509.Certificate) -> None:
        self.peer_cert = peer_cert
        self.key_size = uacrypto._rsa_public_key(self.peer_cert).key_size // 8

    def signature_size(self) -> int:
        return self.key_size

    def verify(self, data: bytes, signature: bytes) -> None:
        uacrypto.verify_sha256(self.peer_cert, data, signature)


class SignerHMac256(Signer):
    def __init__(self, key: bytes) -> None:
        self.key = key

    def signature_size(self) -> int:
        return uacrypto.sha256_size()

    def signature(self, data: bytes) -> bytes:
        return uacrypto.hmac_sha256(self.key, data)


class VerifierHMac256(Verifier):
    def __init__(self, key: bytes) -> None:
        self.key = key

    def signature_size(self) -> int:
        return uacrypto.sha256_size()

    def verify(self, data: bytes, signature: bytes) -> None:
        expected = uacrypto.hmac_sha256(self.key, data)
        if signature != expected:
            raise uacrypto.InvalidSignature


class SignerPssSha256(Signer):
    def __init__(self, host_privkey: rsa.RSAPrivateKey) -> None:
        self.host_privkey = host_privkey
        self.key_size = self.host_privkey.key_size // 8

    def signature_size(self) -> int:
        return self.key_size

    def signature(self, data: bytes) -> bytes:
        return uacrypto.sign_pss_sha256(self.host_privkey, data)


class VerifierPssSha256(Verifier):
    def __init__(self, peer_cert: x509.Certificate) -> None:
        self.peer_cert = peer_cert
        self.key_size = uacrypto._rsa_public_key(self.peer_cert).key_size // 8

    def signature_size(self) -> int:
        return self.key_size

    def verify(self, data: bytes, signature: bytes) -> None:
        uacrypto.verify_pss_sha256(self.peer_cert, data, signature)


class SecurityPolicy(ABC):
    """
    Abstract base class for security policy
    """

    URI: str
    AsymmetricEncryptionURI: str
    AsymmetricSignatureURI: str
    secure_channel_nonce_length: int
    asymmetric_cryptography: CryptographyNone
    symmetric_cryptography: CryptographyNone
    Mode: MessageSecurityMode
    peer_certificate: bytes | None
    host_certificate: bytes | None
    permissions: PermissionRuleset | None
    host_certificate_chain: list[bytes]

    @abstractmethod
    def __init__(
        self,
        peer_cert: bytes | x509.Certificate | None,
        host_cert: x509.Certificate | None,
        host_privkey: PrivateKeyTypes | None,
        mode: MessageSecurityMode,
        permission_ruleset: PermissionRuleset | None = None,
        host_cert_chain: Sequence[x509.Certificate] | None = None,
    ) -> None: ...

    @abstractmethod
    def make_local_symmetric_key(self, secret: bytes, seed: bytes) -> None: ...

    @abstractmethod
    def make_remote_symmetric_key(self, secret: bytes, seed: bytes, lifetime: int) -> None: ...


class SecurityPolicyNone(SecurityPolicy):
    URI = "http://opcfoundation.org/UA/SecurityPolicy#None"
    AsymmetricEncryptionURI: str = ""
    AsymmetricSignatureURI: str = ""
    secure_channel_nonce_length: int = 0

    def __init__(
        self,
        peer_cert: bytes | x509.Certificate | None = None,
        host_cert: x509.Certificate | None = None,
        host_privkey: PrivateKeyTypes | None = None,
        mode: MessageSecurityMode = MessageSecurityMode.None_,
        permission_ruleset: PermissionRuleset | None = None,
        host_cert_chain: Sequence[x509.Certificate] | None = None,
    ) -> None:
        if isinstance(peer_cert, bytes):
            peer_cert = uacrypto.x509_from_der(peer_cert)
        self.asymmetric_cryptography = CryptographyNone()
        self.symmetric_cryptography = CryptographyNone()
        self.Mode = mode
        self.peer_certificate = _optional_der_from_x509(peer_cert)
        self.host_certificate = _optional_der_from_x509(host_cert)
        host_cert_chain = host_cert_chain or []
        self.host_certificate_chain = [uacrypto.der_from_x509(cert) for cert in host_cert_chain]
        self.permissions = permission_ruleset

    def make_local_symmetric_key(self, secret: bytes, seed: bytes) -> None:
        return None

    def make_remote_symmetric_key(self, secret: bytes, seed: bytes, lifetime: int) -> None:
        return None


class SecurityPolicyAes128Sha256RsaOaep(SecurityPolicy):
    """
    Security Aes128 Sha256 RsaOaep
    A suite of algorithms that uses Sha256 as Key-Wrap-algorithm
    and 128-Bit (16 bytes) for encryption algorithms.

    - SymmetricSignatureAlgorithm_HMAC-SHA2-256
      https://tools.ietf.org/html/rfc4634
    - SymmetricEncryptionAlgorithm_AES128-CBC
      http://www.w3.org/2001/04/xmlenc#aes256-cbc
    - AsymmetricSignatureAlgorithm_RSA-PKCS15-SHA2-256
      http://www.w3.org/2001/04/xmldsig-more#rsa-sha256
    - AsymmetricEncryptionAlgorithm_RSA-OAEP-SHA1
      http://www.w3.org/2001/04/xmlenc#rsa-oaep
    - KeyDerivationAlgorithm_P-SHA2-256
      http://docs.oasis-open.org/ws-sx/ws-secureconversation/200512/dk/p_sha256
    - CertificateSignatureAlgorithm_RSA-PKCS15-SHA2-256
      http://www.w3.org/2001/04/xmldsig-more#rsa-sha256
    - Aes128Sha256RsaOaep_Limits
        -> DerivedSignatureKeyLength: 256 bits
        -> MinAsymmetricKeyLength: 2048 bits
        -> MaxAsymmetricKeyLength: 4096 bits
        -> SecureChannelNonceLength: 32 bytes
    """

    URI = "http://opcfoundation.org/UA/SecurityPolicy#Aes128_Sha256_RsaOaep"
    AsymmetricEncryptionURI = "http://www.w3.org/2001/04/xmlenc#rsa-oaep"
    AsymmetricSignatureURI = "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"
    secure_channel_nonce_length = 32

    asymmetric_cryptography: Cryptography
    symmetric_cryptography: Cryptography

    signature_key_size = 32
    symmetric_key_size = 16

    @staticmethod
    def encrypt_asymmetric(pubkey: rsa.RSAPublicKey, data: bytes) -> bytes:
        return uacrypto.encrypt_rsa_oaep(pubkey, data)

    @staticmethod
    def sign_asymmetric(privkey: rsa.RSAPrivateKey, data: bytes) -> bytes:
        return uacrypto.sign_sha256(privkey, data)

    def __init__(
        self,
        peer_cert: bytes | x509.Certificate | None,
        host_cert: x509.Certificate | None,
        host_privkey: PrivateKeyTypes | None,
        mode: MessageSecurityMode,
        permission_ruleset: PermissionRuleset | None = None,
        host_cert_chain: Sequence[x509.Certificate] | None = None,
    ) -> None:
        peer_cert = _peer_certificate(peer_cert)
        rsa_privkey = _rsa_private_key(host_privkey)
        # even in Sign mode we need to asymmetrically encrypt secrets
        # transmitted in OpenSecureChannel. So SignAndEncrypt here
        self.asymmetric_cryptography = Cryptography(MessageSecurityMode.SignAndEncrypt)
        self.asymmetric_cryptography.Signer = SignerSha256(rsa_privkey)
        self.asymmetric_cryptography.Verifier = VerifierSha256(peer_cert)
        self.asymmetric_cryptography.Encryptor = EncryptorRsa(peer_cert, uacrypto.encrypt_rsa_oaep, 42)
        self.asymmetric_cryptography.Decryptor = DecryptorRsa(rsa_privkey, uacrypto.decrypt_rsa_oaep, 42)
        self.symmetric_cryptography = Cryptography(mode)
        self.Mode = mode
        self.peer_certificate = _optional_der_from_x509(peer_cert)
        self.host_certificate = _optional_der_from_x509(host_cert)
        host_cert_chain = host_cert_chain or []
        self.host_certificate_chain = [uacrypto.der_from_x509(cert) for cert in host_cert_chain]
        self.permissions = permission_ruleset

    def make_local_symmetric_key(self, secret: bytes, seed: bytes) -> None:
        # specs part 6, 6.7.5
        key_sizes = (self.signature_key_size, self.symmetric_key_size, 16)

        (sigkey, key, init_vec) = uacrypto.p_sha256(secret, seed, key_sizes)
        self.symmetric_cryptography.Signer = SignerHMac256(sigkey)
        self.symmetric_cryptography.Encryptor = EncryptorAesCbc(key, init_vec)

    def make_remote_symmetric_key(self, secret: bytes, seed: bytes, lifetime: int) -> None:
        # specs part 6, 6.7.5
        key_sizes = (self.signature_key_size, self.symmetric_key_size, 16)

        (sigkey, key, init_vec) = uacrypto.p_sha256(secret, seed, key_sizes)
        if self.symmetric_cryptography.Verifier or self.symmetric_cryptography.Decryptor:
            self.symmetric_cryptography.Prev_Verifier = self.symmetric_cryptography.Verifier
            self.symmetric_cryptography.Prev_Decryptor = self.symmetric_cryptography.Decryptor
            self.symmetric_cryptography.prev_key_expiration = self.symmetric_cryptography.key_expiration

        # lifetime is in ms
        self.symmetric_cryptography.key_expiration = time.monotonic() + (lifetime * 0.001)
        self.symmetric_cryptography.Verifier = VerifierHMac256(sigkey)
        self.symmetric_cryptography.Decryptor = DecryptorAesCbc(key, init_vec)


class SecurityPolicyAes256Sha256RsaPss(SecurityPolicy):
    """Security policy Aes256_Sha256_RsaPss implementation

    - SymmetricSignatureAlgorithm_HMAC-SHA2-256
      https://tools.ietf.org/html/rfc4634
    - SymmetricEncryptionAlgorithm_AES256-CBC
      http://www.w3.org/2001/04/xmlenc#aes256-cbc
    - AsymmetricSignatureAlgorithm_RSA-PSS-SHA2-256
      http://opcfoundation.org/UA/security/rsa-pss-sha2-256
    - AsymmetricEncryptionAlgorithm_RSA-OAEP-SHA2-256
      http://opcfoundation.org/UA/security/rsa-oaep-sha2-256
    - KeyDerivationAlgorithm_P-SHA2-256
      http://docs.oasis-open.org/ws-sx/ws-secureconversation/200512/dk/p_sha256
    - CertificateSignatureAlgorithm_RSA-PKCS15-SHA2-256
      http://www.w3.org/2001/04/xmldsig-more#rsa-sha256
    - Aes256Sha256RsaPss_Limits
        -> DerivedSignatureKeyLength: 256 bits
        -> MinAsymmetricKeyLength: 2048 bits
        -> MaxAsymmetricKeyLength: 4096 bits
        -> SecureChannelNonceLength: 32 bytes
    """

    URI = "http://opcfoundation.org/UA/SecurityPolicy#Aes256_Sha256_RsaPss"
    AsymmetricEncryptionURI = "http://opcfoundation.org/UA/security/rsa-oaep-sha2-256"
    AsymmetricSignatureURI = "http://opcfoundation.org/UA/security/rsa-pss-sha2-256"
    secure_channel_nonce_length = 32

    asymmetric_cryptography: Cryptography
    symmetric_cryptography: Cryptography

    signature_key_size = 32
    symmetric_key_size = 32

    @staticmethod
    def encrypt_asymmetric(pubkey: rsa.RSAPublicKey, data: bytes) -> bytes:
        return uacrypto.encrypt_rsa_oaep_sha256(pubkey, data)

    @staticmethod
    def sign_asymmetric(privkey: rsa.RSAPrivateKey, data: bytes) -> bytes:
        return uacrypto.sign_pss_sha256(privkey, data)

    def __init__(
        self,
        peer_cert: bytes | x509.Certificate | None,
        host_cert: x509.Certificate | None,
        host_privkey: PrivateKeyTypes | None,
        mode: MessageSecurityMode,
        permission_ruleset: PermissionRuleset | None = None,
        host_cert_chain: Sequence[x509.Certificate] | None = None,
    ) -> None:
        peer_cert = _peer_certificate(peer_cert)
        rsa_privkey = _rsa_private_key(host_privkey)
        # even in Sign mode we need to asymmetrically encrypt secrets
        # transmitted in OpenSecureChannel. So SignAndEncrypt here
        self.asymmetric_cryptography = Cryptography(MessageSecurityMode.SignAndEncrypt)
        self.asymmetric_cryptography.Signer = SignerPssSha256(rsa_privkey)
        self.asymmetric_cryptography.Verifier = VerifierPssSha256(peer_cert)
        self.asymmetric_cryptography.Encryptor = EncryptorRsa(peer_cert, uacrypto.encrypt_rsa_oaep_sha256, 66)
        self.asymmetric_cryptography.Decryptor = DecryptorRsa(rsa_privkey, uacrypto.decrypt_rsa_oaep_sha256, 66)
        self.symmetric_cryptography = Cryptography(mode)
        self.Mode = mode
        self.peer_certificate = _optional_der_from_x509(peer_cert)
        self.host_certificate = _optional_der_from_x509(host_cert)
        host_cert_chain = host_cert_chain or []
        self.host_certificate_chain = [uacrypto.der_from_x509(cert) for cert in host_cert_chain]
        self.permissions = permission_ruleset

    def make_local_symmetric_key(self, secret: bytes, seed: bytes) -> None:
        # specs part 6, 6.7.5
        key_sizes = (self.signature_key_size, self.symmetric_key_size, 16)

        (sigkey, key, init_vec) = uacrypto.p_sha256(secret, seed, key_sizes)
        self.symmetric_cryptography.Signer = SignerHMac256(sigkey)
        self.symmetric_cryptography.Encryptor = EncryptorAesCbc(key, init_vec)

    def make_remote_symmetric_key(self, secret: bytes, seed: bytes, lifetime: int) -> None:
        # specs part 6, 6.7.5
        key_sizes = (self.signature_key_size, self.symmetric_key_size, 16)

        (sigkey, key, init_vec) = uacrypto.p_sha256(secret, seed, key_sizes)
        if self.symmetric_cryptography.Verifier or self.symmetric_cryptography.Decryptor:
            self.symmetric_cryptography.Prev_Verifier = self.symmetric_cryptography.Verifier
            self.symmetric_cryptography.Prev_Decryptor = self.symmetric_cryptography.Decryptor
            self.symmetric_cryptography.prev_key_expiration = self.symmetric_cryptography.key_expiration

        # lifetime is in ms
        self.symmetric_cryptography.key_expiration = time.monotonic() + (lifetime * 0.001)
        self.symmetric_cryptography.Verifier = VerifierHMac256(sigkey)
        self.symmetric_cryptography.Decryptor = DecryptorAesCbc(key, init_vec)


class SecurityPolicyBasic128Rsa15(SecurityPolicy):
    """
    DEPRECATED, do not use anymore!

    Security Basic 128Rsa15
    A suite of algorithms that uses RSA15 as Key-Wrap-algorithm
    and 128-Bit (16 bytes) for encryption algorithms.
    - SymmetricSignatureAlgorithm - HmacSha1
      (http://www.w3.org/2000/09/xmldsig#hmac-sha1)
    - SymmetricEncryptionAlgorithm - Aes128
      (http://www.w3.org/2001/04/xmlenc#aes128-cbc)
    - AsymmetricSignatureAlgorithm - RsaSha1
      (http://www.w3.org/2000/09/xmldsig#rsa-sha1)
    - AsymmetricKeyWrapAlgorithm - KwRsa15
      (http://www.w3.org/2001/04/xmlenc#rsa-1_5)
    - AsymmetricEncryptionAlgorithm - Rsa15
      (http://www.w3.org/2001/04/xmlenc#rsa-1_5)
    - KeyDerivationAlgorithm - PSha1
      (http://docs.oasis-open.org/ws-sx/ws-secureconversation/200512/dk/p_sha1)
    - DerivedSignatureKeyLength - 128 (16 bytes)
    - MinAsymmetricKeyLength - 1024 (128 bytes)
    - MaxAsymmetricKeyLength - 2048 (256 bytes)
    - CertificateSignatureAlgorithm - Sha1

    If a certificate or any certificate in the chain is not signed with
    a hash that is Sha1 or stronger than the certificate shall be rejected.
    """

    URI = "http://opcfoundation.org/UA/SecurityPolicy#Basic128Rsa15"
    AsymmetricEncryptionURI = "http://www.w3.org/2001/04/xmlenc#rsa-1_5"
    AsymmetricSignatureURI = "http://www.w3.org/2000/09/xmldsig#rsa-sha1"
    secure_channel_nonce_length = 16

    asymmetric_cryptography: Cryptography
    symmetric_cryptography: Cryptography

    signature_key_size = 16
    symmetric_key_size = 16

    @staticmethod
    def encrypt_asymmetric(pubkey: rsa.RSAPublicKey, data: bytes) -> bytes:
        return uacrypto.encrypt_rsa15(pubkey, data)

    @staticmethod
    def sign_asymmetric(privkey: rsa.RSAPrivateKey, data: bytes) -> bytes:
        return uacrypto.sign_sha1(privkey, data)

    def __init__(
        self,
        peer_cert: bytes | x509.Certificate | None,
        host_cert: x509.Certificate | None,
        host_privkey: PrivateKeyTypes | None,
        mode: MessageSecurityMode,
        permission_ruleset: PermissionRuleset | None = None,
        host_cert_chain: Sequence[x509.Certificate] | None = None,
    ) -> None:
        _logger.warning("DEPRECATED! Do not use SecurityPolicyBasic128Rsa15 anymore!")

        peer_cert = _peer_certificate(peer_cert)
        rsa_privkey = _rsa_private_key(host_privkey)
        # even in Sign mode we need to asymmetrically encrypt secrets
        # transmitted in OpenSecureChannel. So SignAndEncrypt here
        self.asymmetric_cryptography = Cryptography(MessageSecurityMode.SignAndEncrypt)
        self.asymmetric_cryptography.Signer = SignerRsa(rsa_privkey)
        self.asymmetric_cryptography.Verifier = VerifierRsa(peer_cert)
        self.asymmetric_cryptography.Encryptor = EncryptorRsa(peer_cert, uacrypto.encrypt_rsa15, 11)
        self.asymmetric_cryptography.Decryptor = DecryptorRsa(rsa_privkey, uacrypto.decrypt_rsa15, 11)
        self.symmetric_cryptography = Cryptography(mode)
        self.Mode = mode
        self.peer_certificate = _optional_der_from_x509(peer_cert)
        self.host_certificate = _optional_der_from_x509(host_cert)
        host_cert_chain = host_cert_chain or []
        self.host_certificate_chain = [uacrypto.der_from_x509(cert) for cert in host_cert_chain]
        self.permissions = permission_ruleset

    def make_local_symmetric_key(self, secret: bytes, seed: bytes) -> None:
        key_sizes = (self.signature_key_size, self.symmetric_key_size, 16)

        (sigkey, key, init_vec) = uacrypto.p_sha1(secret, seed, key_sizes)
        self.symmetric_cryptography.Signer = SignerAesCbc(sigkey)
        self.symmetric_cryptography.Encryptor = EncryptorAesCbc(key, init_vec)

    def make_remote_symmetric_key(self, secret: bytes, seed: bytes, lifetime: int) -> None:
        key_sizes = (self.signature_key_size, self.symmetric_key_size, 16)

        (sigkey, key, init_vec) = uacrypto.p_sha1(secret, seed, key_sizes)
        if self.symmetric_cryptography.Verifier or self.symmetric_cryptography.Decryptor:
            self.symmetric_cryptography.Prev_Verifier = self.symmetric_cryptography.Verifier
            self.symmetric_cryptography.Prev_Decryptor = self.symmetric_cryptography.Decryptor
            self.symmetric_cryptography.prev_key_expiration = self.symmetric_cryptography.key_expiration

        # lifetime is in ms
        self.symmetric_cryptography.key_expiration = time.monotonic() + (lifetime * 0.001)
        self.symmetric_cryptography.Verifier = VerifierAesCbc(sigkey)
        self.symmetric_cryptography.Decryptor = DecryptorAesCbc(key, init_vec)


class SecurityPolicyBasic256(SecurityPolicy):
    """
    DEPRECATED, do not use anymore!

    Security Basic 256
    A suite of algorithms that are for 256-Bit (32 bytes) encryption,
    algorithms include:
    - SymmetricSignatureAlgorithm - HmacSha1
      (http://www.w3.org/2000/09/xmldsig#hmac-sha1)
    - SymmetricEncryptionAlgorithm - Aes256
      (http://www.w3.org/2001/04/xmlenc#aes256-cbc)
    - AsymmetricSignatureAlgorithm - RsaSha1
      (http://www.w3.org/2000/09/xmldsig#rsa-sha1)
    - AsymmetricKeyWrapAlgorithm - KwRsaOaep
      (http://www.w3.org/2001/04/xmlenc#rsa-oaep-mgf1p)
    - AsymmetricEncryptionAlgorithm - RsaOaep
      (http://www.w3.org/2001/04/xmlenc#rsa-oaep)
    - KeyDerivationAlgorithm - PSha1
      (http://docs.oasis-open.org/ws-sx/ws-secureconversation/200512/dk/p_sha1)
    - DerivedSignatureKeyLength - 192 (24 bytes)
    - MinAsymmetricKeyLength - 1024 (128 bytes)
    - MaxAsymmetricKeyLength - 2048 (256 bytes)
    - CertificateSignatureAlgorithm - Sha1

    If a certificate or any certificate in the chain is not signed with
    a hash that is Sha1 or stronger than the certificate shall be rejected.
    """

    URI = "http://opcfoundation.org/UA/SecurityPolicy#Basic256"
    AsymmetricEncryptionURI = "http://www.w3.org/2001/04/xmlenc#rsa-oaep"
    AsymmetricSignatureURI = "http://www.w3.org/2000/09/xmldsig#rsa-sha1"
    secure_channel_nonce_length = 32

    asymmetric_cryptography: Cryptography
    symmetric_cryptography: Cryptography

    signature_key_size = 24
    symmetric_key_size = 32

    @staticmethod
    def encrypt_asymmetric(pubkey: rsa.RSAPublicKey, data: bytes) -> bytes:
        return uacrypto.encrypt_rsa_oaep(pubkey, data)

    @staticmethod
    def sign_asymmetric(privkey: rsa.RSAPrivateKey, data: bytes) -> bytes:
        return uacrypto.sign_sha1(privkey, data)

    def __init__(
        self,
        peer_cert: bytes | x509.Certificate | None,
        host_cert: x509.Certificate | None,
        host_privkey: PrivateKeyTypes | None,
        mode: MessageSecurityMode,
        permission_ruleset: PermissionRuleset | None = None,
        host_cert_chain: Sequence[x509.Certificate] | None = None,
    ) -> None:
        _logger.warning("DEPRECATED! Do not use SecurityPolicyBasic256 anymore!")

        peer_cert = _peer_certificate(peer_cert)
        rsa_privkey = _rsa_private_key(host_privkey)
        # even in Sign mode we need to asymmetrically encrypt secrets
        # transmitted in OpenSecureChannel. So SignAndEncrypt here
        self.asymmetric_cryptography = Cryptography(MessageSecurityMode.SignAndEncrypt)
        self.asymmetric_cryptography.Signer = SignerRsa(rsa_privkey)
        self.asymmetric_cryptography.Verifier = VerifierRsa(peer_cert)
        self.asymmetric_cryptography.Encryptor = EncryptorRsa(peer_cert, uacrypto.encrypt_rsa_oaep, 42)
        self.asymmetric_cryptography.Decryptor = DecryptorRsa(rsa_privkey, uacrypto.decrypt_rsa_oaep, 42)
        self.symmetric_cryptography = Cryptography(mode)
        self.Mode = mode
        self.peer_certificate = _optional_der_from_x509(peer_cert)
        self.host_certificate = _optional_der_from_x509(host_cert)
        host_cert_chain = host_cert_chain or []
        self.host_certificate_chain = [uacrypto.der_from_x509(cert) for cert in host_cert_chain]
        self.permissions = permission_ruleset

    def make_local_symmetric_key(self, secret: bytes, seed: bytes) -> None:
        # specs part 6, 6.7.5
        key_sizes = (self.signature_key_size, self.symmetric_key_size, 16)

        (sigkey, key, init_vec) = uacrypto.p_sha1(secret, seed, key_sizes)
        self.symmetric_cryptography.Signer = SignerAesCbc(sigkey)
        self.symmetric_cryptography.Encryptor = EncryptorAesCbc(key, init_vec)

    def make_remote_symmetric_key(self, secret: bytes, seed: bytes, lifetime: float) -> None:
        # specs part 6, 6.7.5
        key_sizes = (self.signature_key_size, self.symmetric_key_size, 16)

        (sigkey, key, init_vec) = uacrypto.p_sha1(secret, seed, key_sizes)
        if self.symmetric_cryptography.Verifier or self.symmetric_cryptography.Decryptor:
            self.symmetric_cryptography.Prev_Verifier = self.symmetric_cryptography.Verifier
            self.symmetric_cryptography.Prev_Decryptor = self.symmetric_cryptography.Decryptor
            self.symmetric_cryptography.prev_key_expiration = self.symmetric_cryptography.key_expiration

        # convert lifetime to seconds and add the 25% extra-margin (Part4/5.5.2)
        lifetime *= 1.25 * 0.001
        self.symmetric_cryptography.key_expiration = time.monotonic() + lifetime
        self.symmetric_cryptography.Verifier = VerifierAesCbc(sigkey)
        self.symmetric_cryptography.Decryptor = DecryptorAesCbc(key, init_vec)


class SecurityPolicyBasic256Sha256(SecurityPolicy):
    """
    Security Basic 256Sha256
    A suite of algorithms that uses Sha256 as Key-Wrap-algorithm
    and 256-Bit (32 bytes) for encryption algorithms.

    - SymmetricSignatureAlgorithm_HMAC-SHA2-256
      https://tools.ietf.org/html/rfc4634
    - SymmetricEncryptionAlgorithm_AES256-CBC
      http://www.w3.org/2001/04/xmlenc#aes256-cbc
    - AsymmetricSignatureAlgorithm_RSA-PKCS15-SHA2-256
      http://www.w3.org/2001/04/xmldsig-more#rsa-sha256
    - AsymmetricEncryptionAlgorithm_RSA-OAEP-SHA1
      http://www.w3.org/2001/04/xmlenc#rsa-oaep
    - KeyDerivationAlgorithm_P-SHA2-256
      http://docs.oasis-open.org/ws-sx/ws-secureconversation/200512/dk/p_sha256
    - CertificateSignatureAlgorithm_RSA-PKCS15-SHA2-256
      http://www.w3.org/2001/04/xmldsig-more#rsa-sha256
    - Basic256Sha256_Limits
        -> DerivedSignatureKeyLength: 256 bits
        -> MinAsymmetricKeyLength: 2048 bits
        -> MaxAsymmetricKeyLength: 4096 bits
        -> SecureChannelNonceLength: 32 bytes
    """

    URI = "http://opcfoundation.org/UA/SecurityPolicy#Basic256Sha256"
    AsymmetricEncryptionURI = "http://www.w3.org/2001/04/xmlenc#rsa-oaep"
    AsymmetricSignatureURI = "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"
    secure_channel_nonce_length = 32

    asymmetric_cryptography: Cryptography
    symmetric_cryptography: Cryptography

    signature_key_size = 32
    symmetric_key_size = 32

    @staticmethod
    def encrypt_asymmetric(pubkey: rsa.RSAPublicKey, data: bytes) -> bytes:
        return uacrypto.encrypt_rsa_oaep(pubkey, data)

    @staticmethod
    def sign_asymmetric(privkey: rsa.RSAPrivateKey, data: bytes) -> bytes:
        return uacrypto.sign_sha256(privkey, data)

    def __init__(
        self,
        peer_cert: bytes | x509.Certificate | None,
        host_cert: x509.Certificate | None,
        host_privkey: PrivateKeyTypes | None,
        mode: MessageSecurityMode,
        permission_ruleset: PermissionRuleset | None = None,
        host_cert_chain: Sequence[x509.Certificate] | None = None,
    ) -> None:
        peer_cert = _peer_certificate(peer_cert)
        rsa_privkey = _rsa_private_key(host_privkey)
        # even in Sign mode we need to asymmetrically encrypt secrets
        # transmitted in OpenSecureChannel. So SignAndEncrypt here
        self.asymmetric_cryptography = Cryptography(MessageSecurityMode.SignAndEncrypt)
        self.asymmetric_cryptography.Signer = SignerSha256(rsa_privkey)
        self.asymmetric_cryptography.Verifier = VerifierSha256(peer_cert)
        self.asymmetric_cryptography.Encryptor = EncryptorRsa(peer_cert, uacrypto.encrypt_rsa_oaep, 42)
        self.asymmetric_cryptography.Decryptor = DecryptorRsa(rsa_privkey, uacrypto.decrypt_rsa_oaep, 42)
        self.symmetric_cryptography = Cryptography(mode)
        self.Mode = mode
        self.peer_certificate = _optional_der_from_x509(peer_cert)
        self.host_certificate = _optional_der_from_x509(host_cert)
        host_cert_chain = host_cert_chain or []
        self.host_certificate_chain = [uacrypto.der_from_x509(cert) for cert in host_cert_chain]
        self.permissions = permission_ruleset

    def make_local_symmetric_key(self, secret: bytes, seed: bytes) -> None:
        # specs part 6, 6.7.5
        key_sizes = (self.signature_key_size, self.symmetric_key_size, 16)

        (sigkey, key, init_vec) = uacrypto.p_sha256(secret, seed, key_sizes)
        self.symmetric_cryptography.Signer = SignerHMac256(sigkey)
        self.symmetric_cryptography.Encryptor = EncryptorAesCbc(key, init_vec)

    def make_remote_symmetric_key(self, secret: bytes, seed: bytes, lifetime: int) -> None:
        # specs part 6, 6.7.5
        key_sizes = (self.signature_key_size, self.symmetric_key_size, 16)

        (sigkey, key, init_vec) = uacrypto.p_sha256(secret, seed, key_sizes)
        if self.symmetric_cryptography.Verifier or self.symmetric_cryptography.Decryptor:
            self.symmetric_cryptography.Prev_Verifier = self.symmetric_cryptography.Verifier
            self.symmetric_cryptography.Prev_Decryptor = self.symmetric_cryptography.Decryptor
            self.symmetric_cryptography.prev_key_expiration = self.symmetric_cryptography.key_expiration

        # lifetime is in ms
        self.symmetric_cryptography.key_expiration = time.monotonic() + (lifetime * 0.001)
        self.symmetric_cryptography.Verifier = VerifierHMac256(sigkey)
        self.symmetric_cryptography.Decryptor = DecryptorAesCbc(key, init_vec)


_RsaSecurityPolicy = (
    SecurityPolicyBasic256Sha256
    | SecurityPolicyBasic256
    | SecurityPolicyBasic128Rsa15
    | SecurityPolicyAes128Sha256RsaOaep
    | SecurityPolicyAes256Sha256RsaPss
)
_RSA_SECURITY_POLICIES: tuple[type[_RsaSecurityPolicy], ...] = (
    SecurityPolicyBasic256Sha256,
    SecurityPolicyBasic256,
    SecurityPolicyBasic128Rsa15,
    SecurityPolicyAes128Sha256RsaOaep,
    SecurityPolicyAes256Sha256RsaPss,
)


def security_policy_from_uri(policy_uri: str | None) -> type[SecurityPolicy]:
    """
    Find the security policy class of policy_uri.
    An empty policy_uri means no security.
    """
    if not policy_uri or policy_uri == SecurityPolicyNone.URI:
        return SecurityPolicyNone
    for cls in _RSA_SECURITY_POLICIES:
        if policy_uri == cls.URI:
            return cls
    raise UaError(f"Unsupported security policy `{policy_uri}`")


def encrypt_asymmetric(pubkey: rsa.RSAPublicKey, data: bytes, policy_uri: str) -> tuple[bytes, str]:
    """
    Encrypt data with pubkey using an asymmetric algorithm.
    The algorithm is selected by policy_uri.
    Returns a tuple (encrypted_data, algorithm_uri)
    """
    for cls in _RSA_SECURITY_POLICIES:
        if policy_uri == cls.URI:
            return (cls.encrypt_asymmetric(pubkey, data), cls.AsymmetricEncryptionURI)
    if not policy_uri or policy_uri == SecurityPolicyNone.URI:
        return data, ""
    raise UaError(f"Unsupported security policy `{policy_uri}`")


class SecurityPolicyFactory:
    """
    Helper class for creating server-side SecurityPolicy.
    Server has one certificate and private key, but needs a separate
    SecurityPolicy for every client and client's certificate
    """

    def __init__(
        self,
        cls: type[SecurityPolicy],
        mode: MessageSecurityMode,
        certificate: x509.Certificate | None = None,
        private_key: PrivateKeyTypes | None = None,
        permission_ruleset: PermissionRuleset | None = None,
        certificate_chain: Sequence[x509.Certificate] | None = None,
    ) -> None:
        self.cls = cls
        self.mode = mode
        self.certificate = certificate
        self.private_key = private_key
        self.certificate_chain = certificate_chain
        self.permission_ruleset = permission_ruleset

    def matches(self, uri: str, mode: MessageSecurityMode | None = None) -> bool:
        return self.cls.URI == uri and (mode is None or self.mode == mode)

    def create(self, peer_certificate: bytes | None) -> SecurityPolicy:
        return self.cls(
            peer_certificate,
            self.certificate,
            self.private_key,
            self.mode,
            permission_ruleset=self.permission_ruleset,
            host_cert_chain=self.certificate_chain,
        )


def sign_asymmetric(privkey: rsa.RSAPrivateKey, data: bytes, policy_uri: str | None) -> tuple[bytes, str]:
    """
    Sign data with privkey using an asymmetric algorithm.
    The algorithm is selected by policy_uri.
    Returns a tuple (signature, algorithm_uri)
    """
    for cls in _RSA_SECURITY_POLICIES:
        if policy_uri == cls.URI:
            return (cls.sign_asymmetric(privkey, data), cls.AsymmetricSignatureURI)
    if not policy_uri or policy_uri == SecurityPolicyNone.URI:
        return data, ""
    raise UaError(f"Unsupported security policy `{policy_uri}`")


# policy, mode, security_level
SECURITY_POLICY_TYPE_MAP: dict[SecurityPolicyType, tuple[type[SecurityPolicy], MessageSecurityMode, int]] = {
    SecurityPolicyType.NoSecurity: (SecurityPolicyNone, MessageSecurityMode.None_, 0),
    SecurityPolicyType.Basic128Rsa15_Sign: (SecurityPolicyBasic128Rsa15, MessageSecurityMode.Sign, 1),
    SecurityPolicyType.Basic128Rsa15_SignAndEncrypt: (
        SecurityPolicyBasic128Rsa15,
        MessageSecurityMode.SignAndEncrypt,
        2,
    ),
    SecurityPolicyType.Basic256_Sign: (SecurityPolicyBasic256, MessageSecurityMode.Sign, 11),
    SecurityPolicyType.Basic256_SignAndEncrypt: (SecurityPolicyBasic256, MessageSecurityMode.SignAndEncrypt, 21),
    SecurityPolicyType.Basic256Sha256_Sign: (SecurityPolicyBasic256Sha256, MessageSecurityMode.Sign, 50),
    SecurityPolicyType.Basic256Sha256_SignAndEncrypt: (
        SecurityPolicyBasic256Sha256,
        MessageSecurityMode.SignAndEncrypt,
        70,
    ),
    SecurityPolicyType.Aes128Sha256RsaOaep_Sign: (SecurityPolicyAes128Sha256RsaOaep, MessageSecurityMode.Sign, 55),
    SecurityPolicyType.Aes128Sha256RsaOaep_SignAndEncrypt: (
        SecurityPolicyAes128Sha256RsaOaep,
        MessageSecurityMode.SignAndEncrypt,
        75,
    ),
    SecurityPolicyType.Aes256Sha256RsaPss_Sign: (SecurityPolicyAes256Sha256RsaPss, MessageSecurityMode.Sign, 60),
    SecurityPolicyType.Aes256Sha256RsaPss_SignAndEncrypt: (
        SecurityPolicyAes256Sha256RsaPss,
        MessageSecurityMode.SignAndEncrypt,
        80,
    ),
}
