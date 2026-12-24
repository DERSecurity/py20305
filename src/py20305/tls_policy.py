"""A TLS policy that replaces the default protocol versions, suites, groups and signatures.

IEEE 2030.5 fixes the transport at TLS 1.2 with ``TLS_ECDHE_ECDSA_WITH_AES_128_CCM_8``
on secp256r1 (IEEE 2030.5-2023 §6.4 and §6.7; the 2018 edition says the same). A
:class:`TlsPolicy` lets an operator choose something else for a peer that agrees to it:
each list it gives replaces the default list for that setting completely, so the
connection offers exactly what the policy names and nothing more.

``pqc=True`` restricts a connection to post-quantum cryptography: TLS 1.3 only, ML-KEM
key exchange (FIPS 203) and ML-DSA signatures (FIPS 204), with an ML-DSA certificate. A
connection made this way is outside IEEE 2030.5, which allows TLS 1.2 only; use it only
between peers that both support it.

Applying a policy needs ``SSLContext.set_ciphersuites``, ``set_groups`` and the sigalg
setters, which Python 3.15 added, and ML-KEM and ML-DSA need OpenSSL 3.5. On a platform
without them a policy that needs them is refused: a setting is never dropped silently.
This module needs only the standard library and ``cryptography``.
"""

from __future__ import annotations

import functools
import re
import ssl
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields
from typing import Any

from cryptography import x509

#: ML-KEM key exchange offered under ``pqc`` when no ``groups`` are given. Each is a
#: hybrid with a classical group, so the key stays protected if either part is broken.
PQC_DEFAULT_GROUPS: tuple[str, ...] = ("X25519MLKEM768", "SecP256r1MLKEM768", "SecP384r1MLKEM1024")

#: Every ML-KEM group ``pqc`` accepts: the hybrids and pure ML-KEM.
ML_KEM_GROUPS: frozenset[str] = frozenset(
    PQC_DEFAULT_GROUPS + ("MLKEM512", "MLKEM768", "MLKEM1024")
)

#: ML-DSA signature schemes, strongest first. ``pqc`` accepts only these.
ML_DSA_SIGALGS: tuple[str, ...] = ("mldsa87", "mldsa65", "mldsa44")

#: TLS 1.3 suite used under ``pqc`` when no ``ciphersuites`` are given: AES-256 keeps a
#: 128-bit margin against a quantum key search.
PQC_DEFAULT_CIPHERSUITES: tuple[str, ...] = ("TLS_AES_256_GCM_SHA384",)

#: Subject public key algorithm OIDs of ML-DSA certificates (FIPS 204, RFC 9881).
ML_DSA_KEY_OIDS: Mapping[str, str] = {
    "2.16.840.1.101.3.4.3.17": "ML-DSA-44",
    "2.16.840.1.101.3.4.3.18": "ML-DSA-65",
    "2.16.840.1.101.3.4.3.19": "ML-DSA-87",
}

_VERSIONS: Mapping[str, ssl.TLSVersion] = {
    "1.2": ssl.TLSVersion.TLSv1_2,
    "1.3": ssl.TLSVersion.TLSv1_3,
}

_LIST_FIELDS = ("ciphers", "ciphersuites", "groups", "sigalgs")

#: The fields that need Python 3.15's context methods.
_NEEDS_315 = ("ciphersuites", "groups", "sigalgs")

#: The pattern each name in ``ciphersuites``, ``groups`` and ``sigalgs`` must match.
#: OpenSSL's list operators ('?', '*', '/', '+', ':', and '-' first) do not match.
#: ``ciphers`` is checked against :func:`known_tls12_suites` instead.
_NAME_PATTERNS: Mapping[str, re.Pattern[str]] = {
    "ciphersuites": re.compile(r"^TLS_[A-Z0-9_]+$"),
    "groups": re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$"),
    "sigalgs": re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$"),
}

#: Keywords OpenSSL expands into a list of names. A policy names each entry.
_LIST_KEYWORDS = frozenset({"ALL", "DEFAULT"})


def has_policy_api() -> bool:
    """Return True when ``ssl.SSLContext`` can set TLS 1.3 suites, groups and sigalgs (3.15+)."""
    return all(
        hasattr(ssl.SSLContext, name)
        for name in ("set_ciphersuites", "set_groups", "set_client_sigalgs", "set_server_sigalgs")
    )


@functools.cache
def known_tls12_suites() -> frozenset[str]:
    """Return every TLS 1.2 suite name this OpenSSL build offers that encrypts.

    Used as an allowlist because OpenSSL's group aliases (``RSA``, ``AES``) are spelled
    like suite names, so only membership in the resolved set tells them apart. Suites
    with zero key strength, such as ``NULL-SHA256``, are left out: they encrypt nothing.
    """
    probe = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    probe.minimum_version = ssl.TLSVersion.TLSv1_2
    probe.maximum_version = ssl.TLSVersion.TLSv1_2
    probe.set_ciphers("ALL:COMPLEMENTOFALL:@SECLEVEL=0")
    return frozenset(
        cipher["name"]
        for cipher in probe.get_ciphers()
        if cipher.get("protocol") == "TLSv1.2"
        and cipher.get("strength_bits")
        and cipher.get("alg_bits")
    )


def _names(value: Any, field: str, where: str) -> tuple[str, ...]:
    """Return a list setting as a tuple of names. Accepts a list or ``a:b`` / ``a,b`` text."""
    if isinstance(value, str):
        parts = [part.strip() for part in value.replace(",", ":").split(":")]
    elif isinstance(value, Iterable):
        parts = []
        for part in value:
            if not isinstance(part, str):
                raise ValueError(f"{where}.{field} lists names as text; got {part!r}")
            parts.append(part.strip())
    else:
        raise ValueError(f"{where}.{field} is a list of names; got {value!r}")
    if not parts or any(not part for part in parts):
        raise ValueError(
            f"{where}.{field} needs at least one name; leave it out to keep the default"
        )
    return tuple(parts)


@dataclass(frozen=True)
class TlsPolicy:
    """The TLS settings that replace a connection's defaults. A field left as None keeps them.

    ``where`` names the configuration section in error messages, such as ``tls``.
    """

    min_version: str | None = None
    max_version: str | None = None
    ciphers: tuple[str, ...] | None = None
    ciphersuites: tuple[str, ...] | None = None
    groups: tuple[str, ...] | None = None
    sigalgs: tuple[str, ...] | None = None
    pqc: bool = False
    where: str = "tls"

    def __post_init__(self) -> None:
        where = self.where
        for name in _LIST_FIELDS:
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _names(value, name, where))
        for name in ("min_version", "max_version"):
            value = getattr(self, name)
            if value is not None and value not in _VERSIONS:
                raise ValueError(f'{where}.{name} is "1.2" or "1.3"; got {value!r}')
        if not isinstance(self.pqc, bool):
            raise ValueError(f"{where}.pqc is true or false; got {self.pqc!r}")
        low, high = self.min_version, self.max_version
        if low is not None and high is not None and _VERSIONS[low] > _VERSIONS[high]:
            raise ValueError(f"{where}.min_version {low} is above {where}.max_version {high}")
        for name in self.ciphers or ():
            if name not in known_tls12_suites():
                raise ValueError(
                    f"{where}.ciphers: {name!r} is not one TLS 1.2 cipher suite this OpenSSL "
                    "offers; give exact suite names such as ECDHE-ECDSA-AES128-CCM8"
                )
        # OpenSSL reads an operator or keyword in these lists as an instruction, so an
        # entry such as "?X25519MLKEM768", "-X25519" or "DEFAULT" would add, remove or
        # reorder names the policy does not list.
        for field, pattern in _NAME_PATTERNS.items():
            for name in getattr(self, field) or ():
                if name.upper() in _LIST_KEYWORDS or not pattern.fullmatch(name):
                    raise ValueError(
                        f"{where}.{field}: {name!r} is not one name; list each entry by its "
                        "own name, without OpenSSL operators or keywords"
                    )
        if self.pqc:
            self._check_pqc()

    def _check_pqc(self) -> None:
        where = self.where
        for name in ("min_version", "max_version"):
            if getattr(self, name) not in (None, "1.3"):
                raise ValueError(f"{where}.pqc uses TLS 1.3 only; remove {where}.{name}")
        if self.ciphers is not None:
            raise ValueError(
                f"{where}.pqc uses TLS 1.3 only; remove {where}.ciphers (TLS 1.2 suites)"
            )
        wrong = [name for name in self.groups or () if name not in ML_KEM_GROUPS]
        if wrong:
            raise ValueError(
                f"{where}.groups under {where}.pqc may name only ML-KEM groups "
                f"({', '.join(sorted(ML_KEM_GROUPS))}); not {', '.join(wrong)}"
            )
        wrong = [name for name in self.sigalgs or () if name not in ML_DSA_SIGALGS]
        if wrong:
            raise ValueError(
                f"{where}.sigalgs under {where}.pqc may name only ML-DSA schemes "
                f"({', '.join(ML_DSA_SIGALGS)}); not {', '.join(wrong)}"
            )

    @classmethod
    def from_mapping(cls, given: Mapping[str, Any], *, where: str = "tls") -> TlsPolicy:
        """Build a policy from the policy keys of a configuration mapping.

        Keys that are not policy fields are ignored, so a whole ``tls`` section can be
        passed. A key whose value is None counts as left out.
        """
        names = {each.name for each in fields(cls)} - {"where"}
        chosen = {key: value for key, value in given.items() if key in names and value is not None}
        return cls(**chosen, where=where)

    def is_default(self) -> bool:
        """Return True when the policy changes nothing."""
        return not self.pqc and all(
            getattr(self, name) is None for name in ("min_version", "max_version") + _LIST_FIELDS
        )

    def effective(self) -> TlsPolicy:
        """Return the policy with the ``pqc`` defaults filled in."""
        if not self.pqc:
            return self
        return TlsPolicy(
            min_version="1.3",
            max_version="1.3",
            ciphersuites=self.ciphersuites or PQC_DEFAULT_CIPHERSUITES,
            groups=self.groups or PQC_DEFAULT_GROUPS,
            sigalgs=self.sigalgs or ML_DSA_SIGALGS,
            pqc=True,
            where=self.where,
        )

    def check_platform(self) -> None:
        """Refuse a policy this Python or OpenSSL cannot apply.

        Raises:
            ValueError: Naming the setting and what it needs.
        """
        policy = self.effective()
        if policy.pqc and ssl.OPENSSL_VERSION_INFO < (3, 5):
            raise ValueError(
                f"{self.where}.pqc needs OpenSSL 3.5 or later for ML-KEM and ML-DSA; "
                f"this is {ssl.OPENSSL_VERSION}"
            )
        version = ".".join(str(part) for part in sys.version_info[:3])
        for name in _NEEDS_315:
            if getattr(policy, name) is not None and not has_policy_api():
                setting = "pqc" if self.pqc else name
                raise ValueError(
                    f"{self.where}.{setting} needs Python 3.15 or later; this is Python {version}"
                )

    def apply(self, context: ssl.SSLContext) -> None:
        """Apply the policy to ``context``, replacing each setting it names.

        Raises:
            ValueError: If the platform cannot apply the policy or OpenSSL rejects a name.
        """
        self.check_platform()
        policy = self.effective()
        where = self.where
        if policy.min_version is not None:
            context.minimum_version = _VERSIONS[policy.min_version]
        if policy.max_version is not None:
            context.maximum_version = _VERSIONS[policy.max_version]
        # The IEEE 2030.5 cipher string ends in @SECLEVEL=0, and a later set_ciphers
        # without a level keeps it. Set the level each time: 0 only when a CCM-8 suite
        # can be negotiated, 2 otherwise, so OpenSSL checks key sizes and signatures.
        tls12_off = policy.min_version == "1.3"
        if policy.ciphers is not None:
            # OpenSSL 3 negotiates a CCM-8 suite only at security level 0: its 64-bit tag
            # counts as 64-bit security.
            ccm8 = not tls12_off and any("CCM8" in name for name in policy.ciphers)
            level = "0" if ccm8 else "2"
            context.set_ciphers(":".join(policy.ciphers) + ":@SECLEVEL=" + level)
        elif tls12_off:
            # No TLS 1.2 suite is used, so only the security level matters here.
            context.set_ciphers("DEFAULT:@SECLEVEL=2")
        if policy.ciphersuites is not None:
            _set(context, "set_ciphersuites", ":".join(policy.ciphersuites), where, "ciphersuites")
            # OpenSSL drops an unknown TLS 1.3 suite name without an error.
            active = {
                cipher["name"]
                for cipher in context.get_ciphers()
                if cipher.get("protocol") == "TLSv1.3"
            }
            unknown = [name for name in policy.ciphersuites if name not in active]
            if unknown:
                raise ValueError(
                    f"{where}.ciphersuites: OpenSSL does not offer {', '.join(unknown)}"
                )
        if policy.groups is not None:
            _set(context, "set_groups", ":".join(policy.groups), where, "groups")
        if policy.sigalgs is not None:
            joined = ":".join(policy.sigalgs)
            _set(context, "set_client_sigalgs", joined, where, "sigalgs")
            _set(context, "set_server_sigalgs", joined, where, "sigalgs")

    def check_certificate(
        self, certificate_pem: bytes | str, *, source: str = "certificate"
    ) -> None:
        """Refuse a local certificate that cannot sign under this policy.

        Under ``pqc`` the certificate must carry an ML-DSA key: the policy offers and
        accepts ML-DSA signatures only.

        Raises:
            ValueError: Naming ``source`` and the key algorithm it carries.
        """
        if not self.pqc:
            return
        data = certificate_pem.encode() if isinstance(certificate_pem, str) else certificate_pem
        cert = x509.load_pem_x509_certificate(data)
        algorithm = getattr(cert, "public_key_algorithm_oid", None)
        if algorithm is None:
            raise ValueError(
                f"{self.where}.pqc needs a newer cryptography package to read {source}"
            )
        oid = algorithm.dotted_string
        if oid not in ML_DSA_KEY_OIDS:
            name = getattr(algorithm, "_name", "") or oid
            raise ValueError(
                f"{self.where}.pqc needs an ML-DSA certificate; {source} has a {name} key"
            )


def _set(context: ssl.SSLContext, method: str, value: str, where: str, field: str) -> None:
    """Call a Python 3.15 context setter, turning OpenSSL's refusal into a ValueError."""
    try:
        getattr(context, method)(value)
    except ssl.SSLError as exc:
        reason = exc.reason or exc
        raise ValueError(f"{where}.{field}: OpenSSL refused {value!r} ({reason})") from exc


def connection_details(tls_object: Any) -> dict[str, str | None]:
    """Return what a TLS connection negotiated: version, suite, group and signature schemes.

    ``tls_object`` is an ``ssl.SSLSocket`` or ``ssl.SSLObject``. The group and the
    signature schemes are known only on Python 3.15 or later; earlier they are None.
    They are also None where OpenSSL cannot report them: Python 3.15 raises
    ``NotImplementedError`` for the group below OpenSSL 3.2.
    """

    def ask(name: str) -> str | None:
        method = getattr(tls_object, name, None)
        if method is None:
            return None
        try:
            answer = method()
        except (ssl.SSLError, ValueError, OSError, NotImplementedError):
            return None
        return answer if isinstance(answer, str) else None

    cipher = tls_object.cipher()
    return {
        "version": tls_object.version(),
        "cipher": cipher[0] if cipher else None,
        "group": ask("group"),
        "server_sigalg": ask("server_sigalg"),
        "client_sigalg": ask("client_sigalg"),
    }


def describe_connection(details: Mapping[str, str | None]) -> str:
    """Return the negotiated values as one log-friendly line, leaving out the unknown ones."""
    labels = (
        ("version", "version"),
        ("cipher", "suite"),
        ("group", "group"),
        ("server_sigalg", "server signature"),
        ("client_sigalg", "client signature"),
    )
    return ", ".join(f"{label} {details[key]}" for key, label in labels if details.get(key))


__all__ = [
    "ML_DSA_KEY_OIDS",
    "ML_DSA_SIGALGS",
    "ML_KEM_GROUPS",
    "PQC_DEFAULT_CIPHERSUITES",
    "PQC_DEFAULT_GROUPS",
    "TlsPolicy",
    "connection_details",
    "describe_connection",
    "has_policy_api",
    "known_tls12_suites",
]
