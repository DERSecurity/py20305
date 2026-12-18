"""The 112-bit floor on the server's certificate chain.

The mandatory AES-128-CCM-8 suite needs OpenSSL's security level 0, which also
switches off OpenSSL's key-size and signature checks during chain verification.
The client puts back what security level 2 would enforce after the handshake:
every certificate in the server's chain, the root included, must have at least
a 2048-bit RSA or DSA key or a 224-bit EC key, and be signed with SHA-256 or
stronger. These tests pin the floor itself, where the connector applies it, and
that a real handshake OpenSSL accepts at level 0 is still refused.
"""

from __future__ import annotations

import datetime
import ssl
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import aiohttp
import pytest
from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
from cryptography.x509.oid import NameOID

from py20305.client.connector import Ieee2030TCPConnector
from py20305.client.tls import (
    CertChainError,
    TlsConfig,
    create_ssl_context,
    verify_certificate_strength,
    verify_ieee2030_5_chain,
    weak_certificate_reason,
)

_NOW = datetime.datetime.now(datetime.UTC)

#: A self-signed P-256 certificate signed with ECDSA and SHA-1, made with
#: LibreSSL: the ``cryptography`` package refuses to sign with SHA-1.
_SHA1_CERT = """-----BEGIN CERTIFICATE-----
MIIBCzCBswIJANe+4NIM9pcNMAkGByqGSM49BAEwDzENMAsGA1UEAwwEc2hhMTAe
Fw0yNjEyMDMwMzM5MTJaFw0zNjExMzAwMzM5MTJaMA8xDTALBgNVBAMMBHNoYTEw
WTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAARb59b5yHXJwrNXueWoL0ILxiu9lTDC
BXJ2oWxCxUlirgOehDyZLyHjMcVFp+u1B6Cdp+Jf+g7oJpbNnLNp3vxBMAkGByqG
SM49BAEDSAAwRQIgfezMr6dRrCp9qm8tLd8cz0aLs/U3URCvT3eEIGVhMuECIQCA
ELzv3DqpvUYnualto9u9SAM9CkUXfx4E4otDa/VbqA==
-----END CERTIFICATE-----
"""


def _cert(
    name: str,
    key: Any,
    issuer: tuple[x509.Name, Any] | None = None,
    *,
    ca: bool = False,
    algorithm: hashes.HashAlgorithm | None = None,
) -> x509.Certificate:
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    issuer_name, issuer_key = issuer or (subject, key)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(_NOW - datetime.timedelta(days=1))
        .not_valid_after(_NOW + datetime.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
    )
    if not ca:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False
        )
    if isinstance(issuer_key, ed25519.Ed25519PrivateKey):
        return builder.sign(issuer_key, None)
    return builder.sign(issuer_key, algorithm or hashes.SHA256())


def _der(cert: x509.Certificate) -> bytes:
    return cert.public_bytes(serialization.Encoding.DER)


def _chain(
    leaf_key: Any, algorithm: hashes.HashAlgorithm | None = None, ca_key: Any = None
) -> list[bytes]:
    """A leaf and the CA that signed it, as DER, leaf first."""
    ca_key = ca_key or ec.generate_private_key(ec.SECP256R1())
    ca = _cert("ca", ca_key, ca=True)
    return [_der(_cert("leaf", leaf_key, (ca.subject, ca_key), algorithm=algorithm)), _der(ca)]


# -- the floor ---------------------------------------------------------------------


def test_a_p256_sha256_chain_passes() -> None:
    chain = _chain(ec.generate_private_key(ec.SECP256R1()))
    assert weak_certificate_reason(chain) is None
    verify_certificate_strength(chain)
    verify_ieee2030_5_chain(chain)


def test_an_ed25519_certificate_passes() -> None:
    key = ed25519.Ed25519PrivateKey.generate()
    assert weak_certificate_reason([_der(_cert("ed", key))]) is None


@pytest.mark.parametrize(
    ("key", "algorithm", "reason"),
    [
        (ec.generate_private_key(ec.SECP192R1()), None, "EC key of 192 bits"),
        (rsa.generate_private_key(65537, 1024), None, "RSA key of 1024 bits"),
        (ec.generate_private_key(ec.SECP256R1()), hashes.SHA224(), "signed with sha224"),
    ],
)
def test_a_weak_leaf_is_named(key: Any, algorithm: Any, reason: str) -> None:
    found = weak_certificate_reason(_chain(key, algorithm))
    assert found is not None and reason in found
    with pytest.raises(CertChainError, match="112-bit"):
        verify_ieee2030_5_chain(_chain(key, algorithm))


def test_a_weak_root_is_refused() -> None:
    """A weak trust anchor weakens every certificate under it."""
    chain = _chain(
        ec.generate_private_key(ec.SECP256R1()), ca_key=rsa.generate_private_key(65537, 1024)
    )
    found = weak_certificate_reason(chain)
    assert found is not None and found.startswith("CN=ca") and "RSA key of 1024 bits" in found


@pytest.mark.parametrize(
    ("key", "accepted"),
    [
        (rsa.generate_private_key(65537, 2048), True),
        (rsa.generate_private_key(65537, 2047), False),
        (ec.generate_private_key(ec.SECP224R1()), True),
        (ec.generate_private_key(ec.SECP192R1()), False),
    ],
)
def test_the_key_size_boundaries(key: Any, accepted: bool) -> None:
    assert (weak_certificate_reason(_chain(key)) is None) is accepted


def test_a_sha1_signature_is_refused() -> None:
    found = weak_certificate_reason([ssl.PEM_cert_to_DER_cert(_SHA1_CERT)])
    assert found is not None and "signed with sha1" in found


def test_a_single_weak_certificate_is_refused_by_the_profile_audit() -> None:
    """The profile audit skips a one-certificate chain; the floor does not."""
    with pytest.raises(CertChainError, match="RSA key of 1024 bits"):
        verify_ieee2030_5_chain(_chain(rsa.generate_private_key(65537, 1024))[:1])


# -- where the connector applies it ----------------------------------------------------


def _transport(ssl_obj: object) -> MagicMock:
    transport = MagicMock()
    transport.get_extra_info.return_value = ssl_obj
    return transport


class _OldSslObject:
    """An SSL object from an interpreter without ``get_verified_chain``."""

    def __init__(self, leaf: bytes | None) -> None:
        self._leaf = leaf

    def getpeercert(self, binary_form: bool = False) -> bytes | None:
        assert binary_form
        return self._leaf


def test_the_connector_refuses_a_weak_verified_chain() -> None:
    weak = MagicMock()
    weak.get_verified_chain.return_value = _chain(rsa.generate_private_key(65537, 1024))
    with pytest.raises(CertChainError, match="RSA key of 1024 bits"):
        Ieee2030TCPConnector._audit_peer_chain(_transport(weak))


def test_without_the_verified_chain_the_leaf_is_checked() -> None:
    strong = _chain(ec.generate_private_key(ec.SECP256R1()))[0]
    weak = _chain(rsa.generate_private_key(65537, 1024))[0]
    Ieee2030TCPConnector._audit_peer_chain(_transport(_OldSslObject(strong)))
    with pytest.raises(CertChainError, match="RSA key of 1024 bits"):
        Ieee2030TCPConnector._audit_peer_chain(_transport(_OldSslObject(weak)))


def test_an_empty_verified_chain_falls_back_to_the_leaf() -> None:
    weak = _chain(rsa.generate_private_key(65537, 1024))[0]

    class _Empty(_OldSslObject):
        def get_verified_chain(self) -> list[bytes]:
            return []

    with pytest.raises(CertChainError, match="RSA key of 1024 bits"):
        Ieee2030TCPConnector._audit_peer_chain(_transport(_Empty(weak)))


def test_a_server_whose_certificate_cannot_be_read_is_refused() -> None:
    """The floor fails closed."""
    with pytest.raises(CertChainError, match="could not be read"):
        Ieee2030TCPConnector._audit_peer_chain(_transport(_OldSslObject(None)))
    with pytest.raises(CertChainError, match="could not be read"):
        Ieee2030TCPConnector._audit_peer_chain(_transport(MagicMock(spec=[])))


# -- a real handshake at security level 0 -------------------------------------------------


def _write(directory: Path, name: str, key: Any, cert: x509.Certificate) -> None:
    (directory / f"{name}.key").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    (directory / f"{name}.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))


@pytest.fixture(scope="module")
def pki(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A strong CA, a client, and three servers: strong, weak leaf, weak CA.

    Every server key is P-256, so each negotiates the ECDSA suites the client
    offers. What is weak is the signature on the leaf, or the CA above it.
    """
    directory = tmp_path_factory.mktemp("strength-floor")
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = _cert("ca", ca_key, ca=True)
    _write(directory, "ca", ca_key, ca)
    client_key = ec.generate_private_key(ec.SECP256R1())
    _write(directory, "client", client_key, _cert("client", client_key, (ca.subject, ca_key)))
    strong_key = ec.generate_private_key(ec.SECP256R1())
    _write(directory, "strong", strong_key, _cert("strong", strong_key, (ca.subject, ca_key)))
    sha224_key = ec.generate_private_key(ec.SECP256R1())
    _write(
        directory,
        "weak-leaf",
        sha224_key,
        _cert("weak-leaf", sha224_key, (ca.subject, ca_key), algorithm=hashes.SHA224()),
    )
    weak_ca_key = rsa.generate_private_key(65537, 1024)
    weak_ca = _cert("weak-ca", weak_ca_key, ca=True)
    (directory / "weak-ca.pem").write_bytes(weak_ca.public_bytes(serialization.Encoding.PEM))
    under_key = ec.generate_private_key(ec.SECP256R1())
    _write(
        directory,
        "under-weak-ca",
        under_key,
        _cert("under", under_key, (weak_ca.subject, weak_ca_key)),
    )
    return directory


async def _serve(pki: Path, server: str) -> tuple[web.AppRunner, int]:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    ctx.set_ciphers("ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-ECDSA-AES128-CCM8:@SECLEVEL=0")
    ctx.load_cert_chain(str(pki / f"{server}.pem"), str(pki / f"{server}.key"))
    ctx.load_verify_locations(str(pki / "ca.pem"))
    ctx.verify_mode = ssl.CERT_REQUIRED

    async def hello(_: web.Request) -> web.Response:
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/", hello)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=ctx)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    return runner, port


def _client_context(pki: Path, server_ca: str) -> ssl.SSLContext:
    return create_ssl_context(
        TlsConfig(
            client_cert=pki / "client.pem",
            client_key=pki / "client.key",
            ca_cert=pki / f"{server_ca}.pem",
            check_hostname=False,
        )
    )


async def _get(pki: Path, server: str, server_ca: str, *, audited: bool) -> str:
    runner, port = await _serve(pki, server)
    connector = Ieee2030TCPConnector() if audited else aiohttp.TCPConnector()
    try:
        async with (
            aiohttp.ClientSession(connector=connector) as session,
            session.get(f"https://127.0.0.1:{port}/", ssl=_client_context(pki, server_ca)) as resp,
        ):
            return await resp.text()
    finally:
        await runner.cleanup()


async def test_a_strong_server_is_served(pki: Path) -> None:
    assert await _get(pki, "strong", "ca", audited=True) == "ok"


async def test_a_weak_leaf_is_refused_where_openssl_accepts_it(pki: Path) -> None:
    """At security level 0 OpenSSL completes the handshake; the connector does not."""
    assert await _get(pki, "weak-leaf", "ca", audited=False) == "ok"
    with pytest.raises((CertChainError, aiohttp.ClientOSError), match="signed with sha224"):
        await _get(pki, "weak-leaf", "ca", audited=True)


@pytest.mark.skipif(
    sys.version_info < (3, 13), reason="the verified chain needs Python 3.13 or later"
)
async def test_a_weak_ca_is_refused_where_openssl_accepts_it(pki: Path) -> None:
    assert await _get(pki, "under-weak-ca", "weak-ca", audited=False) == "ok"
    with pytest.raises((CertChainError, aiohttp.ClientOSError), match="RSA key of 1024 bits"):
        await _get(pki, "under-weak-ca", "weak-ca", audited=True)
