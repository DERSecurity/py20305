"""Tests for py20305.tls_policy: validation, platform checks and real PQC handshakes."""

from __future__ import annotations

import datetime
import socket
import ssl
import threading
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from py20305 import tls_policy
from py20305.client.tls import TlsConfig, create_ssl_context
from py20305.config import TlsFileConfig
from py20305.subscription.notification_server import NotificationServer
from py20305.tls_policy import (
    ML_DSA_SIGALGS,
    PQC_DEFAULT_CIPHERSUITES,
    PQC_DEFAULT_GROUPS,
    TlsPolicy,
    connection_details,
    describe_connection,
)

try:
    from cryptography.hazmat.primitives.asymmetric import mldsa
except ImportError:  # cryptography without ML-DSA
    mldsa = None  # type: ignore[assignment]

HAS_315_API = hasattr(ssl.SSLContext, "set_groups")
HAS_PQC = HAS_315_API and ssl.OPENSSL_VERSION_INFO >= (3, 5) and mldsa is not None
needs_315 = pytest.mark.skipif(not HAS_315_API, reason="needs Python 3.15 context methods")
needs_pqc = pytest.mark.skipif(
    not HAS_PQC, reason="needs Python 3.15, OpenSSL 3.5 and cryptography with ML-DSA"
)


# --- certificates ----------------------------------------------------------


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _write_pki(directory: Path, *, ml_dsa: bool) -> dict[str, Path]:
    """Write a CA, a server certificate for localhost and a client certificate.

    Returns the paths keyed ca, server_cert, server_key, client_cert, client_key.
    """

    def new_key():  # type: ignore[no-untyped-def]
        return (
            mldsa.MLDSA65PrivateKey.generate()
            if ml_dsa
            else ec.generate_private_key(ec.SECP256R1())
        )

    digest = None if ml_dsa else hashes.SHA256()
    now = datetime.datetime.now(datetime.UTC)
    ca_key = new_key()
    ca = (
        x509.CertificateBuilder()
        .subject_name(_name("Test CA"))
        .issuer_name(_name("Test CA"))
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, False, False),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), False)
        .sign(ca_key, digest)
    )
    paths = {"ca": directory / "ca.pem"}
    paths["ca"].write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    for role in ("server", "client"):
        key = new_key()
        builder = (
            x509.CertificateBuilder()
            .subject_name(_name("localhost" if role == "server" else "client"))
            .issuer_name(ca.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False
            )
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
        )
        if role == "server":
            builder = builder.add_extension(
                x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False
            )
        cert = builder.sign(ca_key, digest)
        paths[f"{role}_cert"] = directory / f"{role}.pem"
        paths[f"{role}_key"] = directory / f"{role}.key"
        paths[f"{role}_cert"].write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        paths[f"{role}_key"].write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    return paths


def _server_context(paths: dict[str, Path], policy: TlsPolicy) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    policy.apply(context)
    context.load_cert_chain(str(paths["server_cert"]), str(paths["server_key"]))
    context.load_verify_locations(str(paths["ca"]))
    context.verify_mode = ssl.CERT_REQUIRED
    return context


def _handshake(server: ssl.SSLContext, client: ssl.SSLContext) -> dict[str, str | None]:
    """Run one loopback handshake and return what the client side negotiated.

    Raises ssl.SSLError when the handshake fails.
    """
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]

    def serve() -> None:
        connection, _ = listener.accept()
        try:
            with server.wrap_socket(connection, server_side=True) as tls:
                tls.recv(1)
        except (ssl.SSLError, OSError):
            pass
        finally:
            listener.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        raw = socket.create_connection(("127.0.0.1", port), timeout=10)
        with client.wrap_socket(raw, server_hostname="localhost") as tls:
            details = connection_details(tls)
            tls.sendall(b"x")
    finally:
        thread.join(timeout=10)
    return details


# --- validation ------------------------------------------------------------


def test_default_policy_changes_nothing():
    assert TlsPolicy().is_default()
    assert not TlsPolicy(max_version="1.3").is_default()
    assert not TlsPolicy(pqc=True).is_default()


def test_from_mapping_ignores_other_keys_and_none_values():
    policy = TlsPolicy.from_mapping(
        {"client_cert": "c.pem", "groups": ["X25519MLKEM768"], "sigalgs": None}, where="tls"
    )
    assert policy.groups == ("X25519MLKEM768",)
    assert policy.sigalgs is None


def test_list_given_as_text_is_split_on_colons_and_commas():
    assert TlsPolicy(groups="X25519MLKEM768:secp256r1, x25519").groups == (  # type: ignore[arg-type]
        "X25519MLKEM768",
        "secp256r1",
        "x25519",
    )


def test_empty_list_is_refused():
    with pytest.raises(ValueError, match=r"tls\.groups needs at least one name"):
        TlsPolicy(groups=())


def test_unknown_version_is_refused():
    with pytest.raises(ValueError, match=r'tls\.min_version is "1.2" or "1.3"'):
        TlsPolicy(min_version="1.1")


def test_min_above_max_is_refused():
    with pytest.raises(ValueError, match="above"):
        TlsPolicy(min_version="1.3", max_version="1.2")


def test_cipher_alias_is_refused():
    with pytest.raises(ValueError, match=r"tls\.ciphers: 'AES' is not one TLS 1.2 cipher suite"):
        TlsPolicy(ciphers=("AES",))


@pytest.mark.parametrize(
    ("field", "entry"),
    [
        ("ciphersuites", "DEFAULT"),
        ("ciphersuites", "TLS_AES_256_GCM_SHA384+TLS_AES_128_GCM_SHA256"),
        ("groups", "?X25519MLKEM768"),
        ("groups", "*X25519MLKEM768"),
        ("groups", "X25519MLKEM768/secp256r1"),
        ("groups", "-X25519"),
        ("groups", "DEFAULT"),
        ("groups", "default"),
        ("sigalgs", "ECDSA+SHA256"),
        ("sigalgs", "?mldsa65"),
        ("sigalgs", "ALL"),
    ],
)
def test_list_entry_with_an_openssl_operator_or_keyword_is_refused(field, entry):
    with pytest.raises(ValueError, match=rf"tls\.{field}: .* is not one name"):
        TlsPolicy(**{field: (entry,)})


@pytest.mark.parametrize(
    ("field", "names"),
    [
        ("ciphersuites", ("TLS_AES_256_GCM_SHA384", "TLS_CHACHA20_POLY1305_SHA256")),
        ("groups", ("X25519MLKEM768", "SecP256r1MLKEM768", "secp256r1", "P-256", "ffdhe2048")),
        ("sigalgs", ("mldsa65", "ecdsa_secp256r1_sha256", "rsa_pss_rsae_sha256", "ed25519")),
    ],
)
def test_list_entries_that_are_single_names_are_accepted(field, names):
    assert getattr(TlsPolicy(**{field: names}), field) == names


def test_ccm8_cipher_is_accepted():
    assert TlsPolicy(ciphers=("ECDHE-ECDSA-AES128-CCM8",)).ciphers == ("ECDHE-ECDSA-AES128-CCM8",)


def test_pqc_refuses_tls12():
    with pytest.raises(ValueError, match=r"pqc uses TLS 1.3 only; remove tls\.min_version"):
        TlsPolicy(pqc=True, min_version="1.2")
    with pytest.raises(ValueError, match=r"remove tls\.ciphers"):
        TlsPolicy(pqc=True, ciphers=("ECDHE-ECDSA-AES128-GCM-SHA256",))


def test_pqc_refuses_classical_groups_and_signatures():
    with pytest.raises(ValueError, match="only ML-KEM groups"):
        TlsPolicy(pqc=True, groups=("X25519MLKEM768", "x25519"))
    with pytest.raises(ValueError, match="only ML-DSA schemes"):
        TlsPolicy(pqc=True, sigalgs=("ecdsa_secp256r1_sha256",))


def test_pqc_fills_post_quantum_defaults():
    policy = TlsPolicy(pqc=True).effective()
    assert (policy.min_version, policy.max_version) == ("1.3", "1.3")
    assert (
        policy.groups
        == PQC_DEFAULT_GROUPS
        == (
            "X25519MLKEM768",
            "SecP256r1MLKEM768",
            "SecP384r1MLKEM1024",
        )
    )
    assert policy.sigalgs == ML_DSA_SIGALGS == ("mldsa87", "mldsa65", "mldsa44")
    assert policy.ciphersuites == PQC_DEFAULT_CIPHERSUITES == ("TLS_AES_256_GCM_SHA384",)


def test_pqc_keeps_given_groups():
    assert TlsPolicy(pqc=True, groups=("MLKEM1024",)).effective().groups == ("MLKEM1024",)


def test_policy_needing_new_api_is_refused_without_it(monkeypatch):
    monkeypatch.setattr(tls_policy, "has_policy_api", lambda: False)
    with pytest.raises(ValueError, match=r"tls\.groups needs Python 3.15 or later"):
        TlsPolicy(groups=("x25519",)).check_platform()


def test_pqc_is_refused_on_old_openssl(monkeypatch):
    monkeypatch.setattr(ssl, "OPENSSL_VERSION_INFO", (3, 0, 13, 0, 0))
    with pytest.raises(ValueError, match="needs OpenSSL 3.5 or later"):
        TlsPolicy(pqc=True).check_platform()


def test_versions_alone_apply_on_any_python():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    TlsPolicy(min_version="1.3", max_version="1.3").apply(context)
    assert context.minimum_version == ssl.TLSVersion.TLSv1_3
    assert context.maximum_version == ssl.TLSVersion.TLSv1_3


def test_pqc_refuses_an_ecdsa_certificate(tmp_path):
    paths = _write_pki(tmp_path, ml_dsa=False)
    with pytest.raises(ValueError, match="needs an ML-DSA certificate"):
        TlsPolicy(pqc=True).check_certificate(paths["client_cert"].read_bytes(), source="client")


@pytest.mark.skipif(mldsa is None, reason="needs cryptography with ML-DSA")
def test_pqc_accepts_an_ml_dsa_certificate(tmp_path):
    paths = _write_pki(tmp_path, ml_dsa=True)
    TlsPolicy(pqc=True).check_certificate(paths["client_cert"].read_bytes())


class _OldOpenSslConnection:
    """A connection on Python 3.15 built against OpenSSL older than 3.2."""

    def version(self):
        return "TLSv1.3"

    def cipher(self):
        return ("TLS_AES_256_GCM_SHA384", "TLSv1.3", 256)

    def group(self):
        raise NotImplementedError("Getting selected group requires OpenSSL 3.2 or later.")

    def server_sigalg(self):
        return "ecdsa_secp256r1_sha256"

    def client_sigalg(self):
        return None


def test_connection_details_reports_no_group_when_openssl_cannot_give_it():
    details = connection_details(_OldOpenSslConnection())
    assert details == {
        "version": "TLSv1.3",
        "cipher": "TLS_AES_256_GCM_SHA384",
        "group": None,
        "server_sigalg": "ecdsa_secp256r1_sha256",
        "client_sigalg": None,
    }


def test_describe_connection_leaves_out_unknown_values():
    line = describe_connection(
        {"version": "TLSv1.3", "cipher": "TLS_AES_256_GCM_SHA384", "group": None}
    )
    assert line == "version TLSv1.3, suite TLS_AES_256_GCM_SHA384"


# --- TlsConfig and the configuration file -----------------------------------


def test_additional_ciphers_cannot_combine_with_forced_ciphers(tmp_path):
    paths = _write_pki(tmp_path, ml_dsa=False)
    config = TlsConfig(
        client_cert=paths["client_cert"],
        client_key=paths["client_key"],
        ca_cert=paths["ca"],
        additional_ciphers=("ECDHE-RSA-AES256-GCM-SHA384",),
        policy=TlsPolicy(ciphers=("ECDHE-ECDSA-AES128-CCM8",)),
    )
    with pytest.raises(ValueError, match="cannot be combined"):
        create_ssl_context(config)


def test_forced_ciphers_replace_the_ieee_2030_5_list(tmp_path):
    paths = _write_pki(tmp_path, ml_dsa=False)
    config = TlsConfig(
        client_cert=paths["client_cert"],
        client_key=paths["client_key"],
        ca_cert=paths["ca"],
        policy=TlsPolicy(ciphers=("ECDHE-ECDSA-AES128-GCM-SHA256",)),
    )
    context = create_ssl_context(config)
    offered = {c["name"] for c in context.get_ciphers() if c["protocol"] == "TLSv1.2"}
    assert offered == {"ECDHE-ECDSA-AES128-GCM-SHA256"}


def test_pqc_client_refuses_an_ecdsa_client_certificate(tmp_path):
    paths = _write_pki(tmp_path, ml_dsa=False)
    config = TlsConfig(
        client_cert=paths["client_cert"],
        client_key=paths["client_key"],
        ca_cert=paths["ca"],
        policy=TlsPolicy(pqc=True),
    )
    with pytest.raises(ValueError, match="needs an ML-DSA certificate"):
        create_ssl_context(config)


def test_config_file_refuses_additional_ciphers_with_pqc():
    with pytest.raises(ValueError, match=r"additional_ciphers cannot be combined with tls\.pqc"):
        TlsFileConfig(
            client_cert=Path("c.pem"),
            client_key=Path("c.key"),
            ca_cert=Path("ca.pem"),
            additional_ciphers=("ECDHE-RSA-AES256-GCM-SHA384",),
            pqc=True,
        )


def test_config_file_builds_the_policy():
    config = TlsFileConfig(
        client_cert=Path("c.pem"),
        client_key=Path("c.key"),
        ca_cert=Path("ca.pem"),
        max_version="1.3",
        groups=("X25519MLKEM768",),
    )
    policy = config.policy()
    assert policy.max_version == "1.3"
    assert policy.groups == ("X25519MLKEM768",)
    assert not policy.pqc


# --- real handshakes (Python 3.15 + OpenSSL 3.5) ------------------------------


@needs_315
def test_unknown_group_is_refused_by_name():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    with pytest.raises(ValueError, match=r"tls\.groups: OpenSSL refused 'NOPE'"):
        TlsPolicy(groups=("NOPE",)).apply(context)


@needs_315
def test_unknown_ciphersuite_is_refused_by_name():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    with pytest.raises(ValueError, match="does not offer TLS_NOPE"):
        TlsPolicy(ciphersuites=("TLS_NOPE", "TLS_AES_256_GCM_SHA384")).apply(context)


def test_default_client_keeps_security_level_0_for_ccm8(tmp_path):
    paths = _write_pki(tmp_path, ml_dsa=False)
    context = create_ssl_context(
        TlsConfig(
            client_cert=paths["client_cert"],
            client_key=paths["client_key"],
            ca_cert=paths["ca"],
        )
    )
    assert context.security_level == 0


@pytest.mark.parametrize(
    ("ciphers", "level"),
    [
        (("ECDHE-ECDSA-AES256-GCM-SHA384",), 2),
        (("ECDHE-ECDSA-AES128-CCM8", "ECDHE-ECDSA-AES256-GCM-SHA384"), 0),
    ],
)
def test_forced_ciphers_set_security_level_0_only_for_ccm8(
    tmp_path: Path, ciphers: tuple[str, ...], level: int
) -> None:
    paths = _write_pki(tmp_path, ml_dsa=False)
    context = create_ssl_context(
        TlsConfig(
            client_cert=paths["client_cert"],
            client_key=paths["client_key"],
            ca_cert=paths["ca"],
            policy=TlsPolicy(ciphers=ciphers),
        )
    )
    assert context.security_level == level


def test_tls13_minimum_restores_security_level_2():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.set_ciphers("ECDHE-ECDSA-AES128-CCM8:@SECLEVEL=0")
    TlsPolicy(min_version="1.3", max_version="1.3").apply(context)
    assert context.security_level == 2


@needs_pqc
def test_pqc_client_and_listener_run_at_security_level_2(tmp_path):
    paths = _write_pki(tmp_path, ml_dsa=True)
    config = TlsConfig(
        client_cert=paths["client_cert"],
        client_key=paths["client_key"],
        ca_cert=paths["ca"],
        policy=TlsPolicy(pqc=True),
    )
    assert create_ssl_context(config).security_level == 2
    listener = NotificationServer(tls=config)._create_server_ssl_context()
    assert listener is not None and listener.security_level == 2


@needs_pqc
def test_pqc_client_negotiates_ml_kem_and_ml_dsa(tmp_path):
    paths = _write_pki(tmp_path, ml_dsa=True)
    server = _server_context(paths, TlsPolicy(pqc=True))
    client = create_ssl_context(
        TlsConfig(
            client_cert=paths["client_cert"],
            client_key=paths["client_key"],
            ca_cert=paths["ca"],
            policy=TlsPolicy(pqc=True),
        )
    )
    details = _handshake(server, client)
    assert details["version"] == "TLSv1.3"
    assert details["cipher"] == "TLS_AES_256_GCM_SHA384"
    assert details["group"] == "X25519MLKEM768"
    assert details["server_sigalg"] == "mldsa65"


@needs_pqc
def test_pqc_client_is_refused_by_a_classical_server(tmp_path):
    (tmp_path / "pqc").mkdir()
    (tmp_path / "ec").mkdir()
    pqc_paths = _write_pki(tmp_path / "pqc", ml_dsa=True)
    classical = _write_pki(tmp_path / "ec", ml_dsa=False)
    server = _server_context(classical, TlsPolicy(groups=("x25519", "secp256r1")))
    client = create_ssl_context(
        TlsConfig(
            client_cert=pqc_paths["client_cert"],
            client_key=pqc_paths["client_key"],
            ca_cert=classical["ca"],
            policy=TlsPolicy(pqc=True),
        )
    )
    with pytest.raises(ssl.SSLError):
        _handshake(server, client)


@needs_pqc
def test_default_client_is_refused_by_a_pqc_server(tmp_path):
    paths = _write_pki(tmp_path, ml_dsa=True)
    server = _server_context(paths, TlsPolicy(pqc=True))
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.minimum_version = ssl.TLSVersion.TLSv1_2
    client.load_verify_locations(str(paths["ca"]))
    client.set_groups("x25519:secp256r1")
    with pytest.raises(ssl.SSLError):
        _handshake(server, client)


# --- connection records ---------------------------------------------------------


class _FakeTls:
    """An ssl_object stand-in that reports a post-quantum session."""

    def version(self) -> str:
        return "TLSv1.3"

    def cipher(self) -> tuple[str, str, int]:
        return ("TLS_AES_256_GCM_SHA384", "TLSv1.3", 256)

    def group(self) -> str:
        return "X25519MLKEM768"

    def server_sigalg(self) -> str:
        return "mldsa65"

    def client_sigalg(self) -> str:
        return "mldsa44"

    def getpeercert(self, binary_form: bool = False) -> bytes:
        return b"cert"


class _FakeTransport:
    def get_extra_info(self, name: str) -> object:
        return {"sockname": ("10.0.0.1", 50000), "peername": ("10.0.0.2", 8443)}.get(
            name, _FakeTls() if name == "ssl_object" else None
        )


def test_socket_pair_reports_group_and_signature_schemes():
    from py20305.client.connector import socket_pair_of

    pair = socket_pair_of(_FakeTransport())
    assert (pair.tls_version, pair.tls_cipher) == ("TLSv1.3", "TLS_AES_256_GCM_SHA384")
    assert pair.tls_group == "X25519MLKEM768"
    assert (pair.tls_server_sigalg, pair.tls_client_sigalg) == ("mldsa65", "mldsa44")
