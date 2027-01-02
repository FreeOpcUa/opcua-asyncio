import asyncio
from asyncio import TimeoutError
from collections.abc import AsyncIterator
from pathlib import Path
from struct import pack

import anyio
import pytest
from cryptography import x509

from asyncua import CertProperties, Client, Server, Subscription, ua
from asyncua.crypto import security_policies, uacrypto
from asyncua.crypto.permission_rules import User, UserRole
from asyncua.crypto.security_policies import SECURITY_POLICY_TYPE_MAP, Decryptor, Verifier
from asyncua.crypto.validator import CertificateValidator, CertificateValidatorOptions
from asyncua.server.internal_server import InternalServer
from asyncua.server.user_managers import CertificateUserManager

from .conftest import find_free_port

pytestmark = pytest.mark.asyncio

port_num1 = find_free_port()
port_num2 = find_free_port()
port_num3 = find_free_port()
uri_crypto = "opc.tcp://127.0.0.1:{0:d}".format(port_num1)
uri_no_crypto = "opc.tcp://127.0.0.1:{0:d}".format(port_num2)
uri_crypto_cert = "opc.tcp://127.0.0.1:{0:d}".format(port_num3)
BASE_DIR = Path(__file__).parent.parent
EXAMPLE_PATH = BASE_DIR / "examples"
srv_crypto_params = [
    (EXAMPLE_PATH / "private-key-example.pem", EXAMPLE_PATH / "certificate-example.der"),
    (EXAMPLE_PATH / "private-key-3072-example.pem", EXAMPLE_PATH / "certificate-3072-example.der"),
]

peer_creds = {
    "certificate": EXAMPLE_PATH / "certificates/peer-certificate-example-1.der",
    "private_key": EXAMPLE_PATH / "certificates/peer-private-key-example-1.pem",
}

unauthorized_peer_creds = {
    "certificate": EXAMPLE_PATH / "certificates/peer-certificate-example-2.der",
    "private_key": EXAMPLE_PATH / "certificates/peer-private-key-example-2.pem",
}

encrypted_private_key_peer_creds = {
    "private_key": EXAMPLE_PATH / "certificates/peer-private-key-example-encrypted-private-key.pem",
    "certificate": EXAMPLE_PATH / "certificates/peer-certificate-example-encrypted-private-key.der",
    "password": b"password",
}


@pytest.fixture(params=srv_crypto_params)
async def srv_crypto_encrypted_key_one_cert(request):
    peer_certificate = encrypted_private_key_peer_creds["certificate"]
    user_manager = CertificateUserManager()
    key, cert = request.param
    await user_manager.add_admin(peer_certificate, "test1")

    srv = Server(user_manager=user_manager)

    await srv.init()
    srv.set_endpoint(uri_crypto_cert)
    srv.set_security_policy([ua.SecurityPolicyType.Basic256Sha256_SignAndEncrypt])
    await srv.load_certificate(cert)
    await srv.load_private_key(key)
    await srv.start()
    yield srv, cert
    # stop the server
    await srv.stop()


@pytest.fixture(params=srv_crypto_params)
async def srv_crypto_all_certs(request):
    # start our own server
    srv = Server()
    key, cert = request.param
    await srv.init()
    srv.set_endpoint(uri_crypto)
    await srv.load_certificate(cert)
    await srv.load_private_key(key)
    await srv.start()
    yield srv, cert
    # stop the server
    await srv.stop()


@pytest.fixture(params=srv_crypto_params)
async def srv_crypto_one_cert(request):
    peer_certificate = peer_creds["certificate"]
    user_manager = CertificateUserManager()
    key, cert = request.param
    await user_manager.add_admin(peer_certificate, "test1")

    srv = Server(user_manager=user_manager)

    await srv.init()
    srv.set_endpoint(uri_crypto_cert)
    srv.set_security_policy([ua.SecurityPolicyType.Basic256Sha256_SignAndEncrypt])
    await srv.load_certificate(cert)
    await srv.load_private_key(key)
    await srv.start()
    yield srv, cert
    # stop the server
    await srv.stop()


@pytest.fixture(params=srv_crypto_params)
async def srv_crypto_all_cert_basic128rsa15(request):
    # start our own server
    srv = Server()
    key, cert = request.param
    await srv.init()
    srv.set_endpoint(uri_crypto)
    srv.set_security_policy([ua.SecurityPolicyType.Basic128Rsa15_Sign])
    await srv.load_certificate(cert)
    await srv.load_private_key(key)
    await srv.start()
    yield srv, cert
    # stop the server
    await srv.stop()


@pytest.fixture()
async def srv_encrypt_only():
    srv = Server()
    key, cert = srv_crypto_params[0]
    await srv.init()
    srv.set_endpoint(f"opc.tcp://127.0.0.1:{find_free_port()}")
    srv.set_security_policy([ua.SecurityPolicyType.Basic256Sha256_SignAndEncrypt])
    await srv.load_certificate(cert)
    await srv.load_private_key(key)
    await srv.start()
    yield srv
    await srv.stop()


@pytest.fixture()
async def none_channel_to_encrypt_only_server(srv_encrypt_only):
    clt = Client(srv_encrypt_only.endpoint.geturl())
    await clt.connect_sessionless()
    yield clt
    await clt.disconnect_sessionless()


@pytest.fixture()
async def srv_no_crypto():
    # start our own server
    srv = Server()
    await srv.init()
    srv.set_endpoint(uri_no_crypto)
    await srv.start()
    yield srv
    # stop the server
    await srv.stop()


async def test_cert_warning():
    """check if a warning for a no longer valid cert is generated"""
    cert = await uacrypto.load_certificate(peer_creds["certificate"])
    assert uacrypto.check_certificate(cert, "abc")


async def test_nocrypto(srv_no_crypto):
    clt = Client(uri_no_crypto)
    async with clt:
        await clt.nodes.objects.get_children()


async def test_nocrypto_fail(srv_no_crypto):
    clt = Client(uri_no_crypto)
    with pytest.raises(ua.UaError):
        await clt.set_security_string(
            f"Basic256Sha256,Sign,{EXAMPLE_PATH / 'certificate-example.der'},{EXAMPLE_PATH / 'private-key-example.pem'}"
        )


async def test_basic256(srv_crypto_all_certs):
    _, cert = srv_crypto_all_certs
    clt = Client(uri_crypto)
    await clt.set_security_string(
        f"Basic256Sha256,Sign,{EXAMPLE_PATH / 'certificate-example.der'},{EXAMPLE_PATH / 'private-key-example.pem'},{cert}"
    )
    async with clt:
        assert await clt.nodes.objects.get_children()


async def test_basic128rsa15(srv_crypto_all_cert_basic128rsa15):
    _, cert = srv_crypto_all_cert_basic128rsa15
    clt = Client(uri_crypto)
    print(await clt.connect_and_get_server_endpoints())
    await clt.set_security_string(
        f"Basic128Rsa15,Sign,{EXAMPLE_PATH / 'certificate-example.der'},{EXAMPLE_PATH / 'private-key-example.pem'},{cert}"
    )
    async with clt:
        assert await clt.nodes.objects.get_children()


async def test_basic256_encrypt(srv_crypto_all_certs):
    _, cert = srv_crypto_all_certs
    clt = Client(uri_crypto)
    await clt.set_security_string(
        f"Basic256Sha256,SignAndEncrypt,{EXAMPLE_PATH / 'certificate-example.der'},{EXAMPLE_PATH / 'private-key-example.pem'},{cert}"
    )
    async with clt:
        assert await clt.nodes.objects.get_children()


async def test_basic256_encrypt_success(srv_crypto_all_certs):
    clt = Client(uri_crypto)
    _, cert = srv_crypto_all_certs
    await clt.set_security(
        security_policies.SecurityPolicyBasic256Sha256,
        f"{EXAMPLE_PATH / 'certificate-example.der'}",
        f"{EXAMPLE_PATH / 'private-key-example.pem'}",
        None,
        cert,
        ua.MessageSecurityMode.SignAndEncrypt,
    )

    async with clt:
        assert await clt.nodes.objects.get_children()


async def test_basic256_encrypt_use_certificate_bytes(srv_crypto_all_certs):
    clt = Client(uri_crypto)
    _, cert = srv_crypto_all_certs
    async with await anyio.open_file(cert, "rb") as server_cert:
        async with await anyio.open_file(f"{EXAMPLE_PATH / 'certificate-example.der'}", "rb") as user_cert:
            async with await anyio.open_file(f"{EXAMPLE_PATH / 'private-key-example.pem'}", "rb") as user_key:
                await clt.set_security(
                    security_policies.SecurityPolicyBasic256Sha256,
                    await user_cert.read(),
                    CertProperties(await user_key.read(), extension="pem"),
                    None,
                    await server_cert.read(),
                    ua.MessageSecurityMode.SignAndEncrypt,
                )

    async with clt:
        assert await clt.nodes.objects.get_children()


@pytest.mark.skip("# FIXME: how to make it fail???")
async def test_basic256_encrypt_fail(srv_crypto_all_certs):
    # FIXME: how to make it fail???
    _, _cert = srv_crypto_all_certs
    clt = Client(uri_crypto)
    with pytest.raises(ua.UaError):
        await clt.set_security(
            security_policies.SecurityPolicyBasic256Sha256,
            f"{EXAMPLE_PATH / 'certificate-example.der'}",
            f"{EXAMPLE_PATH / 'private-key-example.pem'}",
            None,
            None,
            mode=ua.MessageSecurityMode.None_,
        )


async def test_Aes128Sha256RsaOaep_encrypt_success(srv_crypto_all_certs):
    clt = Client(uri_crypto)
    _, cert = srv_crypto_all_certs
    await clt.set_security(
        security_policies.SecurityPolicyAes128Sha256RsaOaep,
        f"{EXAMPLE_PATH / 'certificate-example.der'}",
        f"{EXAMPLE_PATH / 'private-key-example.pem'}",
        None,
        cert,
        ua.MessageSecurityMode.SignAndEncrypt,
    )

    async with clt:
        assert await clt.nodes.objects.get_children()


async def test_Aes256Sha256RsaPss_encrypt_success(srv_crypto_all_certs):
    clt = Client(uri_crypto)
    _, cert = srv_crypto_all_certs
    await clt.set_security(
        security_policies.SecurityPolicyAes256Sha256RsaPss,
        f"{EXAMPLE_PATH / 'certificate-example.der'}",
        f"{EXAMPLE_PATH / 'private-key-example.pem'}",
        None,
        cert,
        ua.MessageSecurityMode.SignAndEncrypt,
    )

    async with clt:
        assert await clt.nodes.objects.get_children()


async def test_certificate_handling_success(srv_crypto_one_cert):
    _, cert = srv_crypto_one_cert
    clt = Client(uri_crypto_cert)
    await clt.set_security(
        security_policies.SecurityPolicyBasic256Sha256,
        peer_creds["certificate"],
        peer_creds["private_key"],
        None,
        cert,
        mode=ua.MessageSecurityMode.SignAndEncrypt,
    )
    async with clt:
        assert await clt.get_objects_node().get_children()


async def test_encrypted_private_key_handling_success(srv_crypto_encrypted_key_one_cert):
    _, cert = srv_crypto_encrypted_key_one_cert
    clt = Client(uri_crypto_cert)
    await clt.set_security(
        security_policies.SecurityPolicyBasic256Sha256,
        encrypted_private_key_peer_creds["certificate"],
        encrypted_private_key_peer_creds["private_key"],
        encrypted_private_key_peer_creds["password"],
        cert,
        mode=ua.MessageSecurityMode.SignAndEncrypt,
    )
    async with clt:
        assert await clt.get_objects_node().get_children()


async def test_encrypted_private_key_handling_success_with_cert_props(srv_crypto_encrypted_key_one_cert):
    _, cert = srv_crypto_encrypted_key_one_cert
    clt = Client(uri_crypto_cert)
    user_cert = uacrypto.CertProperties(encrypted_private_key_peer_creds["certificate"], "DER")
    user_key = uacrypto.CertProperties(
        path_or_content=encrypted_private_key_peer_creds["private_key"],
        password=encrypted_private_key_peer_creds["password"],
        extension="PEM",
    )
    server_cert = uacrypto.CertProperties(cert)
    await clt.set_security(
        security_policies.SecurityPolicyBasic256Sha256,
        user_cert,
        user_key,
        server_certificate=server_cert,
        mode=ua.MessageSecurityMode.SignAndEncrypt,
    )
    async with clt:
        assert await clt.get_objects_node().get_children()


async def test_certificate_handling_failure(srv_crypto_one_cert):
    _, _cert = srv_crypto_one_cert
    clt = Client(uri_crypto_cert)

    with pytest.raises(ua.uaerrors.BadUserAccessDenied):
        await clt.set_security(
            security_policies.SecurityPolicyBasic256Sha256,
            unauthorized_peer_creds["certificate"],
            unauthorized_peer_creds["private_key"],
            None,
            mode=ua.MessageSecurityMode.SignAndEncrypt,
        )

        async with clt:
            assert await clt.get_objects_node().get_children()


async def test_encrypted_private_key_handling_failure(srv_crypto_one_cert):
    _, cert = srv_crypto_one_cert
    clt = Client(uri_crypto_cert)

    with pytest.raises(ua.uaerrors.BadUserAccessDenied):
        await clt.set_security(
            security_policies.SecurityPolicyBasic256Sha256,
            unauthorized_peer_creds["certificate"],
            unauthorized_peer_creds["private_key"],
            None,  # Pass None for an empty password to test incorrect password.
            cert,
            mode=ua.MessageSecurityMode.SignAndEncrypt,
        )
        async with clt:
            assert await clt.get_objects_node().get_children()


async def test_certificate_handling_mismatched_creds(srv_crypto_one_cert):
    _, cert = srv_crypto_one_cert
    clt = Client(uri_crypto_cert)
    with pytest.raises((AttributeError, TimeoutError)):
        # either exception can be raise, depending on used python version
        # and crypto library version
        await clt.set_security(
            security_policies.SecurityPolicyBasic256Sha256,
            peer_creds["certificate"],
            unauthorized_peer_creds["private_key"],
            None,
            cert,
            mode=ua.MessageSecurityMode.SignAndEncrypt,
        )
        async with clt:
            assert await clt.get_objects_node().get_children()


async def test_secure_channel_key_expiration(srv_crypto_one_cert, mocker):
    timeout = 3
    _, cert = srv_crypto_one_cert
    clt = Client(uri_crypto_cert)
    clt.secure_channel_timeout = timeout * 1000
    user_cert = uacrypto.CertProperties(peer_creds["certificate"], "DER")
    user_key = uacrypto.CertProperties(
        path_or_content=peer_creds["private_key"],
        extension="PEM",
    )
    server_cert = uacrypto.CertProperties(cert)
    await clt.set_security(
        security_policies.SecurityPolicyBasic256Sha256,
        user_cert,
        user_key,
        server_certificate=server_cert,
        mode=ua.MessageSecurityMode.SignAndEncrypt,
    )
    async with clt:
        assert clt.uaclient.security_policy.symmetric_cryptography.Prev_Verifier is None
        assert clt.uaclient.security_policy.symmetric_cryptography.Prev_Decryptor is None

        await asyncio.sleep(timeout)
        sym_crypto = clt.uaclient.security_policy.symmetric_cryptography
        prev_verifier = sym_crypto.Prev_Verifier
        prev_decryptor = sym_crypto.Prev_Decryptor
        assert isinstance(prev_verifier, Verifier)
        assert isinstance(prev_decryptor, Decryptor)

        mock_decry_reset = mocker.patch.object(prev_verifier, "reset", wraps=prev_verifier.reset)
        mock_verif_reset = mocker.patch.object(prev_decryptor, "reset", wraps=prev_decryptor.reset)
        assert mock_decry_reset.call_count == 0
        assert mock_verif_reset.call_count == 0

        await asyncio.sleep(timeout * 0.3)
        assert await clt.get_objects_node().get_children()

        assert sym_crypto.key_expiration > 0
        assert sym_crypto.prev_key_expiration > 0
        assert sym_crypto.key_expiration > sym_crypto.prev_key_expiration

        assert mock_decry_reset.call_count == 1
        assert mock_verif_reset.call_count == 1
        assert clt.uaclient.security_policy.symmetric_cryptography.Prev_Verifier is None
        assert clt.uaclient.security_policy.symmetric_cryptography.Prev_Decryptor is None


async def test_always_catch_new_cert_on_set_security():
    """
    Test client reconnection after server cert update.
    This could be useful when we prefer to keep a unique
    client instance (i.e HaClient).
    """
    # Client connecting with encryption to server
    srv = Server()
    await srv.init()
    srv.set_endpoint(uri_crypto_cert)
    srv.set_security_policy([ua.SecurityPolicyType.Basic256Sha256_SignAndEncrypt])
    key, cert = srv_crypto_params[0]
    await srv.load_certificate(cert)
    await srv.load_private_key(key)
    await srv.start()
    clt = Client(uri_crypto_cert)
    peer_cert = peer_creds["certificate"]
    peer_key = peer_creds["private_key"]
    security_string = f"Basic256Sha256,SignAndEncrypt,{peer_cert},{peer_key}"
    await clt.set_security_string(security_string)
    assert await clt.connect_and_get_server_endpoints()
    srv_original_cert = clt.security_policy.peer_certificate
    await srv.stop()

    # Simulation of a server cert renewal
    srv = Server()
    await srv.init()
    srv.set_endpoint(uri_crypto_cert)
    srv.set_security_policy([ua.SecurityPolicyType.Basic256Sha256_SignAndEncrypt])
    key, cert = srv_crypto_params[1]
    await srv.load_certificate(cert)
    await srv.load_private_key(key)
    await srv.start()
    # The same client instance fails to open a SecureChannel because the
    # security_policy contains the previous SecurityMode and server certificate.
    with pytest.raises(TimeoutError):
        await clt.connect_and_get_server_endpoints()

    assert clt.security_policy == clt.uaclient.security_policy
    assert clt.security_policy.peer_certificate == srv_original_cert

    # If the server cert isn't passed to set_security we clear the security_policy
    await clt.set_security_string(security_string)
    assert await clt.connect_and_get_server_endpoints()
    assert clt.security_policy == clt.uaclient.security_policy
    assert clt.security_policy.peer_certificate
    assert clt.security_policy.peer_certificate != srv_original_cert
    await srv.stop()


async def test_anonymous_rejection():
    peer_certificate = peer_creds["certificate"]
    user_manager = CertificateUserManager()
    key, cert = srv_crypto_params[0]
    await user_manager.add_admin(peer_certificate, "test1")

    srv = Server(user_manager=user_manager)

    await srv.init()
    srv.set_endpoint(uri_crypto_cert)
    srv.set_security_policy([ua.SecurityPolicyType.Basic256Sha256_SignAndEncrypt])
    srv.set_identity_tokens([ua.UserNameIdentityToken, ua.X509IdentityToken])
    await srv.load_certificate(cert)
    await srv.load_private_key(key)
    await srv.start()
    clt = Client(uri_crypto_cert)
    await clt.set_security(
        security_policies.SecurityPolicyBasic256Sha256,
        peer_creds["certificate"],
        peer_creds["private_key"],
        None,
        cert,
        mode=ua.MessageSecurityMode.SignAndEncrypt,
    )
    with pytest.raises(ua.uaerrors.BadIdentityTokenRejected):
        await clt.connect()
    await srv.stop()


async def test_security_level_endpoints(srv_crypto_all_certs: tuple[Server, str]):
    srv = srv_crypto_all_certs[0]

    end_points: list[ua.EndpointDescription] = await srv.get_endpoints()

    for end_point in end_points:
        if end_point.SecurityMode == ua.MessageSecurityMode.None_:
            policy_type = ua.SecurityPolicyType.NoSecurity
        else:
            policy_type = ua.SecurityPolicyType[
                f"{end_point.SecurityPolicyUri.split('#')[1].replace('_', '')}_{end_point.SecurityMode.name}"
            ]
        assert end_point.SecurityLevel == SECURITY_POLICY_TYPE_MAP[policy_type][2]


async def test_certificate_validator(srv_crypto_one_cert):
    # the used certificate is not compliant with a valid OPC UA certificate so only unhappy flow can be tested!

    srv, cert = srv_crypto_one_cert

    validator = CertificateValidator(
        options=CertificateValidatorOptions.BASIC_VALIDATION | CertificateValidatorOptions.PEER_CLIENT
    )
    srv.set_certificate_validator(validator)

    clt = Client(uri_crypto_cert)
    await clt.set_security(
        security_policies.SecurityPolicyBasic256Sha256,
        peer_creds["certificate"],
        peer_creds["private_key"],
        None,
        cert,
        mode=ua.MessageSecurityMode.SignAndEncrypt,
    )

    validator.set_validate_options(options=CertificateValidatorOptions.URI | CertificateValidatorOptions.PEER_CLIENT)
    with pytest.raises(ua.uaerrors.BadCertificateInvalid):
        async with clt:
            assert await clt.get_objects_node().get_children()

    validator.set_validate_options(
        options=CertificateValidatorOptions.TIME_RANGE | CertificateValidatorOptions.PEER_CLIENT
    )
    with pytest.raises(ua.uaerrors.BadCertificateTimeInvalid):
        async with clt:
            assert await clt.get_objects_node().get_children()

    validator.set_validate_options(
        options=CertificateValidatorOptions.KEY_USAGE
        | CertificateValidatorOptions.EXT_KEY_USAGE
        | CertificateValidatorOptions.PEER_CLIENT
    )
    with pytest.raises(ua.uaerrors.BadCertificateInvalid):
        async with clt:
            assert await clt.get_objects_node().get_children()


async def test_encrypt_only_server_rejects_session_on_none_channel(none_channel_to_encrypt_only_server):
    with pytest.raises(ua.uaerrors.BadSecurityPolicyRejected):
        await none_channel_to_encrypt_only_server.create_session()


async def test_encrypt_only_server_rejects_read_and_write_on_none_channel(none_channel_to_encrypt_only_server):
    clt = none_channel_to_encrypt_only_server
    with pytest.raises(ua.uaerrors.BadSecurityPolicyRejected):
        await clt.nodes.server_state.read_value()
    with pytest.raises(ua.uaerrors.BadSecurityPolicyRejected):
        await clt.nodes.server_state.write_value(0)


async def test_encrypt_only_server_rejects_register_server_on_none_channel(none_channel_to_encrypt_only_server):
    with pytest.raises(ua.uaerrors.BadSecurityPolicyRejected):
        await none_channel_to_encrypt_only_server.uaclient.register_server(ua.RegisteredServer())


async def test_encrypt_only_server_answers_discovery_on_none_channel(srv_encrypt_only):
    clt = Client(srv_encrypt_only.endpoint.geturl())

    endpoints = await clt.connect_and_get_server_endpoints()
    servers = await clt.connect_and_find_servers()

    assert {endpoint.SecurityMode for endpoint in endpoints} == {ua.MessageSecurityMode.SignAndEncrypt}
    assert servers


async def test_none_channel_to_encrypt_only_server_survives_renewal(none_channel_to_encrypt_only_server):
    clt = none_channel_to_encrypt_only_server
    await clt.open_secure_channel(renew=True)

    assert await clt.get_endpoints()
    with pytest.raises(ua.uaerrors.BadSecurityPolicyRejected):
        await clt.create_session()


class PasswordUserManager:
    def get_user(
        self,
        iserver: InternalServer,
        username: str | None = None,
        password: str | None = None,
        certificate: bytes | None = None,
    ) -> User | None:
        if username == "admin" and password == "secret":
            return User(role=UserRole.Admin, name="admin")
        return None


user_token_policies = [
    security_policies.SecurityPolicyBasic256Sha256,
    security_policies.SecurityPolicyAes128Sha256RsaOaep,
    security_policies.SecurityPolicyAes256Sha256RsaPss,
]


@pytest.fixture()
async def srv_crypto_password() -> AsyncIterator[Path]:
    key, cert = srv_crypto_params[0]
    srv = Server(user_manager=PasswordUserManager())
    await srv.init()
    srv.set_endpoint(uri_crypto)
    await srv.load_certificate(cert)
    await srv.load_private_key(key)
    await srv.start()
    yield cert
    await srv.stop()


async def password_client(policy: type[security_policies.SecurityPolicy], server_cert: Path) -> Client:
    clt = Client(uri_crypto)
    await clt.set_security(
        policy,
        peer_creds["certificate"],
        peer_creds["private_key"],
        None,
        server_cert,
        ua.MessageSecurityMode.SignAndEncrypt,
    )
    clt.set_user("admin")
    clt.set_password("secret")
    return clt


def record_user_tokens(clt: Client) -> list[ua.UserNameIdentityToken]:
    tokens: list[ua.UserNameIdentityToken] = []
    add_user_auth = clt._add_user_auth

    def recording_add_user_auth(
        params: ua.ActivateSessionParameters, username: str | None, password: str | None
    ) -> None:
        add_user_auth(params, username, password)
        tokens.append(params.UserIdentityToken)

    clt._add_user_auth = recording_add_user_auth
    return tokens


def send_user_token(clt: Client, token: ua.UserNameIdentityToken) -> None:
    def add_recorded_user_auth(
        params: ua.ActivateSessionParameters, username: str | None, password: str | None
    ) -> None:
        params.UserIdentityToken = token

    clt._add_user_auth = add_recorded_user_auth


@pytest.mark.parametrize("policy", user_token_policies)
async def test_encrypted_password_login(
    srv_crypto_password: Path, policy: type[security_policies.SecurityPolicy]
) -> None:
    clt = await password_client(policy, srv_crypto_password)
    tokens = record_user_tokens(clt)
    async with clt:
        assert tokens[0].EncryptionAlgorithm
        assert await clt.nodes.objects.add_folder(2, f"Folder{policy.__name__}")
        await clt.activate_session("admin", "secret")
        assert await clt.nodes.objects.get_children()


async def test_build_activation_parameters_for_additional_session(srv_crypto_password: Path) -> None:
    clt = await password_client(security_policies.SecurityPolicyBasic256Sha256, srv_crypto_password)
    await clt.connect_sessionless()
    try:
        params = ua.CreateSessionParameters()
        params.EndpointUrl = clt.server_url.geturl()
        params.ClientDescription.ApplicationUri = clt.application_uri
        params.ClientCertificate = clt.security_policy.host_certificate
        params.ClientNonce = b"a" * 32
        params.RequestedSessionTimeout = 60_000
        session = await clt.uaclient.create_session_object(params)
        activation = clt.build_activate_session_parameters(session, username="admin", password="secret")
        assert isinstance(activation.UserIdentityToken, ua.UserNameIdentityToken)
        assert activation.UserIdentityToken.EncryptionAlgorithm
        await session.activate_session(activation)

        subscription = Subscription(
            session,
            ua.CreateSubscriptionParameters(
                RequestedPublishingInterval=100, RequestedLifetimeCount=100, RequestedMaxKeepAliveCount=10
            ),
        )
        await subscription.init()
        await session._stop_publish_loop()
        clt.disconnect_socket()
        await clt.connect_sessionless()
        activation = clt.build_activate_session_parameters(session, username="admin", password="secret")
        await session.activate_session(activation)
        read = ua.ReadValueId(NodeId=ua.NodeIds.Server_ServerStatus_State, AttributeId=ua.AttributeIds.Value)
        values = await session.read(ua.ReadParameters(NodesToRead=[read]))
        assert values[0].to_python() == ua.ServerState.Running
    finally:
        await clt.disconnect()


@pytest.mark.parametrize("policy", user_token_policies)
async def test_encrypted_password_of_another_session_is_rejected(
    srv_crypto_password: Path, policy: type[security_policies.SecurityPolicy]
) -> None:
    first = await password_client(policy, srv_crypto_password)
    tokens = record_user_tokens(first)
    async with first:
        second = await password_client(policy, srv_crypto_password)
        send_user_token(second, tokens[0])
        with pytest.raises(ua.uaerrors.BadIdentityTokenInvalid):
            await second.connect()
        await second.disconnect()


async def test_encrypted_password_is_rejected_when_sent_again_in_its_session(srv_crypto_password: Path) -> None:
    clt = await password_client(security_policies.SecurityPolicyBasic256Sha256, srv_crypto_password)
    tokens = record_user_tokens(clt)
    async with clt:
        send_user_token(clt, tokens[0])
        with pytest.raises(ua.uaerrors.BadIdentityTokenInvalid):
            await clt.activate_session("admin", "secret")


def send_password_encrypted_for(clt: Client, policy: type[security_policies.SecurityPolicy]) -> None:
    def add_user_auth(params: ua.ActivateSessionParameters, username: str | None, password: str | None) -> None:
        data, algorithm = clt._encrypt_password(password, policy.URI)
        params.UserIdentityToken = ua.UserNameIdentityToken(
            PolicyId=clt.server_policy(ua.UserTokenType.UserName).PolicyId,
            UserName=username,
            Password=data,
            EncryptionAlgorithm=algorithm or None,
        )

    clt._add_user_auth = add_user_auth


@pytest.mark.parametrize(
    ("channel_policy", "password_policy"),
    [
        (security_policies.SecurityPolicyBasic256Sha256, security_policies.SecurityPolicyBasic128Rsa15),
        (security_policies.SecurityPolicyBasic256Sha256, security_policies.SecurityPolicyAes256Sha256RsaPss),
        (security_policies.SecurityPolicyAes128Sha256RsaOaep, security_policies.SecurityPolicyBasic128Rsa15),
        (security_policies.SecurityPolicyAes256Sha256RsaPss, security_policies.SecurityPolicyBasic256Sha256),
        (security_policies.SecurityPolicyAes256Sha256RsaPss, security_policies.SecurityPolicyBasic128Rsa15),
    ],
)
async def test_password_encrypted_with_an_algorithm_of_another_policy_is_rejected(
    srv_crypto_password: Path,
    channel_policy: type[security_policies.SecurityPolicy],
    password_policy: type[security_policies.SecurityPolicy],
) -> None:
    clt = await password_client(channel_policy, srv_crypto_password)
    send_password_encrypted_for(clt, password_policy)
    with pytest.raises(ua.uaerrors.BadSecurityPolicyRejected):
        await clt.connect()
    await clt.disconnect()


@pytest.mark.parametrize("policy", user_token_policies)
async def test_plaintext_password_is_rejected_when_the_endpoint_requires_encryption(
    srv_crypto_password: Path, policy: type[security_policies.SecurityPolicy]
) -> None:
    clt = await password_client(policy, srv_crypto_password)
    send_user_token(clt, ua.UserNameIdentityToken(PolicyId="username", UserName="admin", Password=b"secret"))
    with pytest.raises(ua.uaerrors.BadSecurityPolicyRejected):
        await clt.connect()
    await clt.disconnect()


async def test_plaintext_password_is_rejected_on_a_none_channel_that_offers_encryption(
    srv_crypto_password: Path,
) -> None:
    clt = Client(uri_crypto)
    clt.set_user("admin")
    clt.set_password("secret")
    async with clt:
        assert await clt.nodes.objects.get_children()
        send_user_token(clt, ua.UserNameIdentityToken(PolicyId="username", UserName="admin", Password=b"secret"))
        with pytest.raises(ua.uaerrors.BadSecurityPolicyRejected):
            await clt.activate_session("admin", "secret")


async def test_user_name_without_password_reaches_the_user_manager(srv_crypto_password: Path) -> None:
    clt = await password_client(security_policies.SecurityPolicyBasic256Sha256, srv_crypto_password)
    clt.set_password("")
    with pytest.raises(ua.uaerrors.BadUserAccessDenied):
        await clt.connect()
    await clt.disconnect()


async def user_certificate_client(
    server_cert: Path, signature_policy: type[security_policies.SecurityPolicy]
) -> Client:
    clt = Client(uri_crypto_cert)
    await clt.set_security(
        security_policies.SecurityPolicyBasic256Sha256,
        peer_creds["certificate"],
        peer_creds["private_key"],
        None,
        server_cert,
        ua.MessageSecurityMode.SignAndEncrypt,
    )
    user_certificate = await uacrypto.load_certificate(peer_creds["certificate"])
    user_private_key = await uacrypto.load_private_key(peer_creds["private_key"])

    def add_user_auth(params: ua.ActivateSessionParameters, username: str | None, password: str | None) -> None:
        assert clt.security_policy.peer_certificate and clt._server_nonce
        challenge = clt.security_policy.peer_certificate + clt._server_nonce
        signature, algorithm = security_policies.sign_asymmetric(user_private_key, challenge, signature_policy.URI)
        params.UserIdentityToken = ua.X509IdentityToken(
            PolicyId=clt.server_policy(ua.UserTokenType.Certificate).PolicyId,
            CertificateData=uacrypto.der_from_x509(user_certificate),
        )
        params.UserTokenSignature = ua.SignatureData(Algorithm=algorithm, Signature=signature)

    clt.set_user("test1")
    clt._add_user_auth = add_user_auth
    return clt


async def test_user_certificate_signed_with_the_algorithm_of_the_endpoint(srv_crypto_one_cert) -> None:
    _, cert = srv_crypto_one_cert
    async with await user_certificate_client(cert, security_policies.SecurityPolicyBasic256Sha256) as clt:
        assert await clt.nodes.objects.get_children()


@pytest.mark.parametrize(
    "signature_policy",
    [security_policies.SecurityPolicyBasic128Rsa15, security_policies.SecurityPolicyAes256Sha256RsaPss],
)
async def test_user_certificate_signed_with_an_algorithm_of_another_policy_is_rejected(
    srv_crypto_one_cert, signature_policy: type[security_policies.SecurityPolicy]
) -> None:
    _, cert = srv_crypto_one_cert
    clt = await user_certificate_client(cert, signature_policy)
    with pytest.raises(ua.uaerrors.BadSecurityPolicyRejected):
        await clt.connect()
    await clt.disconnect()


async def test_user_certificate_is_rejected_when_the_endpoint_does_not_offer_it() -> None:
    srv = Server(user_manager=PasswordUserManager())
    await srv.init()
    srv.set_endpoint(uri_no_crypto)
    srv.set_security_policy([ua.SecurityPolicyType.NoSecurity])
    clt = Client(uri_no_crypto)
    clt.user_certificate = await uacrypto.load_certificate(peer_creds["certificate"])
    clt.user_private_key = await uacrypto.load_private_key(peer_creds["private_key"])
    add_certificate_auth = clt._add_certificate_auth

    def add_signed_certificate_auth(
        params: ua.ActivateSessionParameters,
        certificate: x509.Certificate,
        challenge: bytes,
        chain: list[x509.Certificate] | None = None,
    ) -> None:
        add_certificate_auth(params, certificate, challenge, chain)
        signature, algorithm = security_policies.sign_asymmetric(
            clt.user_private_key, challenge, security_policies.SecurityPolicyBasic256Sha256.URI
        )
        params.UserTokenSignature = ua.SignatureData(Algorithm=algorithm, Signature=signature)

    clt._add_certificate_auth = add_signed_certificate_auth
    async with srv:
        with pytest.raises(ua.uaerrors.BadIdentityTokenRejected):
            await clt.connect()
        await clt.disconnect()


def encrypted_user_token(srv: Server, secret: bytes) -> ua.UserNameIdentityToken:
    public_key = srv.iserver.private_key.public_key()
    password, algorithm = security_policies.encrypt_asymmetric(
        public_key, secret, security_policies.SecurityPolicyBasic256Sha256.URI
    )
    return ua.UserNameIdentityToken(UserName="admin", Password=password, EncryptionAlgorithm=algorithm)


@pytest.mark.parametrize(
    "secret",
    [
        b"",
        pack("<I", 6) + b"secret",
        pack("<I", 38) + b"secret" + bytes(32),
        pack("<I", 6) + b"secret" + b"\x01" * 32,
        pack("<I", 70) + b"secret" + b"\x01" * 32,
        pack("<i", -1),
    ],
)
async def test_decrypt_user_token_rejects_a_secret_without_the_session_nonce(secret: bytes) -> None:
    srv = Server(user_manager=PasswordUserManager())
    await srv.load_private_key(srv_crypto_params[0][0])
    session = srv.iserver.create_session("test")
    session.nonce = b"\x01" * 32
    with pytest.raises(ValueError):
        srv.iserver.decrypt_user_token(session, encrypted_user_token(srv, secret))


async def test_decrypt_user_token_returns_the_password_before_the_session_nonce() -> None:
    srv = Server(user_manager=PasswordUserManager())
    await srv.load_private_key(srv_crypto_params[0][0])
    session = srv.iserver.create_session("test")
    session.nonce = b"\x01" * 32
    token = encrypted_user_token(srv, pack("<I", 38) + b"secret" + session.nonce)
    assert srv.iserver.decrypt_user_token(session, token) == ("admin", "secret")


async def test_decrypt_user_token_ignores_padding_after_the_session_nonce() -> None:
    srv = Server(user_manager=PasswordUserManager())
    await srv.load_private_key(srv_crypto_params[0][0])
    session = srv.iserver.create_session("test")
    session.nonce = b"\x01" * 32
    token = encrypted_user_token(srv, pack("<I", 38) + b"secret" + session.nonce + bytes(150))
    assert srv.iserver.decrypt_user_token(session, token) == ("admin", "secret")
