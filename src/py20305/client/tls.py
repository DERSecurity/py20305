"""TLS configuration for IEEE 2030.5 connections."""

from __future__ import annotations

import functools
import ssl
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.x509.oid import ExtensionOID

from py20305._log import get_logger
from py20305.tls_policy import ML_DSA_KEY_OIDS, TlsPolicy

logger = get_logger(__name__)

# IEEE 2030.5 §6.11 mandates ECDSA-only cipher suites. Peers that present RSA
# server certs (e.g., utility test endpoints fronted by enterprise PKI) cannot
# complete a handshake against this list alone — `additional_ciphers` lets the
# operator opt in to extra suites for those endpoints.
_IEEE_2030_5_CIPHERS = "ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-ECDSA-AES128-CCM8:@SECLEVEL=0"


@functools.cache
def _known_tls12_suites() -> frozenset[str]:
    """Every TLS 1.2 suite name this OpenSSL build offers that actually encrypts.

    Asked of OpenSSL once, then used as an allowlist, for two reasons.

    The resolved set is the only reliable way to tell a suite name from a
    group alias. OpenSSL's aliases are spelled exactly like suite names, so no
    pattern separates them -- ``RSA`` selects 13 suites, ``AES`` 50, ``PSK``
    24 -- and a denylist of "group keywords" is only ever a list of the ones
    someone thought of. Membership of this set has no such gap.

    Resolving once rather than per call also keeps validation independent of
    the ``ssl`` module at call time, which matters because callers
    legitimately patch ``ssl.SSLContext`` when testing context construction.

    Suites reporting zero key strength are excluded: ``NULL-SHA256`` is a
    genuine, singular TLS 1.2 suite name, and it encrypts nothing.
    """
    probe = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    probe.minimum_version = ssl.TLSVersion.TLSv1_2
    probe.maximum_version = ssl.TLSVersion.TLSv1_2
    probe.set_ciphers("ALL:COMPLEMENTOFALL")
    return frozenset(
        cipher["name"]
        for cipher in probe.get_ciphers()
        if cipher.get("protocol") == "TLSv1.2"
        and cipher.get("strength_bits")
        and cipher.get("alg_bits")
    )

@dataclass(frozen=True)
class TlsConfig:
    """TLS client configuration for IEEE 2030.5."""

    client_cert: Path
    client_key: Path
    ca_cert: Path
    check_hostname: bool = True
    ciphers: str = _IEEE_2030_5_CIPHERS
    additional_ciphers: tuple[str, ...] = ()
    # Send the client's cert-derived LFDI as an HTTP header on every outbound
    # request. Off by default: IEEE 2030.5 §6.11.7.2 says servers SHOULD
    # derive the LFDI from the client cert, so the header is non-spec and
    # can trip strict-validation WAFs. Enable for utility deployments
    # fronted by a TLS-terminating proxy that strips the client cert before
    # the backend sees it.
    send_lfdi_header: bool = False
    # Header name to carry the LFDI under. IEEE 2030.5 doesn't standardize
    # this -- known peer conventions vary, so the name is configurable. The
    # default ("LFDI") matches the only peer convention we have evidence for;
    # override per peer (e.g. "X-LFDI") when a peer expects a different header.
    # Only honored when send_lfdi_header is True.
    lfdi_header_name: str = "LFDI"
    # Replaces the IEEE 2030.5 defaults above for each setting it names: versions,
    # TLS 1.2 suites, TLS 1.3 suites, groups and signature schemes. None keeps them.
    # Anything beyond TLS 1.2 is outside IEEE 2030.5 §6.4; see py20305.tls_policy.
    policy: TlsPolicy | None = None


def check_policy(config: TlsConfig) -> None:
    """Refuse a policy that conflicts with ``additional_ciphers`` or with the certificate.

    ``additional_ciphers`` is deprecated in favor of ``policy.ciphers``; the two
    cannot be combined, and neither can ``additional_ciphers`` and ``policy.pqc``.

    Raises:
        ValueError: Naming the conflicting settings.
    """
    policy = config.policy
    if policy is None or policy.is_default():
        return
    where = policy.where
    if config.additional_ciphers and policy.ciphers is not None:
        raise ValueError(
            f"{where}.additional_ciphers cannot be combined with {where}.ciphers; "
            f"list every suite in {where}.ciphers"
        )
    if config.additional_ciphers and policy.pqc:
        raise ValueError(
            f"{where}.additional_ciphers adds TLS 1.2 suites, which {where}.pqc does not use; "
            "remove it"
        )
    if policy.pqc:
        policy.check_certificate(
            Path(config.client_cert).read_bytes(), source=str(config.client_cert)
        )


def build_cipher_string(config: TlsConfig) -> str:
    """Combine the baseline cipher list with any operator-supplied additions.

    Each addition must name exactly one suite, which is checked against
    OpenSSL rather than assumed. An OpenSSL cipher string is an expression
    language, so a single entry can rewrite the policy instead of adding to
    it: ``ALL`` widens it to everything, ``!aNULL`` removes what the baseline
    exists to require, and plain-looking aliases such as ``RSA`` or ``AES``
    quietly expand to dozens of suites. The result of this function goes
    straight to ``SSLContext.set_ciphers``, which accepts all of that
    silently, so nothing downstream would catch it.

    Raises:
        ValueError: If an addition does not name exactly one TLS 1.2 suite.
    """
    if not config.additional_ciphers:
        return config.ciphers

    for name in config.additional_ciphers:
        if name not in _known_tls12_suites():
            raise ValueError(
                f"additional_ciphers entries must each name exactly one TLS 1.2 "
                f"cipher suite; {name!r} is unknown to OpenSSL or selects a group, "
                f"which would widen the IEEE 2030.5 baseline rather than add to it"
            )

    extras = ":".join(config.additional_ciphers)
    return f"{config.ciphers}:{extras}"


def create_ssl_context(config: TlsConfig) -> ssl.SSLContext:
    """Create an SSL context from a TlsConfig."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = config.check_hostname
    if config.additional_ciphers:
        logger.warning(
            "TLS cipher policy relaxed beyond IEEE 2030.5 baseline; additional ciphers: %s "
            "(additional_ciphers is deprecated; list every suite in the policy's ciphers instead)",
            ", ".join(config.additional_ciphers),
        )
    ctx.set_ciphers(build_cipher_string(config))
    if config.policy is not None and not config.policy.is_default():
        check_policy(config)
        config.policy.apply(ctx)
    ctx.load_cert_chain(str(config.client_cert), str(config.client_key))
    ctx.load_verify_locations(str(config.ca_cert))
    ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return ctx


class CertChainError(ssl.SSLCertVerificationError):
    """IEEE 2030.5 certificate chain validation failure.

    Raised when the peer's certificate chain violates IEEE 2030.5
    Section 6.11.3 requirements that OpenSSL does not enforce natively.
    """


#: Smallest public key accepted anywhere in the server's chain, by key type, in
#: bits. ``@SECLEVEL=0``, which the mandatory AES-128-CCM-8 suite needs, removes
#: OpenSSL's own key-size and signature checks from chain verification as well as
#: from suite selection. These put back what security level 2 enforces (112-bit
#: security, NIST SP 800-57 Part 1 Rev. 5, Table 2) after the handshake.
_MIN_KEY_BITS = {"ec": 224, "rsa": 2048, "dsa": 2048}
#: Hashes a certificate in the chain may be signed with. SHA-1 falls below 112-bit
#: collision resistance; SHA-224 and SHA3-224 sit exactly at it, with no margin,
#: and are refused as well, which is stricter than security level 2. A signature
#: needs SHA-256, SHA3-256 or longer.
_ACCEPTED_SIGNATURE_HASHES = frozenset(
    {"sha256", "sha384", "sha512", "sha3-256", "sha3-384", "sha3-512"}
)


def _is_self_signed(cert: x509.Certificate) -> bool:
    """Whether ``cert`` names itself as issuer and its own key verifies its signature.

    The signature is checked by hand rather than with
    ``Certificate.verify_directly_issued_by``, which refuses SHA-1: an old root
    self-signed with SHA-1 is exactly the case this has to recognize.
    """
    from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
    from cryptography.hazmat.primitives.asymmetric import dsa, ec, padding, rsa

    if cert.subject != cert.issuer:
        return False
    try:
        key = cert.public_key()
        algorithm = cert.signature_hash_algorithm
        if algorithm is None:
            return False
        if isinstance(key, ec.EllipticCurvePublicKey):
            key.verify(cert.signature, cert.tbs_certificate_bytes, ec.ECDSA(algorithm))
        elif isinstance(key, rsa.RSAPublicKey):
            params = cert.signature_algorithm_parameters
            pad = params if isinstance(params, padding.PSS) else padding.PKCS1v15()
            key.verify(cert.signature, cert.tbs_certificate_bytes, pad, algorithm)
        elif isinstance(key, dsa.DSAPublicKey):
            key.verify(cert.signature, cert.tbs_certificate_bytes, algorithm)
        else:
            return False
    except (InvalidSignature, UnsupportedAlgorithm, ValueError, TypeError):
        return False
    return True


def _key_algorithm_oid(cert: x509.Certificate) -> str | None:
    """Return the dotted OID of the certificate's public key algorithm, or None.

    ``Certificate.public_key_algorithm_oid`` needs cryptography 43 or later.
    """
    algorithm = getattr(cert, "public_key_algorithm_oid", None)
    return algorithm.dotted_string if algorithm is not None else None


def weak_certificate_reason(chain_der: list[bytes]) -> str | None:
    """Why a certificate chain falls below a 112-bit security floor, or None.

    Checks every certificate's public key size and the hash it is signed with.
    The root's key is included: a weak trust anchor weakens everything under it.
    Ed25519, Ed448 and ML-DSA keys meet the floor by construction, and so do
    ML-DSA signatures. ML-DSA-44, the smallest parameter set, is NIST security
    category 2 (FIPS 204). ML-DSA is recognized by its OID because older
    cryptography releases cannot load its keys.

    A self-signed root's own signature hash is not checked, as security level 2
    does not check it: a trust anchor is trusted because it is in the trust
    store, and its self-signature carries no weight. The exemption covers only
    the last certificate and only when its own key verifies it, so a trust
    anchor that is not self-signed (an intermediate trusted directly) is still
    held to the hash floor.

    A certificate that cannot be parsed, or whose key or signature algorithm is
    not recognized, is reported as a reason: the floor fails closed.

    Args:
        chain_der: DER-encoded certificates, leaf first.
    """
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives.asymmetric import dsa, ec, ed448, ed25519, rsa

    for index, der in enumerate(chain_der):
        try:
            cert = x509.load_der_x509_certificate(der)
        except ValueError as exc:
            return f"certificate {index} in the chain cannot be parsed: {exc}"
        subject = cert.subject.rfc4514_string() or "(no subject)"
        if _key_algorithm_oid(cert) not in ML_DSA_KEY_OIDS:
            try:
                key = cert.public_key()
            except (ValueError, UnsupportedAlgorithm) as exc:
                return f"{subject}: public key cannot be read: {exc}"
            if isinstance(key, ed25519.Ed25519PublicKey | ed448.Ed448PublicKey):
                continue
            if isinstance(key, ec.EllipticCurvePublicKey):
                kind, bits = "ec", key.curve.key_size
            elif isinstance(key, rsa.RSAPublicKey):
                kind, bits = "rsa", key.key_size
            elif isinstance(key, dsa.DSAPublicKey):
                kind, bits = "dsa", key.key_size
            else:
                return f"{subject}: unsupported key type"
            if bits < _MIN_KEY_BITS[kind]:
                return f"{subject}: {kind.upper()} key of {bits} bits"
        if cert.signature_algorithm_oid.dotted_string in ML_DSA_KEY_OIDS:
            continue
        try:
            algorithm = cert.signature_hash_algorithm
        except UnsupportedAlgorithm:
            oid = cert.signature_algorithm_oid.dotted_string
            return f"{subject}: signature algorithm {oid} is not recognized"
        if algorithm is None or algorithm.name in _ACCEPTED_SIGNATURE_HASHES:
            continue
        if index == len(chain_der) - 1 and _is_self_signed(cert):
            continue
        return f"{subject}: signed with {algorithm.name}"
    return None


def verify_certificate_strength(chain_der: list[bytes]) -> None:
    """Refuse a chain below the 112-bit floor.

    Raises:
        CertChainError: If a certificate in the chain has a key or signature
            hash weaker than 112-bit security.
    """
    reason = weak_certificate_reason(chain_der)
    if reason is not None:
        raise CertChainError(f"certificate below the 112-bit security floor: {reason}")


def verify_ieee2030_5_chain(chain_der: list[bytes]) -> None:
    """Validate a verified cert chain against IEEE 2030.5 PKI requirements.

    Every certificate, the leaf and the root included, is first held to the
    112-bit floor of :func:`verify_certificate_strength`. Then the intermediate
    CA certificates (all except leaf and root) are checked for extensions that
    IEEE 2030.5 and RFC 5280 prohibit or constrain:

    - Extended Key Usage MUST NOT be marked critical on CA certs
      (IEEE 2030.5 Section 6.11.3)
    - Name Constraints MUST be critical if present (RFC 5280 Section 4.2.1.10)
    - Policy Constraints MUST NOT be present (IEEE 2030.5 Section 6.11.3)

    Args:
        chain_der: List of DER-encoded certificates from get_verified_chain(),
            ordered leaf-first (index 0 = leaf, last = root).

    Raises:
        CertChainError: If any CA cert violates IEEE 2030.5 requirements.
    """
    verify_certificate_strength(chain_der)
    if len(chain_der) < 2:
        return

    # Check CA certs (skip leaf at [0], skip root at [-1])
    ca_certs = chain_der[1:-1] if len(chain_der) > 2 else []

    for der_bytes in ca_certs:
        cert = x509.load_der_x509_certificate(der_bytes)
        cn = _cert_cn(cert)

        for ext in cert.extensions:
            # EKU on CA certs must not be critical
            if ext.oid == ExtensionOID.EXTENDED_KEY_USAGE and ext.critical:
                raise CertChainError(f"CA cert '{cn}' has critical ExtendedKeyUsage")

            # NameConstraints must be critical if present (RFC 5280)
            if ext.oid == ExtensionOID.NAME_CONSTRAINTS and not ext.critical:
                raise CertChainError(f"CA cert '{cn}' has non-critical NameConstraints")

            # PolicyConstraints forbidden in IEEE 2030.5 manufacturing PKI
            if ext.oid == ExtensionOID.POLICY_CONSTRAINTS:
                raise CertChainError(f"CA cert '{cn}' has PolicyConstraints (forbidden)")


def _cert_cn(cert: x509.Certificate) -> str:
    """Extract the Common Name from a certificate, or '(unknown)' if absent."""
    attrs = cert.subject.get_attributes_for_oid(x509.oid.NameOID.COMMON_NAME)
    return str(attrs[0].value) if attrs else "(unknown)"
