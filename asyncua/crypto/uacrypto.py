import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import anyio
from cryptography import x509

# We redefine InvalidSignature as part of this module. Do not remove this line.
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes, hmac, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.asymmetric.types import PrivateKeyTypes
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_logger = logging.getLogger(__name__)


class InvalidSignature(Exception):  # type: ignore # noqa: F811
    pass


@dataclass
class CertProperties:
    path_or_content: bytes | Path | str
    extension: str | None = None
    password: str | bytes | None = None


async def get_content(path_or_content: str | bytes | Path) -> bytes:
    if isinstance(path_or_content, bytes):
        return path_or_content

    async with await anyio.open_file(path_or_content, mode="rb") as f:
        return await f.read()


def _is_pem_format(path_or_content: bytes | str | Path, extension: str | None) -> bool:
    """Determine if the content should be loaded as PEM format.

    If an explicit extension is provided, it takes precedence over
    the file extension inferred from the path.
    """
    if extension is not None:
        return extension.lower() == "pem"
    if isinstance(path_or_content, str):
        return Path(path_or_content).suffix.lower() == ".pem"
    if isinstance(path_or_content, Path):
        return path_or_content.suffix.lower() == ".pem"
    return False


async def load_certificate(path_or_content: bytes | str | Path, extension: str | None = None) -> x509.Certificate:
    content = await get_content(path_or_content)
    if _is_pem_format(path_or_content, extension):
        return x509.load_pem_x509_certificate(content, default_backend())
    return x509.load_der_x509_certificate(content, default_backend())


def x509_from_der(data: bytes | None) -> x509.Certificate | None:
    """Load X.509 certificate from DER data.

    This function handles both single certificates and certificate chains.
    When a certificate chain is detected, it extracts and returns the first
    certificate in the chain.

    Args:
        data (bytes): DER-encoded certificate data

    Returns:
        x509.Certificate or None: Loaded certificate object or None if data is empty
    """
    if not data:
        return None
    try:
        # First try to load as a single certificate
        return x509.load_der_x509_certificate(data, default_backend())
    except ValueError as e:
        # The specific error 'ParseError { kind: ExtraData }' indicates we might have a certificate chain
        # This happens when the cryptography library encounters additional data after a valid certificate
        if "extradata" not in str(e).lower():
            raise

        # Try parsing as certificate chain by manually extracting the first certificate
        # using DER encoding rules: https://en.wikipedia.org/wiki/X.690#DER_encoding
        offset = 0
        while offset < len(data):
            if data[offset] != 0x30:  # 0x30 is the ASN.1 SEQUENCE tag that starts a certificate
                break

            # Parse the length field according to DER rules
            length_byte = data[offset + 1]
            if length_byte < 128:  # Short form length
                cert_len = length_byte
                header_len = 2  # Tag (1 byte) + length (1 byte)
            else:  # Long form length
                # First byte indicates how many bytes are used to represent the length
                num_len_bytes = length_byte & 0x7F
                # Read the actual length from the following bytes
                cert_len = int.from_bytes(data[offset + 2 : offset + 2 + num_len_bytes], "big")
                header_len = 2 + num_len_bytes  # Tag (1) + length indicator (1) + length bytes

            # Extract just the first certificate from the chain
            total_len = header_len + cert_len
            cert_data = data[offset : offset + total_len]
            # Return only the first certificate in the chain
            return x509.load_der_x509_certificate(cert_data, default_backend())

        # If we get here, we have a certificate chain but no valid certificates
        raise ValueError("No valid certificates found in the certificate chain")


async def load_private_key(
    path_or_content: str | Path | bytes,
    password: str | bytes | None = None,
    extension: str | None = None,
) -> PrivateKeyTypes:
    if isinstance(password, str):
        password = password.encode("utf-8")

    content = await get_content(path_or_content)
    if _is_pem_format(path_or_content, extension):
        return serialization.load_pem_private_key(content, password=password, backend=default_backend())
    return serialization.load_der_private_key(content, password=password, backend=default_backend())


def der_from_x509(certificate: x509.Certificate | None) -> bytes:
    if certificate is None:
        return b""
    return certificate.public_bytes(serialization.Encoding.DER)


def pem_from_key(private_key: rsa.RSAPrivateKey) -> bytes:
    """dumps a private key in PEM format

    Args:
        private_key (rsa.RSAPrivateKey): The privatekey to dump

    Returns:
        bytes: The private as PEM/PKCS8 format
    """
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def _rsa_public_key(certificate: x509.Certificate) -> rsa.RSAPublicKey:
    public_key = certificate.public_key()
    if not isinstance(public_key, rsa.RSAPublicKey):
        raise TypeError(f"Expected an RSA public key, got {type(public_key).__name__}")
    return public_key


def sign_sha1(private_key: rsa.RSAPrivateKey, data: bytes) -> bytes:
    return private_key.sign(data, padding.PKCS1v15(), hashes.SHA1())


def sign_sha256(private_key: rsa.RSAPrivateKey, data: bytes) -> bytes:
    return private_key.sign(data, padding.PKCS1v15(), hashes.SHA256())


def sign_pss_sha256(private_key: rsa.RSAPrivateKey, data: bytes) -> bytes:
    return private_key.sign(
        data,
        padding.PSS(mgf=padding.MGF1(algorithm=hashes.SHA256()), salt_length=32),
        hashes.SHA256(),
    )


def verify_sha1(certificate: x509.Certificate, data: bytes, signature: bytes) -> None:
    _rsa_public_key(certificate).verify(signature, data, padding.PKCS1v15(), hashes.SHA1())


def verify_sha256(certificate: x509.Certificate, data: bytes, signature: bytes) -> None:
    _rsa_public_key(certificate).verify(signature, data, padding.PKCS1v15(), hashes.SHA256())


def verify_pss_sha256(certificate: x509.Certificate, data: bytes, signature: bytes) -> None:
    _rsa_public_key(certificate).verify(
        signature,
        data,
        padding.PSS(mgf=padding.MGF1(algorithm=hashes.SHA256()), salt_length=32),
        hashes.SHA256(),
    )


def encrypt_basic256(public_key: rsa.RSAPublicKey, data: bytes) -> bytes:
    ciphertext = public_key.encrypt(
        data, padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
    )
    return ciphertext


def encrypt_rsa_oaep(public_key: rsa.RSAPublicKey, data: bytes) -> bytes:
    ciphertext = public_key.encrypt(
        data, padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA1()), algorithm=hashes.SHA1(), label=None)
    )
    return ciphertext


def encrypt_rsa_oaep_sha256(public_key: rsa.RSAPublicKey, data: bytes) -> bytes:
    ciphertext = public_key.encrypt(
        data,
        padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
    )
    return ciphertext


def encrypt_rsa15(public_key: rsa.RSAPublicKey, data: bytes) -> bytes:
    ciphertext = public_key.encrypt(data, padding.PKCS1v15())
    return ciphertext


def decrypt_rsa_oaep(private_key: rsa.RSAPrivateKey, data: bytes) -> bytes:
    text = private_key.decrypt(
        bytes(data), padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA1()), algorithm=hashes.SHA1(), label=None)
    )
    return text


def decrypt_rsa_oaep_sha256(private_key: rsa.RSAPrivateKey, data: bytes) -> bytes:
    text = private_key.decrypt(
        bytes(data),
        padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
    )
    return text


def decrypt_rsa15(private_key: rsa.RSAPrivateKey, data: bytes) -> bytes:
    text = private_key.decrypt(bytes(data), padding.PKCS1v15())
    return text


def cipher_aes_cbc(key: bytes, init_vec: bytes) -> Cipher[modes.CBC]:
    # FIXME sonarlint reports critical vulnerability (python:S5542)
    return Cipher(algorithms.AES(key), modes.CBC(init_vec), default_backend())


def cipher_encrypt(cipher: Cipher[modes.CBC], data: bytes) -> bytes:
    encryptor = cipher.encryptor()
    return encryptor.update(data) + encryptor.finalize()


def cipher_decrypt(cipher: Cipher[modes.CBC], data: bytes) -> bytes:
    decryptor = cipher.decryptor()
    return decryptor.update(data) + decryptor.finalize()


def cipher_aes_ctr(key: bytes, init_vec: bytes) -> Cipher[modes.CTR]:
    """
    AES in counter mode; a stream cipher, encryptor and decryptor are the
    same operation. The full 128-bit init_vec is used as the initial counter
    block and incremented big-endian per 16-byte block.
    """
    return Cipher(algorithms.AES(key), modes.CTR(init_vec), default_backend())


def aes_ctr_crypt(key: bytes, init_vec: bytes, data: bytes) -> bytes:
    encryptor = cipher_aes_ctr(key, init_vec).encryptor()
    return encryptor.update(data) + encryptor.finalize()


def hmac_sha1(key: bytes, message: bytes) -> bytes:
    hasher = hmac.HMAC(key, hashes.SHA1(), backend=default_backend())
    hasher.update(message)
    return hasher.finalize()


def hmac_sha256(key: bytes, message: bytes) -> bytes:
    hasher = hmac.HMAC(key, hashes.SHA256(), backend=default_backend())
    hasher.update(message)
    return hasher.finalize()


def sha1_size() -> int:
    return hashes.SHA1().digest_size


def sha256_size() -> int:
    return hashes.SHA256().digest_size


def p_sha1(secret: bytes, seed: bytes, sizes: Sequence[int] = ()) -> tuple[bytes, ...]:
    """
    Derive one or more keys from secret and seed.
    (See specs part 6, 6.7.5 and RFC 2246 - TLS v1.0)
    Lengths of keys will match sizes argument
    """
    full_size = 0
    for size in sizes:
        full_size += size

    result = b""
    accum = seed
    while len(result) < full_size:
        accum = hmac_sha1(secret, accum)
        result += hmac_sha1(secret, accum + seed)

    parts = []
    for size in sizes:
        parts.append(result[:size])
        result = result[size:]
    return tuple(parts)


def p_sha256(secret: bytes, seed: bytes, sizes: Sequence[int] = ()) -> tuple[bytes, ...]:
    """
    Derive one or more keys from secret and seed.
    (See specs part 6, 6.7.5 and RFC 2246 - TLS v1.0)
    Lengths of keys will match sizes argument
    """
    full_size = 0
    for size in sizes:
        full_size += size

    result = b""
    accum = seed
    while len(result) < full_size:
        accum = hmac_sha256(secret, accum)
        result += hmac_sha256(secret, accum + seed)

    parts = []
    for size in sizes:
        parts.append(result[:size])
        result = result[size:]
    return tuple(parts)


def x509_name_to_string(name: x509.Name) -> str:
    parts = [f"{attr.oid._name}={attr.value!s}" for attr in name]
    return ", ".join(parts)


def x509_to_string(cert: x509.Certificate) -> str:
    """
    Convert x509 certificate to human-readable string
    """
    if cert.subject == cert.issuer:
        issuer = " (self-signed)"
    else:
        issuer = f", issuer: {x509_name_to_string(cert.issuer)}"
    # TODO: show more information
    return f"{x509_name_to_string(cert.subject)}{issuer}, {cert.not_valid_before_utc} - {cert.not_valid_after_utc}"


def check_certificate(cert: x509.Certificate, application_uri: str, hostname: str | None = None) -> bool:
    """
    check certificate if it matches the application_uri and log errors.
    """
    err = False
    now = datetime.now(UTC)
    if cert.not_valid_after_utc < now:
        _logger.error("certificate is no longer valid: valid until %s", cert.not_valid_after_utc)
        err = True
    if cert.not_valid_before_utc > now:
        _logger.error("certificate is not yet vaild: valid after %s", cert.not_valid_before_utc)
        err = True
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        san_uri = san.value.get_values_for_type(x509.UniformResourceIdentifier)
        if application_uri not in san_uri:
            _logger.warning(
                "certificate does not contain the application uri (%s). Most applications will reject a connection without it.",
                application_uri,
            )
            err = True
        if hostname is not None:
            san_dns_names = [name.casefold() for name in san.value.get_values_for_type(x509.DNSName)]
            if hostname.casefold() not in san_dns_names:
                _logger.warning(
                    "certificate does not contain the hostname in DNSNames %s. Some applications will check this.",
                    hostname,
                )
                err = True
    except x509.ExtensionNotFound:
        _logger.warning("certificate has no SubjectAlternativeName this is need for application verification!")
        err = True
    return err
