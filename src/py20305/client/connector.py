"""aiohttp connector that enforces the IEEE 2030.5 PKI-profile chain audit at
TLS-connection establishment.

The stdlib ``ssl`` context (``create_ssl_context``) already runs mandatory
``CERT_REQUIRED`` verification on every connection -- trusted chain, validity,
basic/name constraints -- for every request method. What OpenSSL does *not*
enforce is the IEEE 2030.5 PKI-profile structure audit (EKU-criticality on CA
certs, NameConstraints criticality, no PolicyConstraints); that lives in
:func:`verify_ieee2030_5_chain`.

Running that audit here, right after the TLS handshake, gates *every* request on
the connection (GET/PUT/POST/DELETE) uniformly -- rather than deferring it to the
first GET, which left writes on a freshly established connection un-audited until
a GET happened to run.
"""

from __future__ import annotations

import _ssl
import hashlib
import ssl
from collections.abc import Callable
from dataclasses import dataclass

import aiohttp

from py20305._log import get_logger
from py20305.client.tls import (
    CertChainError,
    verify_certificate_strength,
    verify_ieee2030_5_chain,
)
from py20305.tls_policy import connection_details

logger = get_logger(__name__)


@dataclass(frozen=True)
class Address:
    """One end of a TCP connection."""

    ip: str
    port: int


@dataclass(frozen=True)
class SocketPair:
    """The two ends of an established TCP connection, and its TLS facts.

    Either side may be ``None`` when the transport does not expose it: an
    unknown address is reported as unknown rather than invented. The TLS
    fields are None on a plain TCP connection and wherever the transport does
    not expose them.
    """

    local: Address | None
    remote: Address | None
    tls_version: str | None = None
    tls_cipher: str | None = None
    peer_cert_sha256: str | None = None
    #: The key-exchange group and the signature schemes, known on Python 3.15 or later.
    tls_group: str | None = None
    tls_server_sigalg: str | None = None
    tls_client_sigalg: str | None = None


def socket_pair_of(transport: object) -> SocketPair:
    """Return the addresses and TLS facts of an asyncio transport.

    Never raises: a fact the transport does not expose is None.
    """
    get = getattr(transport, "get_extra_info", None)
    if get is None:
        return SocketPair(local=None, remote=None)
    try:
        local = _as_address(get("sockname"))
        remote = _as_address(get("peername"))
        ssl_obj = get("ssl_object")
    except Exception:  # pylint: disable=broad-exception-caught
        return SocketPair(local=None, remote=None)
    version = cipher = fingerprint = None
    details: dict[str, str | None] = {}
    if ssl_obj is not None:
        try:
            details = connection_details(ssl_obj)
            version = details["version"]
            cipher = details["cipher"]
            der = ssl_obj.getpeercert(binary_form=True)
            fingerprint = hashlib.sha256(der).hexdigest() if der else None
        except Exception:  # pylint: disable=broad-exception-caught
            logger.debug("Could not read the TLS facts of a connection", exc_info=True)
    return SocketPair(
        local=local,
        remote=remote,
        tls_version=version,
        tls_cipher=cipher,
        peer_cert_sha256=fingerprint,
        tls_group=details.get("group"),
        tls_server_sigalg=details.get("server_sigalg"),
        tls_client_sigalg=details.get("client_sigalg"),
    )


def _as_address(info: object) -> Address | None:
    """Convert a ``get_extra_info`` address tuple to an :class:`Address`.

    Handles IPv4 ``(host, port)`` and IPv6 ``(host, port, flowinfo, scopeid)``
    alike, and returns ``None`` for anything else — a Unix socket has no
    address of this shape, and a malformed value is not worth guessing at.
    """
    if not isinstance(info, tuple) or len(info) < 2:
        return None
    host, port = info[0], info[1]
    if not isinstance(host, str) or not isinstance(port, int):
        return None
    return Address(ip=host, port=port)


def _verified_chain_der(ssl_obj: ssl.SSLObject) -> list[bytes] | None:
    """Return the peer's verified chain as leaf-first DER, or ``None`` to skip.

    ``get_verified_chain`` is Python 3.13+. On older interpreters there is nothing
    to audit here -- the connection has already passed the context's
    ``CERT_REQUIRED`` verification -- so we skip, matching the degrade-gracefully
    behaviour of the per-GET validation path (``Sep2Client._validate_chain``).
    """
    get_chain = getattr(ssl_obj, "get_verified_chain", None)
    if get_chain is None:
        return None
    chain: list[bytes] = []
    for cert in get_chain():
        # Python 3.13 may hand back DER bytes directly, or Certificate objects.
        chain.append(cert if isinstance(cert, bytes) else cert.public_bytes(_ssl.ENCODING_DER))
    return chain


class Ieee2030TCPConnector(aiohttp.TCPConnector):
    """TCPConnector that audits the negotiated peer chain against the IEEE 2030.5
    PKI profile at handshake time, aborting the connection if it violates the
    profile so no request of any method is ever sent over it.

    Also the one place the connection's own socket is observable. ``on_connect``
    receives the local and remote address of each TCP connection as it is
    established; see :meth:`_report_socket`.
    """

    def __init__(
        self,
        *args: object,
        on_connect: Callable[[SocketPair], None] | None = None,
        **kwargs: object,
    ) -> None:
        """Accept an optional observer for established sockets.

        Args:
            on_connect: Called with the local and remote address of each TCP
                connection once it is established and audited. Never called
                for a connection the audit rejects — nothing was usable.
        """
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self._on_connect = on_connect
        self._observer_failed = False

    async def _wrap_create_connection(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        # ``super()`` performs the actual TLS handshake (and wraps handshake-time
        # cert/SSL errors itself). Once it returns, ssl_object is populated and the
        # verified chain is available for the IEEE profile audit.
        transport, protocol = await super()._wrap_create_connection(*args, **kwargs)
        try:
            self._audit_peer_chain(transport)
        except CertChainError as exc:
            logger.warning(
                "IEEE 2030.5 chain rejected at TLS handshake; aborting connection: %s", exc
            )
            transport.close()
            raise
        except Exception:
            # An unexpected audit failure must never leave a live, un-audited
            # connection in the pool.
            transport.close()
            raise
        self._report_socket(transport)
        return transport, protocol

    def _report_socket(self, transport: object) -> None:
        """Hand the established connection's addresses to the observer.

        The local port is only knowable here. A ``ClientResponse`` has already
        released its connection by the time a caller can inspect it, so
        ``response.connection`` is ``None`` and the local socket is
        unrecoverable from the response side. The port is a property of the
        connection rather than of a request in any case — a pooled connection
        carries many requests on one local port — so reporting it as the
        connection is established is both the only place it is available and
        the honest granularity for it.

        Never raises: an observer must not be able to break the connection it
        is describing.
        """
        if self._on_connect is None:
            return
        try:
            self._on_connect(socket_pair_of(transport))
        except Exception:
            # Warn once: an observer that never fires is indistinguishable from
            # a client that never connects, and both look like silence.
            if not self._observer_failed:
                self._observer_failed = True
                logger.warning(
                    "Connection observer raised; ignoring further failures", exc_info=True
                )
            else:
                logger.debug("Connection observer raised; ignoring", exc_info=True)

    @staticmethod
    def _audit_peer_chain(transport: object) -> None:
        """Run the IEEE 2030.5 profile audit on ``transport``'s peer chain.

        A no-op when the transport isn't TLS. Where the verified chain can't be
        reached (Python < 3.13, or an empty chain) the profile audit is skipped
        -- basic ``CERT_REQUIRED`` verification already ran -- but the server's
        own certificate is still held to the 112-bit floor, and a certificate
        that cannot be read at all is refused: the floor fails closed. Raises
        :class:`CertChainError` when the chain violates the IEEE 2030.5 profile
        or the floor.
        """
        ssl_obj = transport.get_extra_info("ssl_object")  # type: ignore[attr-defined]
        if ssl_obj is None:
            return
        chain = _verified_chain_der(ssl_obj)
        if chain:
            verify_ieee2030_5_chain(chain)
            return
        get_leaf = getattr(ssl_obj, "getpeercert", None)
        leaf = get_leaf(binary_form=True) if get_leaf is not None else None
        if not leaf:
            raise CertChainError(
                "the server certificate could not be read for the 112-bit strength check"
            )
        verify_certificate_strength([leaf])
