"""The 112-bit floor on the server's certificate chain.

The mandatory AES-128-CCM-8 suite needs OpenSSL's security level 0, which also
switches off OpenSSL's key-size and signature checks during chain verification.
The client puts back what security level 2 would enforce after the handshake:
every certificate in the server's chain, the root included, must have at least
a 2048-bit RSA or DSA key, a 224-bit EC key, or an EdDSA or ML-DSA key, and be
signed with SHA-256, SHA3-256 or stronger, or with ML-DSA. As at level 2, a
self-signed root's own signature hash is exempt. These tests pin the floor
itself, where the connector applies it, and that a real handshake OpenSSL accepts
at level 0 is still refused.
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

try:
    from cryptography.hazmat.primitives.asymmetric import mldsa
except ImportError:  # cryptography without ML-DSA
    mldsa = None  # type: ignore[assignment]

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
    if isinstance(issuer_key, ed25519.Ed25519PrivateKey) or _is_ml_dsa(issuer_key):
        return builder.sign(issuer_key, None)
    return builder.sign(issuer_key, algorithm or hashes.SHA256())


def _is_ml_dsa(key: Any) -> bool:
    return mldsa is not None and isinstance(
        key, mldsa.MLDSA44PrivateKey | mldsa.MLDSA65PrivateKey | mldsa.MLDSA87PrivateKey
    )


needs_ml_dsa = pytest.mark.skipif(mldsa is None, reason="needs cryptography with ML-DSA")


def _der(cert: x509.Certificate) -> bytes:
    return cert.public_bytes(serialization.Encoding.DER)


def _chain(
    leaf_key: Any, algorithm: hashes.HashAlgorithm | None = None, ca_key: Any = None
) -> list[bytes]:
    """A leaf and the CA that signed it, as DER, leaf first."""
    ca_key = ca_key or ec.generate_private_key(ec.SECP256R1())
    ca = _cert("ca", ca_key, ca=True)
    return [_der(_cert("leaf", leaf_key, (ca.subject, ca_key), algorithm=algorithm)), _der(ca)]


#: AlgorithmIdentifier DER for ECDSA with SHA-256 and with SHA-1 (RFC 5758, RFC 3279).
_ECDSA_SHA256 = bytes.fromhex("300a06082a8648ce3d040302")
_ECDSA_SHA1 = bytes.fromhex("300906072a8648ce3d0401")


def _tlv(tag: int, content: bytes) -> bytes:
    length = len(content)
    if length < 0x80:
        return bytes([tag, length]) + content
    octets = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(octets)]) + octets + content


def _resign_with_sha1(cert: x509.Certificate, issuer_key: ec.EllipticCurvePrivateKey) -> bytes:
    """``cert`` (ECDSA with SHA-256) signed again by ``issuer_key`` with SHA-1, as DER.

    ``cryptography`` refuses to build a certificate signed with SHA-1, but signs
    raw data with it, so the algorithm identifier is swapped in the to-be-signed
    part and the signature made by hand.
    """
    tbs = cert.tbs_certificate_bytes
    header = 2 if tbs[1] < 0x80 else 2 + (tbs[1] & 0x7F)
    content = tbs[header:]
    assert content.count(_ECDSA_SHA256) == 1
    tbs = _tlv(0x30, content.replace(_ECDSA_SHA256, _ECDSA_SHA1))
    signature = issuer_key.sign(tbs, ec.ECDSA(hashes.SHA1()))
    return _tlv(0x30, tbs + _ECDSA_SHA1 + _tlv(0x03, b"\x00" + signature))


# -- the floor ---------------------------------------------------------------------


def test_a_p256_sha256_chain_passes() -> None:
    chain = _chain(ec.generate_private_key(ec.SECP256R1()))
    assert weak_certificate_reason(chain) is None
    verify_certificate_strength(chain)
    verify_ieee2030_5_chain(chain)


def test_an_ed25519_certificate_passes() -> None:
    key = ed25519.Ed25519PrivateKey.generate()
    assert weak_certificate_reason([_der(_cert("ed", key))]) is None


@needs_ml_dsa
@pytest.mark.parametrize(
    "leaf_class", ["MLDSA44PrivateKey", "MLDSA65PrivateKey", "MLDSA87PrivateKey"]
)
def test_an_ml_dsa_chain_passes(leaf_class: str) -> None:
    chain = _chain(getattr(mldsa, leaf_class).generate(), ca_key=mldsa.MLDSA65PrivateKey.generate())
    assert weak_certificate_reason(chain) is None
    verify_ieee2030_5_chain(chain)


@needs_ml_dsa
def test_an_ml_dsa_leaf_under_an_ecdsa_ca_passes() -> None:
    chain = _chain(mldsa.MLDSA65PrivateKey.generate())
    assert weak_certificate_reason(chain) is None


@needs_ml_dsa
def test_a_weak_ca_above_an_ml_dsa_leaf_is_refused() -> None:
    chain = _chain(mldsa.MLDSA65PrivateKey.generate(), ca_key=rsa.generate_private_key(65537, 1024))
    found = weak_certificate_reason(chain)
    assert found is not None and found.startswith("CN=ca") and "RSA key of 1024 bits" in found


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
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = _cert("ca", ca_key, ca=True)
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    leaf = _resign_with_sha1(_cert("leaf", leaf_key, (ca.subject, ca_key)), ca_key)
    assert x509.load_der_x509_certificate(leaf).signature_hash_algorithm.name == "sha1"
    found = weak_certificate_reason([leaf, _der(ca)])
    assert found is not None and found.startswith("CN=leaf") and "signed with sha1" in found


def test_a_root_self_signed_with_sha1_is_accepted() -> None:
    """Security level 2 does not check a trust anchor's own signature, and neither does the floor.

    The anchor is trusted because it is in the trust store; its self-signature
    adds nothing. Its key is still held to the floor.
    """
    assert weak_certificate_reason([ssl.PEM_cert_to_DER_cert(_SHA1_CERT)]) is None
    root_key = ec.generate_private_key(ec.SECP256R1())
    root = _resign_with_sha1(_cert("root", root_key, ca=True), root_key)
    root_cert = x509.load_der_x509_certificate(root)
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    leaf = _der(_cert("leaf", leaf_key, (root_cert.subject, root_key)))
    assert weak_certificate_reason([leaf, root]) is None
    verify_ieee2030_5_chain([leaf, root])


def test_a_sha1_self_signed_certificate_above_the_root_is_refused() -> None:
    """Only the last certificate, the trust anchor, is exempt."""
    sha1 = ssl.PEM_cert_to_DER_cert(_SHA1_CERT)
    strong = _der(_cert("strong", ec.generate_private_key(ec.SECP256R1()), ca=True))
    found = weak_certificate_reason([sha1, strong])
    assert found is not None and "signed with sha1" in found


def test_a_root_that_only_claims_to_be_self_signed_is_held_to_the_floor() -> None:
    """Subject equal to issuer is not enough: the root's own key must verify it."""
    impostor_key = ec.generate_private_key(ec.SECP256R1())
    template = _cert("root", ec.generate_private_key(ec.SECP256R1()), ca=True)
    root = _resign_with_sha1(template, impostor_key)
    found = weak_certificate_reason([root])
    assert found is not None and "signed with sha1" in found


@pytest.mark.parametrize(
    ("algorithm", "accepted"),
    [
        (hashes.SHA3_256(), True),
        (hashes.SHA3_384(), True),
        (hashes.SHA3_512(), True),
        (hashes.SHA3_224(), False),
    ],
)
def test_sha3_signatures_meet_the_floor_from_256_bits(
    algorithm: hashes.HashAlgorithm, accepted: bool
) -> None:
    found = weak_certificate_reason(_chain(ec.generate_private_key(ec.SECP256R1()), algorithm))
    assert (found is None) is accepted
    if not accepted:
        assert found is not None and "signed with sha3-224" in found


def test_a_certificate_that_cannot_be_parsed_is_a_chain_error() -> None:
    strong = _chain(ec.generate_private_key(ec.SECP256R1()))
    with pytest.raises(CertChainError, match="certificate 1 in the chain cannot be parsed"):
        verify_ieee2030_5_chain([strong[0], b"not a certificate", strong[1]])


def test_an_unrecognized_signature_algorithm_is_a_chain_error() -> None:
    """sha512-256WithRSAEncryption (RFC 8017) parses, but ``cryptography`` has no hash for it."""
    sha256_with_rsa = bytes.fromhex("06092a864886f70d01010b")
    sha512_256_with_rsa = bytes.fromhex("06092a864886f70d010110")
    key = rsa.generate_private_key(65537, 2048)
    der = _der(_cert("odd", key))
    assert der.count(sha256_with_rsa) == 2
    with pytest.raises(CertChainError, match="1.2.840.113549.1.1.16 is not recognized"):
        verify_certificate_strength([der.replace(sha256_with_rsa, sha512_256_with_rsa)])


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


@needs_ml_dsa
def test_the_connector_accepts_an_ml_dsa_verified_chain() -> None:
    strong = MagicMock()
    strong.get_verified_chain.return_value = _chain(
        mldsa.MLDSA65PrivateKey.generate(), ca_key=mldsa.MLDSA65PrivateKey.generate()
    )
    Ieee2030TCPConnector._audit_peer_chain(_transport(strong))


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
    with pytest.raises(CertChainError, match="cannot be parsed"):
        Ieee2030TCPConnector._audit_peer_chain(_transport(_OldSslObject(b"not a certificate")))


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
    """A strong CA, a client, and four servers: strong, weak leaf, weak CA, and one
    under a root self-signed with SHA-1.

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
    sha1_root_key = ec.generate_private_key(ec.SECP256R1())
    sha1_root = _resign_with_sha1(_cert("sha1-root", sha1_root_key, ca=True), sha1_root_key)
    (directory / "sha1-root.pem").write_text(ssl.DER_cert_to_PEM_cert(sha1_root))
    anchored_key = ec.generate_private_key(ec.SECP256R1())
    _write(
        directory,
        "under-sha1-root",
        anchored_key,
        _cert(
            "anchored",
            anchored_key,
            (x509.load_der_x509_certificate(sha1_root).subject, sha1_root_key),
        ),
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


def _level_2_context(pki: Path, server_ca: str) -> ssl.SSLContext:
    """A client context at OpenSSL's security level 2, the reference for the floor."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    ctx.set_ciphers("ECDHE-ECDSA-AES256-GCM-SHA384:@SECLEVEL=2")
    ctx.check_hostname = False
    ctx.load_cert_chain(str(pki / "client.pem"), str(pki / "client.key"))
    ctx.load_verify_locations(str(pki / f"{server_ca}.pem"))
    return ctx


async def _get(
    pki: Path,
    server: str,
    server_ca: str,
    *,
    audited: bool,
    ctx: ssl.SSLContext | None = None,
) -> str:
    runner, port = await _serve(pki, server)
    connector = Ieee2030TCPConnector() if audited else aiohttp.TCPConnector()
    ctx = ctx or _client_context(pki, server_ca)
    try:
        async with (
            aiohttp.ClientSession(connector=connector) as session,
            session.get(f"https://127.0.0.1:{port}/", ssl=ctx) as resp,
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


async def test_a_root_self_signed_with_sha1_is_served_as_at_level_2(pki: Path) -> None:
    """Level 2 accepts a trust anchor self-signed with SHA-1, and so does the connector.

    On Python 3.13 and later the root is in the verified chain the connector
    audits; on earlier interpreters only the server's own certificate is.
    """
    level_2 = _level_2_context(pki, "sha1-root")
    assert await _get(pki, "under-sha1-root", "sha1-root", audited=False, ctx=level_2) == "ok"
    assert await _get(pki, "under-sha1-root", "sha1-root", audited=True) == "ok"
