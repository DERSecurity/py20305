"""Async HTTP client for IEEE 2030.5 servers."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import re
import ssl
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import replace
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import SplitResult, quote, urljoin, urlparse, urlsplit, urlunsplit

import aiohttp
from lxml import etree
from yarl import URL

from py20305._log import get_logger
from py20305.client.comm_loss_simulation import (
    CommLossSimulation,
    GatedSession,
    is_simulated_failure,
)
from py20305.client.connector import Ieee2030TCPConnector, SocketPair
from py20305.client.errors import (
    Sep2ConnectionError,
    Sep2Error,
    Sep2ListNotFoundError,
    Sep2NoContentError,
    Sep2PayloadError,
    Sep2ProtocolError,
    Sep2RateLimitError,
    Sep2RedirectError,
    Sep2TlsError,
)
from py20305.client.exchange import ExchangeScope, NullScope, endpoint
from py20305.client.request_budget import LimiterFailure
from py20305.client.retry import RetryPolicy, with_retry
from py20305.client.timebase import ServerTimebase
from py20305.client.tls import (
    CertChainError,
    TlsConfig,
    create_ssl_context,
    verify_ieee2030_5_chain,
)
from py20305.observers import (
    NO_OBSERVERS,
    ConnectionDirection,
    ConnectionEvent,
    ConnectionOutcome,
    ConnectionRole,
    ConnectionTransport,
    ObserverGuard,
    Observers,
)
from py20305.security.identity import compute_sfdi
from py20305.server_profile import ServerProfile, profile_for_constructor
from py20305.xml.serialization import (
    APPLICATION_SEP_XML,
    NS_CSIPAUS,
    XmlParseError,
    from_xml,
    to_xml,
)


def _parse_body(body: bytes, model_type: type[T], path: str) -> T:
    """Parse a response body, translating XmlParseError into Sep2PayloadError.

    Centralized so every GET path produces the same clean diagnostic when
    a server returns HTTP 200 with a malformed or empty body. The
    ``path`` is attached so log lines name the offending endpoint.
    """
    try:
        return from_xml(body, model_type)
    except XmlParseError as exc:
        raise Sep2PayloadError(
            f"GET {path}: {exc}",
            path=path,
            body_length=exc.body_length,
        ) from exc


if TYPE_CHECKING:
    from py20305.client.request_budget import RequestLimiter
    from py20305.client.traffic_recorder import TrafficRecorder

logger = get_logger(__name__)

T = TypeVar("T")

_DEFAULT_TIMEOUT = aiohttp.ClientTimeout(sock_connect=5, sock_read=15)

# Methods the generic upstream proxy will send. An allowlist rather than a
# passthrough: the value reaches aiohttp's request line, and the debugger this
# backs is aimed at a live utility server.
_RAW_PROXY_METHODS = frozenset({"GET", "POST", "PUT", "DELETE"})


# RFC 3986 reserved characters plus "%", which quote() must leave alone so the
# escapes already in an href survive.
_URI_SAFE = "!#$%&'()*+,/:;=?@[]~"
_STRAY_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")


def _wire_url(url: str) -> URL:
    """Return ``url`` as the URL to send, keeping its percent-escapes as written.

    aiohttp given a string re-quotes it, decoding escapes such as ``%3B`` and
    ``%3A`` to ``;`` and ``:``. That changes the href: a server that reads
    ``;`` as the start of a path parameter strips the rest of the segment and
    answers 404 for a resource it listed itself. Only characters that may not
    appear in a URI at all are encoded in the path and query, along with a
    ``%`` that does not start an escape.

    The origin goes through yarl's ordinary parse, which validates it and
    converts a Unicode hostname to its IDNA form; an encoded URL would do
    neither.
    """
    try:
        parts = urlsplit(url)
        if not parts.scheme or not parts.netloc:
            raise ValueError("not an absolute URL")
        origin = URL(f"{parts.scheme}://{parts.netloc}")
    except ValueError as exc:
        raise aiohttp.InvalidURL(url) from exc
    rest = _STRAY_PERCENT.sub("%25", urlunsplit(("", "", parts.path, parts.query, "")))
    return URL(f"{origin}{quote(rest, safe=_URI_SAFE)}", encoded=True)


_SEP_NS = "urn:ieee:std:2030.5:ns"
_SAFE_PARSER = etree.XMLParser(resolve_entities=False, no_network=True)


def _mirror_usage_point_lfdi(body: bytes) -> str | None:
    """Return the lowercase ``deviceLFDI`` of a MirrorUsagePoint body.

    Returns "" for a MirrorUsagePoint without one, and None for a body that is
    not a MirrorUsagePoint.
    """
    try:
        root = etree.fromstring(body, parser=_SAFE_PARSER)
    except etree.XMLSyntaxError:
        return None
    if root.tag != f"{{{_SEP_NS}}}MirrorUsagePoint":
        return None
    return (root.findtext(f"{{{_SEP_NS}}}deviceLFDI") or "").strip().lower()


def _path_of(url: str) -> str:
    """Return the path and query of a full URL, ``/`` when it has no path."""
    parsed = urlparse(url)
    path = parsed.path or "/"
    return f"{path}?{parsed.query}" if parsed.query else path


#: Statuses a raw proxy request accepts: it reports whatever the server answers.
_ANY_STATUS = range(100, 600)


def _port(url: SplitResult) -> int | None:
    return url.port or {"https": 443, "http": 80}.get(url.scheme)


# Strong references for fire-and-forget background tasks (e.g. closing an
# orphaned aiohttp session after `update_client_cert`). Asyncio holds only
# weak refs to tasks via the loop, so without this the GC could collect a
# pending task mid-flight, prematurely cancelling the close.
_BACKGROUND_TASKS: set[asyncio.Task[None]] = set()


class ResourceVersionCache:
    """Cache mRID/version per resource path to skip unchanged resources.

    IEEE 4.8: "Clients SHOULD only check the mRID and version of a resource,
    if applicable, to determine if the resource has been modified."
    """

    def __init__(self) -> None:
        self._versions: dict[str, tuple[bytes, int]] = {}

    def is_changed(self, path: str, resource: object) -> bool:
        """Check if a resource has changed since last seen.

        Returns True if the resource is new or has a different mRID/version.
        Always returns True for resources without mRID/version attributes.
        """
        mrid = getattr(resource, "m_rid", None)
        version = getattr(resource, "version", None)
        if mrid is None or version is None:
            return True

        mrid_val = mrid.value if hasattr(mrid, "value") else mrid
        version_val = version if isinstance(version, int) else 0

        prev = self._versions.get(path)
        current = (mrid_val, version_val)
        self._versions[path] = current

        if prev is None:
            return True
        return prev != current

    def clear(self) -> None:
        self._versions.clear()

    def __len__(self) -> int:
        return len(self._versions)


class Sep2Client:
    """Async client for IEEE 2030.5 REST API.

    Reports each HTTP exchange, connection event and protocol anomaly to the
    observers attached with :attr:`observers` (see :mod:`py20305.observers`).
    """

    def __init__(
        self,
        base_url: str,
        tls: TlsConfig | None = None,
        retry: RetryPolicy | None = None,
        timeout: aiohttp.ClientTimeout | None = None,
        traffic_recorder: TrafficRecorder | None = None,
        profile: ServerProfile | None = None,
        always_send_alarm_status: bool = False,
        request_headers: dict[str, str] | None = None,
        timebase: ServerTimebase | None = None,
        observers: Observers | None = None,
        server_2018_compat: bool | None = None,
        request_limiter: RequestLimiter | None = None,
    ) -> None:
        """Initialize Sep2Client.

        Args:
            base_url: Base URL for the IEEE 2030.5 server
            tls: TLS configuration for mTLS
            retry: Retry policy for transient failures
            timeout: HTTP timeout settings
            traffic_recorder: Optional TrafficRecorder for the Live Traffic view
            profile: The server's schema profile (see :mod:`py20305.server_profile`);
                ``None`` is ``auto``: the base is decided from the DeviceCapability
                (see :meth:`observe_device_capability`)
            always_send_alarm_status: Always emit <alarmStatus> in DERStatus PUTs
                (explicit all-zero bitmap when no alarms), instead of omitting it
            request_headers: Extra headers to send on every outbound request
                (e.g. a third-party API token); Accept/Content-Type always win
            timebase: Shared server timebase; carried here so free functions
                (discovery) and telemetry managers holding only this client can
                observe/read server time. Defaults to a fresh identity instance.
            observers: The exchange, connection and anomaly observers, and
                how exchanges are captured. May also be attached after
                construction through the ``observers`` property. None reports
                nothing.
            request_limiter: Awaited before each request to the server, retries
                included, so several processes can share one request budget
                (see :mod:`py20305.client.request_budget`). None sends each
                request at once.
        """
        self._base_url = base_url.rstrip("/")
        self._retry = retry or RetryPolicy()
        self._timeout = timeout or _DEFAULT_TIMEOUT
        self._tls_config = tls
        self._ssl: ssl.SSLContext | bool = create_ssl_context(tls) if tls else False
        self._session: aiohttp.ClientSession | None = None
        # Cached wrapper over `_session`, rebuilt whenever the session is. Held
        # so repeated `_get_session()` calls return the same object: callers
        # (and tests) compare sessions by identity to detect a rebuild.
        self._gated_session: GatedSession | None = None
        self._traffic_recorder = traffic_recorder
        # What discovery saw, and what the caller forced; a forced value wins.
        self._csip_aus_detected = False
        self._csip_aus_override: bool | None = None
        self._csipaus_namespace = NS_CSIPAUS
        self._timebase = timebase or ServerTimebase()
        #: What the operator configured; the base may still be ``auto``.
        self._configured_profile = (
            profile_for_constructor(profile, server_2018_compat) or ServerProfile()
        )
        self._profile = self._configured_profile
        self._borrowed_seen: set[tuple[str, str]] = set()
        self._always_send_alarm_status = always_send_alarm_status
        # Operator-supplied extra headers sent on every outbound request (e.g. a
        # third-party API token). Protocol-critical Accept/Content-Type always win.
        self._request_headers: dict[str, str] = dict(request_headers or {})
        self._chain_validated = False
        self._server_alive = True
        self._last_error: str | None = None
        # Connectivity health (any-method, not just GET polls): epoch seconds of
        # the last reachable round-trip and the count of consecutive unreachable
        # attempts. A reachable result is any HTTP response (even a 4xx/5xx) or a
        # 200-with-bad-body; only transport failures (connect/timeout/TLS) count
        # as unreachable.
        self._last_contact_epoch: int | None = None
        # Epoch of the last reachable request over a chain-validated connection.
        # Since Ieee2030TCPConnector runs the IEEE chain audit at handshake, every
        # established connection is validated, so any reachable request -- GET or
        # telemetry PUT/POST -- refreshes this. Retained (mirrors
        # _last_contact_epoch now) for the connectivity probe and status surface.
        self._last_validated_epoch: int | None = None
        # time.monotonic() of the same round-trip. Elapsed-time checks use it, so
        # a wall-clock step (NTP, an operator setting the clock) cannot fake or
        # hide a silence.
        self._last_contact_monotonic: float | None = None
        self._consecutive_failures = 0
        # Responses received this session, so a caller can tell whether a piece
        # of work it ran reached the server at all.
        self._contacts = 0
        # Operator-triggered outage simulation, plus the in-flight request count
        # it needs to drain on activation. Inert unless armed; the gate lives in
        # the session wrapper so the failure lands inside each caller's own try.
        self._comm_loss_simulation = CommLossSimulation()
        # Whether the *current* run of silence was caused by the simulation.
        # None between silences. Tracked per failure rather than read off the
        # arm state at the end, because "a simulation is running now" does not
        # mean "a simulation caused this": a link already down when the operator
        # armed one would otherwise have its genuine outage labelled simulated.
        self._silence_simulated: bool | None = None
        # Carried as a default header on every request (see `_default_headers`).
        # Off by default; operator opts in via `TlsSettings.send_lfdi_header`
        # for proxy-fronted deployments that strip the client cert before the
        # backend sees it. Header name defaults to `LFDI` but is configurable
        # per peer convention via `TlsSettings.lfdi_header_name`.
        self._send_lfdi_header: bool = tls.send_lfdi_header if tls is not None else False
        self._lfdi_header_name: str = tls.lfdi_header_name if tls is not None else "LFDI"

        self._schema_path: Path | None = None  # XSD path, set via set_schema_validator()

        # The server's host and port, reported in observer records
        parsed = urlparse(self._base_url)
        self._server_host = parsed.hostname or ""
        self._server_port = parsed.port or (443 if parsed.scheme == "https" else 80)

        # Compute client LFDI from TLS certificate for message attribution
        # *and* the LFDI request header (see _default_headers).
        self._client_lfdi: str | None = self._compute_client_lfdi(tls)

        # URL prefix -> device LFDI, for attributing exchanges to devices.
        # Populated after discovery so each request can be attributed to
        # the correct device instead of using the client's cert LFDI.
        self._device_lfdi_by_prefix: dict[str, str] = {}
        # The same, for the EndDevices discovery found. Replaced on each discovery
        # and kept apart from the map above so an embedder's entries stay.
        self._device_lfdi_by_discovery: dict[str, str] = {}
        # MirrorUsagePoint location (e.g. "/mup/3") -> the LFDI its deviceLFDI
        # names. Learned from each MirrorUsagePoint POST, since the server
        # chooses the location; kept apart so rediscovery does not clear it.
        self._device_lfdi_by_mup: dict[str, str] = {}

        self._observers = observers if observers is not None else NO_OBSERVERS
        self._observer_guard = ObserverGuard("exchange observer")
        self._request_limiter = request_limiter

    @property
    def observers(self) -> Observers:
        """The attached observers. :data:`~py20305.observers.NO_OBSERVERS` reports nothing."""
        return self._observers

    @observers.setter
    def observers(self, value: Observers | None) -> None:
        """Attach observers, or detach them all with None.

        The connector's socket callback reads this attribute when a connection
        is made, so a connection made after the change is reported to the new
        observers. An attempt in flight keeps the observers it started with.
        """
        self._observers = value if value is not None else NO_OBSERVERS

    @property
    def observer_failures(self) -> int:
        """How many times an attached observer raised."""
        return self._observer_guard.failures

    def _dispatch_connect(self, pair: SocketPair) -> None:
        """Report an established connection to the connection observer, if one is attached."""
        observer = self._observers.connection
        if observer is None:
            return
        self._observer_guard.deliver(
            observer,
            ConnectionEvent(
                role=ConnectionRole.CLIENT,
                direction=ConnectionDirection.OUTBOUND,
                outcome=ConnectionOutcome.CONNECTED,
                transport=(
                    ConnectionTransport.TLS
                    if isinstance(self._ssl, ssl.SSLContext)
                    else ConnectionTransport.TCP
                ),
                remote=endpoint(pair.remote),
                local=endpoint(pair.local),
                server_host=self._server_host,
                tls_version=pair.tls_version,
                tls_cipher=pair.tls_cipher,
                peer_cert_sha256=pair.peer_cert_sha256,
                tls_group=pair.tls_group,
                tls_server_sigalg=pair.tls_server_sigalg,
                tls_client_sigalg=pair.tls_client_sigalg,
            ),
        )

    def _end_device_href(self, lfdi: str | None) -> str | None:
        """Return the href registered for ``lfdi``, by the embedder or by discovery."""
        if lfdi is None:
            return None
        wanted = lfdi.lower()
        for prefix, registered in self._registered_prefixes():
            if registered.lower() == wanted:
                return prefix
        return None

    def _registered_prefixes(self) -> Iterable[tuple[str, str]]:
        """Return every ``(prefix, LFDI)`` registered, the embedder's first."""
        yield from self._device_lfdi_by_prefix.items()
        yield from self._device_lfdi_by_discovery.items()

    def _exchange(
        self,
        method: str,
        path: str,
        url: str,
        body: bytes | None,
        *,
        attempt: int = 1,
        headers: dict[str, str] | None = None,
        resource_hint: str | None = None,
        expected: Iterable[int] = (),
        device_lfdi: str | None = None,
    ) -> ExchangeScope | NullScope:
        """Open the scope that reports one attempt of a request to the observers.

        Returns a scope that does nothing when no observer is attached.
        ``device_lfdi`` attributes the exchange to a device when its path names
        none, as for a MirrorUsagePoint POST.
        """
        observers = self._observers
        if not observers.any:
            return NullScope()
        lfdi = device_lfdi if device_lfdi is not None else self._resolve_device_lfdi(path)
        request_headers = self._default_headers()
        if headers:
            request_headers.update(headers)
        if observers.schema_dir is None and self._schema_path is not None:
            observers = replace(observers, schema_dir=self._schema_path.parent)
        return ExchangeScope(
            observers=observers,
            guard=self._observer_guard,
            method=method,
            url=url,
            path=path,
            request_headers=request_headers,
            request_body=body,
            attempt=attempt,
            server_host=self._server_host,
            server_port=self._server_port,
            tls=isinstance(self._ssl, ssl.SSLContext),
            client_lfdi=self._client_lfdi,
            client_sfdi=self._client_sfdi(),
            device_lfdi=lfdi,
            end_device_href=self._end_device_href(lfdi),
            resource_hint=resource_hint,
            expected_statuses=expected,
        )

    def _client_sfdi(self) -> int | None:
        """Return the SFDI of this client's certificate, or None."""
        if self._client_lfdi is None:
            return None
        try:
            return compute_sfdi(self._client_lfdi)
        except ValueError:
            return None

    @property
    def traffic_recorder(self) -> TrafficRecorder | None:
        """Return the Live Traffic recorder, if attached."""
        return self._traffic_recorder

    @traffic_recorder.setter
    def traffic_recorder(self, value: TrafficRecorder | None) -> None:
        self._traffic_recorder = value

    def update_device_lfdi_prefixes(self, prefix_map: dict[str, str]) -> None:
        """Set the URL prefix → device LFDI mapping used for attributing exchanges.

        The client registers every EndDevice it discovers by itself, so an
        embedder calls this only for prefixes discovery does not know, such as
        a function set served outside the EndDevice. Entries set here replace
        the earlier ones set here and take precedence over discovered ones.

        Args:
            prefix_map: Maps URL prefixes (e.g., "/edev/2", "/FDA-SGA-TFA")
                       to hex LFDI strings.
        """
        self._device_lfdi_by_prefix = dict(prefix_map)
        logger.debug(
            "Updated device LFDI prefixes: %d entries",
            len(self._device_lfdi_by_prefix),
        )

    def update_discovered_devices(self, prefix_map: dict[str, str]) -> None:
        """Replace the EndDevices discovery found: EndDevice href → hex LFDI.

        Discovery calls this after each pass, so a request under a discovered
        EndDevice href is attributed to that device.
        """
        self._device_lfdi_by_discovery = dict(prefix_map)
        logger.debug("Registered %d discovered devices", len(self._device_lfdi_by_discovery))

    def _resolve_device_lfdi(self, uri: str) -> str | None:
        """Resolve a request URI to a device LFDI using prefix matching.

        Returns the LFDI of the device whose EndDevice or FSA path is a
        prefix of the given URI, or of the device a MirrorUsagePoint at a
        prefix of the URI was registered for while that device is still
        registered, or None if no match.
        """
        for prefix, lfdi in self._registered_prefixes():
            if uri.startswith(prefix + "/") or uri == prefix:
                return lfdi
        for prefix, lfdi in self._device_lfdi_by_mup.items():
            if uri.startswith(prefix + "/") or uri == prefix:
                return self._registered_device(lfdi)
        return None

    def _registered_device(self, lfdi: str | None) -> str | None:
        """Return the registered spelling of ``lfdi`` when it names a registered device.

        LFDIs are hex, so they are compared without regard to case. Returns
        None for an LFDI that names no device registered for attribution.
        """
        if not lfdi:
            return None
        wanted = lfdi.lower()
        for _prefix, registered in self._registered_prefixes():
            if registered.lower() == wanted:
                return registered
        return None

    def set_schema_validator(self, schema_dir: str) -> None:
        """Initialize the XSD schema validator for message validation.

        The entry point is ``sep2_schema_2023.xsd``.  A directory still holding
        the pre-0.14 ``sep.xsd`` name is accepted with a deprecation warning:
        that file was the IEEE 2030.5-2023 schema under a name that did not say
        so, and an operator directory carrying it should keep validating across
        the upgrade rather than fall silently to no validation at all.

        Args:
            schema_dir: Path to directory containing IEEE 2030.5 XSD files.
        """
        sep_xsd = Path(schema_dir) / "sep2_schema_2023.xsd"
        if sep_xsd.exists():
            self._schema_path = sep_xsd
            logger.info("XSD schema validator configured: %s", sep_xsd)
            return

        from py20305.diagnostics import report

        legacy_xsd = Path(schema_dir) / "sep.xsd"
        if legacy_xsd.exists():
            self._schema_path = legacy_xsd
            report(
                "warnings",
                f"Using deprecated XSD entry point {legacy_xsd}; "
                f"rename it to sep2_schema_2023.xsd to name the IEEE 2030.5 edition "
                f"the file actually contains",
                source="client",
                dedup_key="xsd_legacy_name",
                details={"path": str(legacy_xsd), "expected": str(sep_xsd)},
            )
            return

        report(
            "warnings",
            f"XSD schema not found at {sep_xsd}, validation disabled",
            source="client",
            dedup_key="xsd_missing",
            details={"path": str(sep_xsd)},
        )

    @property
    def csip_aus_mode(self) -> bool:
        """Whether CSIP-AUS extensions are written in XML payloads.

        A value the caller assigned, or the configured extension list, decides.
        Without one, this is what discovery last detected from the server's
        DeviceCapability.
        """
        if self._csip_aus_override is not None:
            return self._csip_aus_override
        return self._csip_aus_detected

    @csip_aus_mode.setter
    def csip_aus_mode(self, value: bool | None) -> None:
        """Force CSIP-AUS extensions on or off, or pass None to follow discovery again.

        While a forced value is set, discovery does not change the result.
        """
        self._csip_aus_override = value

    def observe_csip_aus_detection(self, detected: bool) -> None:
        """Record whether discovery found CSIP-AUS on the server.

        Each discovery replaces the previous detection, so a server that stops
        declaring CSIP-AUS turns the extensions off again. A value forced
        through ``csip_aus_mode`` is not touched.
        """
        self._csip_aus_detected = detected

    @property
    def csipaus_namespace(self) -> str:
        """The namespace CSIP-AUS extensions are written in; discovery sets it."""
        return self._csipaus_namespace

    @csipaus_namespace.setter
    def csipaus_namespace(self, value: str) -> None:
        self._csipaus_namespace = value

    @property
    def profile(self) -> ServerProfile:
        """The server's schema profile, with ``auto`` resolved once the server has been seen."""
        return self._profile

    def observe_device_capability(self, body: bytes) -> ServerProfile:
        """Resolve an ``auto`` base from the DeviceCapability ``body`` and return the profile.

        The decision and its evidence are logged when the base changes. A
        configured base is kept as it is.
        """
        previous = self._profile
        self._profile = self._configured_profile.resolve_from_device_capability(body)
        if self._profile.base != previous.base:
            logger.info(
                "Server schema base %d (%s)",
                self._profile.edition.value,
                self._profile.evidence or "configured",
            )
        return self._profile

    def _note_inbound(self, body: bytes) -> None:
        """Log, once each, 2023 elements a 2018-base server sent; nothing is rejected."""
        if not self._profile.resolved or not self._profile.is_2018:
            return
        try:
            borrowed = self._profile.borrowed_in(body)
        except Exception:
            return
        for item, owner in borrowed:
            key = (item.parent, item.name)
            if key in self._borrowed_seen:
                continue
            self._borrowed_seen.add(key)
            if owner is not None and owner in self._profile.features:
                logger.info(
                    "Server uses %s in %s (feature %s, borrowed from IEEE 2030.5-2023)",
                    item.name,
                    item.parent,
                    owner,
                )
            else:
                logger.info(
                    "Server sent %s in %s, which IEEE 2030.5-2023 added%s; read, not sent",
                    item.name,
                    item.parent,
                    f" (feature {owner} is not enabled)" if owner else "",
                )

    @property
    def always_send_alarm_status(self) -> bool:
        """Whether DERStatus PUTs always include an explicit <alarmStatus>."""
        return self._always_send_alarm_status

    @staticmethod
    def _compute_client_lfdi(tls: TlsConfig | None) -> str | None:
        """Compute the client's LFDI from the configured cert.

        Returns None on failure (cert missing, malformed, or no TLS at all);
        a WARNING is logged so the operator sees the regression. Used both
        at init time and when `update_client_cert` rotates the cert at
        runtime -- without the recompute on rotation, the LFDI header would
        keep the OLD cert's identity and break peers that authenticate via
        the header.
        """
        if tls is None:
            return None
        try:
            from py20305.security import compute_lfdi

            cert_pem = tls.client_cert.read_text()
            lfdi = compute_lfdi(cert_pem)
            logger.info("Client LFDI: %s", lfdi)
            return lfdi
        except Exception as e:
            from py20305.diagnostics import report

            report(
                "warnings",
                f"Could not compute client LFDI from cert: {e}",
                source="client",
                dedup_key="client_lfdi",
                details={"error": str(e)},
            )
            return None

    def _default_headers(self) -> dict[str, str]:
        """Default headers for every request.

        IEEE 2030.5 §6.11.7.2 says servers SHOULD derive the client's LFDI
        from the TLS cert, so an LFDI request header is non-spec and off by
        default. Operators enable it for utility deployments fronted by a
        TLS-terminating proxy that strips the client cert before the backend
        sees it:
        - `tls.send_lfdi_header = true` opts in.
        - `tls.lfdi_header_name` overrides the header name when a peer uses
          a different convention (e.g. `X-LFDI`). Defaults to `LFDI`.
        """
        # Operator-supplied headers form the base; the protocol-critical
        # Accept/Content-Type below always override them so a custom header can't
        # break content negotiation.
        headers: dict[str, str] = dict(self._request_headers)
        headers["Accept"] = APPLICATION_SEP_XML
        headers["Content-Type"] = APPLICATION_SEP_XML
        if self._client_lfdi is not None and self._send_lfdi_header:
            # Cert-bearer's LFDI -- identifies the *client* (the client's
            # cert) to the proxy, not the per-device LFDI implied by the
            # request URL. See `_resolve_device_lfdi` for that one. This is
            # the right semantic for proxy-strip-the-cert deployments where
            # the proxy needs to tell the backend WHO authenticated; per-
            # device routing happens in the URL path / request body.
            headers[self._lfdi_header_name] = self._client_lfdi
        return headers

    def _get_session(self) -> GatedSession:
        """Return the session every request path uses, wrapped for simulation.

        The wrapper is returned whether or not a simulation is armed: it counts
        in-flight requests continuously, which is what lets an activation wait
        for requests already talking to the server rather than reporting the
        link down while one could still refresh ``last_contact_epoch``.
        """
        if self._session is None or self._session.closed:
            # This connector runs the IEEE 2030.5 PKI-profile chain audit at
            # handshake time, gating every request method uniformly (not just
            # the first GET). Plain-HTTP sessions use it too: the audit is a
            # documented no-op without a TLS object, and the socket observer
            # must see every established connection, not only encrypted ones.
            connector = Ieee2030TCPConnector(on_connect=self._dispatch_connect)
            self._session = aiohttp.ClientSession(
                timeout=self._timeout,
                headers=self._default_headers(),
                connector=connector,
            )
            self._gated_session = None
        if self._gated_session is None or self._gated_session.session is not self._session:
            self._gated_session = GatedSession(
                self._session, self._comm_loss_simulation, self._request_limiter
            )
        return self._gated_session

    @property
    def request_limiter(self) -> RequestLimiter | None:
        """The limiter awaited before each request, or None for no limit."""
        return self._request_limiter

    @request_limiter.setter
    def request_limiter(self, limiter: RequestLimiter | None) -> None:
        self._request_limiter = limiter
        if self._gated_session is not None:
            self._gated_session.limiter = limiter

    @property
    def host(self) -> str:
        """Server hostname extracted from the base URL."""
        return self._server_host

    @property
    def server_alive(self) -> bool:
        """Whether the server is a reachable, cert-chain-valid IEEE 2030.5 peer.

        Set True by any reachable response of any method, because the IEEE chain
        audit runs at the TLS handshake (``Ieee2030TCPConnector``) -- so a
        connection that carries a GET, PUT, or POST has already passed it. Any
        transport failure (connect/timeout/TLS handshake, including a rejected
        chain) sets it False. For a pure "did we recently reach the server"
        staleness check, prefer ``last_contact_epoch`` / ``consecutive_failures``.
        """
        return self._server_alive

    @property
    def last_error(self) -> str | None:
        """Description of the last connection error, if any."""
        return self._last_error

    @property
    def client_lfdi(self) -> str | None:
        """The client's own client LFDI (derived from its TLS cert), or None."""
        return self._client_lfdi

    @property
    def timebase(self) -> ServerTimebase:
        """Shared application-level server timebase (see client/timebase.py)."""
        return self._timebase

    @property
    def last_contact_epoch(self) -> int | None:
        """Epoch seconds of the last reachable round-trip, or ``None`` if the
        server has never been reached this session."""
        return self._last_contact_epoch

    @property
    def last_validated_epoch(self) -> int | None:
        """Epoch seconds of the last reachable request over a validated
        connection, or ``None`` if the server hasn't been reached this session.

        Because the IEEE chain audit runs at the TLS handshake, every established
        connection is validated, so this now tracks the same instants as
        ``last_contact_epoch``. Kept as the signal the connectivity probe gates
        on."""
        return self._last_validated_epoch

    def seconds_since_contact(self) -> float | None:
        """Return the seconds since the last reachable round-trip, or ``None`` if none.

        Measured on the monotonic clock, so a wall-clock step does not change it.
        """
        if self._last_contact_monotonic is None:
            return None
        return max(0.0, time.monotonic() - self._last_contact_monotonic)

    @property
    def contacts(self) -> int:
        """Number of responses received from the server since this client was created.

        Increases by one for each reachable round-trip, the same events that
        set ``last_contact_epoch``, and is never reset, so two readings can be
        compared to tell whether any request was answered in between.
        """
        return self._contacts

    @property
    def consecutive_failures(self) -> int:
        """Number of consecutive unreachable attempts since the last contact."""
        return self._consecutive_failures

    @property
    def silence_is_simulated(self) -> bool | None:
        """Whether the current run of silence was caused by a simulation.

        ``None`` when the server is being reached. ``True`` only when every
        failure since the last contact happened behind an armed gate, so a link
        that was already down when a window opened is still reported as the
        genuine outage it is.
        """
        return self._silence_simulated

    @property
    def comm_loss_simulation(self) -> CommLossSimulation:
        """Arm state for the operator-triggered outage simulation.

        Mechanism only: this client fails requests when armed and says nothing
        about whether a simulation ought to be permitted. Whether the capability
        is enabled at all, and how long a window may run, are decisions for the
        application driving it -- see ``CsipClient.simulate_comm_loss``.
        """
        return self._comm_loss_simulation

    async def arm_comm_loss_simulation(self, *, expires_at: float, drain_timeout: float) -> bool:
        """Fail outbound requests from now on; wait for in-flight ones to finish.

        Returns whether the drain completed. A False return means requests were
        still talking to the server when the timeout elapsed, so the caller must
        assume ``last_contact_epoch`` could still advance and decide what to do;
        the gate itself is armed either way, before the wait, so nothing new
        gets out while draining.
        """
        self._comm_loss_simulation.arm(expires_at=expires_at)
        return await self._comm_loss_simulation.wait_until_idle(drain_timeout)

    def disarm_comm_loss_simulation(self) -> None:
        """Let outbound requests reach the server again.

        Connectivity health is deliberately not touched here. It recovers the
        ordinary way, on the next request that actually reaches the server, so
        the restored state is something the link demonstrated rather than
        something the simulation asserted.
        """
        self._comm_loss_simulation.disarm()

    def _record_contact(self, *, reachable: bool, error: BaseException | None = None) -> None:
        """Update connectivity health from a request outcome.

        ``server_alive`` means a reachable, IEEE-2030.5-cert-chain-valid peer, and
        both guarantees now hold for *any* established connection: basic
        ``CERT_REQUIRED`` verification and the IEEE PKI-profile audit
        (``Ieee2030TCPConnector``, run at the TLS handshake) gate every connection
        before a byte of any request -- GET, PUT, POST, DELETE -- is sent over it.
        So any reachable response (a success, or a 4xx/5xx/429/301 the server
        actually answered) asserts the peer is alive and valid; only a transport
        failure (connect/timeout/TLS handshake, including a rejected chain) flips
        it False. This is what lets telemetry PUT/POST keep ``server_alive`` fresh
        without a validating GET -- the method-specific distinction the chain audit
        used to require is gone now that the audit runs at handshake.
        """
        if not reachable:
            # Attribution follows the failure itself, not the arm state. A
            # request already in flight when the gate closed is allowed to
            # finish, and can fail for real while a window is open -- reading
            # the arm state would file that genuine failure as injected.
            injected = is_simulated_failure(error)
            if self._silence_simulated is None:
                self._silence_simulated = injected
            elif not injected:
                # A genuine failure anywhere in the run means the silence is not
                # purely an artifact, even if a window was open for part of it.
                self._silence_simulated = False
            self._server_alive = False
            self._consecutive_failures += 1
            return
        self._last_contact_epoch = int(time.time())
        self._last_contact_monotonic = time.monotonic()
        self._contacts += 1
        self._consecutive_failures = 0
        self._server_alive = True
        self._last_validated_epoch = self._last_contact_epoch
        # Contact ends the run of silence; the next one is attributed afresh.
        self._silence_simulated = None

    async def _retry_observed(self, do_fn: Callable[[], Awaitable[T]]) -> T:
        """Run one logical request through retry.

        An exception from the request limiter is raised to the caller as the
        limiter raised it, without a retry: no request reached the server.
        """
        try:
            return await with_retry(self._retry, do_fn, peer=self._server_host)
        except LimiterFailure as failure:
            raise failure.error from None

    async def _send_tracked(self, do_fn: Callable[[], Awaitable[T]]) -> T:
        """Run a non-GET request via retry, recording connectivity health once
        per logical request.

        A returned result or a ``Sep2ProtocolError`` (the server responded, even
        with an error status) counts as contact; a transport failure
        (TLS/connect/timeout, surfaced as ``ssl.SSLError`` or ``OSError``) counts
        as unreachable. GET keeps its own inline recording (cert-chain / payload
        nuances), so it does not route through here.
        """
        try:
            result = await self._retry_observed(do_fn)
        except (Sep2ConnectionError, Sep2TlsError) as exc:
            # ``with_retry`` wraps exhausted transport failures (connect/timeout,
            # TLS handshake) into these -> server unreachable.
            self._record_contact(reachable=False, error=exc)
            self._last_error = str(exc)
            raise
        except (Sep2ProtocolError, Sep2PayloadError, Sep2RateLimitError, Sep2RedirectError):
            # The server answered (error status / unusable body / 429 / 301) over
            # a handshake-validated connection -- a reachable, valid peer.
            self._record_contact(reachable=True)
            self._last_error = None
            raise
        self._record_contact(reachable=True)
        self._last_error = None
        return result

    async def reset_session(self) -> None:
        """Close the HTTP session and reset connection state.

        Forces a new TLS handshake on the next request, re-running
        certificate chain validation. Resets connection state so that status
        reflects the outcome of the next connection attempt, not stale state.
        """
        await self.close()
        self._chain_validated = False
        self._server_alive = False
        self._last_error = None
        self._last_contact_epoch = None
        self._last_validated_epoch = None
        self._last_contact_monotonic = None
        self._consecutive_failures = 0

    def update_ca_trust(self, ca_cert_path: str) -> None:
        """Rebuild SSL context with a new CA trust store.

        Args:
            ca_cert_path: Path to PEM CA bundle to trust.
        """
        if self._tls_config is None:
            return
        from pathlib import Path

        new_config = replace(self._tls_config, ca_cert=Path(ca_cert_path))
        self._tls_config = new_config
        self._ssl = create_ssl_context(new_config)
        self._chain_validated = False

    def update_client_cert(self, cert_path: str, key_path: str) -> None:
        """Rebuild SSL context with a new client certificate and key.

        Used by COMM-004 PKI tests to swap client identity at runtime.
        Also recomputes `_client_lfdi` and invalidates the cached aiohttp
        session so the new cert's identity takes effect immediately --
        without that, the `LFDI:` request header (and the client LFDI in
        exchange records) would keep the OLD cert's LFDI.

        Args:
            cert_path: Path to PEM client certificate.
            key_path: Path to PEM client private key.
        """
        if self._tls_config is None:
            return
        from pathlib import Path

        new_config = replace(
            self._tls_config,
            client_cert=Path(cert_path),
            client_key=Path(key_path),
        )
        self._tls_config = new_config
        self._ssl = create_ssl_context(new_config)
        self._chain_validated = False
        # Recompute LFDI from the new cert and drop the cached session so
        # the next request rebuilds it with the new default headers.
        self._client_lfdi = self._compute_client_lfdi(new_config)
        old_session = self._session
        self._session = None
        if old_session is not None and not old_session.closed:
            self._close_session_best_effort(old_session)

    @staticmethod
    def _close_session_best_effort(session: aiohttp.ClientSession) -> None:
        """Close an orphaned aiohttp session without blocking the caller.

        ``update_client_cert`` is a sync method but ``ClientSession.close()``
        is async (aiohttp >= 3.9 -- the connector close is async too). If a
        loop is running, schedule the close as a background task; otherwise
        run the close coroutine to completion in a fresh event loop via
        ``asyncio.run``. Either path actually closes the connector and
        drains the pool, avoiding both the `Unclosed client session`
        warning and the un-awaited-coroutine warning.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No running loop -- run the async close to completion so the
            # session and its connector are actually closed and the pool is
            # drained. Suppress so a transport edge-case can't escape.
            with contextlib.suppress(Exception):
                asyncio.run(session.close())
            return
        # Track the task in the module-level set so a strong reference
        # outlives this function -- otherwise GC could collect the pending
        # task mid-flight (asyncio holds only weak refs).
        task = loop.create_task(session.close())
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_BACKGROUND_TASKS.discard)

    def _validate_chain(self, resp: aiohttp.ClientResponse) -> None:
        """Run IEEE 2030.5 chain validation on the peer's certificate chain.

        Only runs once per session (set _chain_validated = True on success).
        Accesses the SSL object from the underlying transport.
        """
        if self._chain_validated or not isinstance(self._ssl, ssl.SSLContext):
            return

        # Try resp.connection.transport (aiohttp < 3.13), then fall back to
        # resp._protocol.transport (aiohttp >= 3.13 where resp.connection
        # may return None after the connection is released to the pool).
        transport = None
        connection = resp.connection
        if connection is not None:
            transport = connection.transport
        if transport is None:
            protocol = getattr(resp, "_protocol", None)
            if protocol is not None:
                transport = getattr(protocol, "transport", None)
        if transport is None:
            logger.warning("Cannot access SSL transport for chain validation")
            return

        ssl_obj = transport.get_extra_info("ssl_object")
        if ssl_obj is None:
            return

        chain_fn = getattr(ssl_obj, "get_verified_chain", None)
        if chain_fn is None:
            # Python < 3.13: skip chain validation
            logger.debug("get_verified_chain not available (Python < 3.13), skipping")
            self._chain_validated = True
            return

        raw_chain = chain_fn()
        chain_der: list[bytes] = []
        for cert in raw_chain:
            if isinstance(cert, bytes):
                # Python 3.13+ may return DER bytes directly
                chain_der.append(cert)
            else:
                import _ssl

                chain_der.append(cert.public_bytes(_ssl.ENCODING_DER))
        try:
            verify_ieee2030_5_chain(chain_der)
        except CertChainError as exc:
            from py20305.diagnostics import report

            report(
                "errors",
                f"IEEE 2030.5 cert chain rejected for {self._server_host}: {exc}",
                source="tls",
                dedup_key=f"tls_chain:{self._server_host}",
                details={"host": self._server_host, "error": str(exc)},
            )
            raise
        self._chain_validated = True

    async def get_raw(self, url: str) -> dict[str, Any]:
        """GET a raw URL and return status, headers, and body text.

        Unlike ``get()``, this does not parse XML and accepts a full URL
        (the caller is responsible for providing it).
        """
        session = self._get_session()
        logger.debug("GET %s", url)
        with self._exchange("GET", _path_of(url), url, None, expected=_ANY_STATUS) as exchange:
            try:
                async with session.get(
                    _wire_url(url), ssl=self._ssl, allow_redirects=False
                ) as resp:
                    logger.debug("GET %s -> %s", url, resp.status)
                    exchange.response(resp)
                    raw = await resp.read()
                    exchange.response_body(raw)
                    body = raw.decode(resp.get_encoding(), errors="replace")
                    headers = dict(resp.headers.items())
                    content_type = resp.headers.get("Content-Type", "")
                    # The server responded over a handshake-validated connection, so
                    # this on-demand proxy probe keeps /status fresh and consistent
                    # with other requests (a reachable, valid peer).
                    self._record_contact(reachable=True)
                    self._last_error = None
                    return {
                        "status_code": resp.status,
                        "content_type": content_type,
                        "headers": headers,
                        "body": body,
                    }
            except LimiterFailure as failure:
                raise failure.error from None
            except (aiohttp.ClientError, OSError) as exc:
                exchange.failed(exc)
                self._record_contact(reachable=False, error=exc)
                self._last_error = str(exc)
                return {"status_code": 0, "error": str(exc)}

    async def request_raw(
        self,
        method: str,
        url: str,
        body: str | None = None,
        content_type: str = "application/json",
    ) -> dict[str, Any]:
        """Send an arbitrary method to a URL and return status, headers, and body.

        Uses the client's authenticated session (client cert + the
        configured request headers, e.g. the server API token), so callers get
        the same TLS/auth context as the client's own traffic without
        re-plumbing credentials. Unlike the typed SEP methods this neither
        parses nor validates the response.
        """
        verb = method.upper()
        if verb not in _RAW_PROXY_METHODS:
            return {"status_code": 0, "error": f"Unsupported method: {method}"}
        # Reject header-injection attempts in the operator-supplied content type
        # before it reaches the request headers -- fail fast with a clear error
        # rather than a downstream aiohttp exception.
        if "\r" in content_type or "\n" in content_type:
            return {"status_code": 0, "error": "content_type must not contain CR/LF characters"}
        session = self._get_session()
        # Path for Live Traffic; this method takes a full URL, unlike the SEP
        # write paths that record a base-relative path. Keep the query string so
        # the recorded target isn't misleading.
        path = _path_of(url)
        data = body.encode("utf-8") if body is not None else None
        # Override the session default Accept (application/sep+xml): this is a
        # generic proxy for non-SEP endpoints (e.g. JSON registration), so don't
        # constrain content negotiation. Only keys set here override the session
        # defaults -- an omitted Content-Type falls through to the session's, it
        # is not removed (see the docstring).
        headers_out: dict[str, str] = {"Accept": "*/*"}
        if data is not None:
            headers_out["Content-Type"] = content_type
        logger.debug("%s %s", verb, url)
        # Record the outbound request body where there is one.
        if self._traffic_recorder is not None and data is not None:
            self._traffic_recorder.record_request(method=verb, url=path, body=data)
        with self._exchange(
            verb, path, url, data, headers=headers_out, expected=_ANY_STATUS
        ) as exchange:
            try:
                async with session.request(
                    verb,
                    _wire_url(url),
                    data=data,
                    headers=headers_out,
                    ssl=self._ssl,
                    allow_redirects=False,
                ) as resp:
                    logger.debug("%s %s -> %s", verb, url, resp.status)
                    exchange.response(resp)
                    raw = await resp.read()
                    exchange.response_body(raw)
                    resp_body = raw.decode(resp.get_encoding(), errors="replace")
                    resp_headers = dict(resp.headers.items())
                    self._record_traffic_response(verb, path, status=resp.status, body=resp_body)
                    self._record_contact(reachable=True)
                    self._last_error = None
                    return {
                        "status_code": resp.status,
                        "content_type": resp.headers.get("Content-Type", ""),
                        "headers": resp_headers,
                        "body": resp_body,
                    }
            except LimiterFailure as failure:
                raise failure.error from None
            except (aiohttp.ClientError, OSError) as exc:
                exchange.failed(exc)
                self._record_traffic_response(verb, path, status=None, error=str(exc))
                self._record_contact(reachable=False, error=exc)
                self._last_error = str(exc)
                return {"status_code": 0, "error": str(exc)}

    async def post_raw(
        self, url: str, body: str, content_type: str = "application/json"
    ) -> dict[str, Any]:
        """POST a raw body to a URL and return status, headers, and body text.

        The POST-shaped form of :meth:`request_raw`, kept as its own name
        because the registration panel and its tests call it directly.
        """
        return await self.request_raw("POST", url, body, content_type)

    async def get(self, path: str, model_type: type[T]) -> T:
        """GET a single resource and deserialize to model_type."""
        result, _body = await self._get_parsed(path, model_type)
        return result

    async def get_with_body(self, path: str, model_type: type[T]) -> tuple[T, bytes]:
        """GET a resource, returning both the parsed model and raw response body."""
        return await self._get_parsed(path, model_type)

    async def _get_parsed(self, path: str, model_type: type[T]) -> tuple[T, bytes]:
        """GET a resource and return the parsed model with the raw body."""
        attempts = itertools.count(1)

        async def _do_get() -> tuple[T, bytes]:
            session = self._get_session()
            url = f"{self._base_url}{path}"
            logger.debug("GET %s", url)
            with self._exchange(
                "GET",
                path,
                url,
                None,
                attempt=next(attempts),
                resource_hint=model_type.__name__,
                expected=(200, 204),
            ) as exchange:
                try:
                    async with session.get(
                        _wire_url(url), ssl=self._ssl, allow_redirects=False
                    ) as resp:
                        logger.debug("GET %s -> %s", url, resp.status)
                        exchange.response(resp)
                        self._check_redirect_or_rate_limit(resp, "GET", path)
                        if resp.status == 204:
                            # Success with no representation: a typed signal so
                            # callers treat an optional resource as absent/empty
                            # rather than crash (CSIP [GEN.037]); distinct from a
                            # real error. It's still a validated, successful
                            # contact, so validate the chain and record it (as
                            # the 200 path does) before signalling -- otherwise
                            # /status and the connectivity heartbeat wouldn't
                            # reflect recovery on a 204.
                            self._record_traffic_response("GET", path, status=204)
                            self._validate_chain(resp)
                            self._record_contact(reachable=True)
                            self._last_error = None
                            raise Sep2NoContentError(f"GET {path} returned 204 No Content")
                        if resp.status != 200:
                            raw = await resp.read()
                            exchange.response_body(raw)
                            text = raw.decode("utf-8", errors="replace")
                            self._record_traffic_response(
                                "GET", path, status=resp.status, body=text
                            )
                            raise Sep2ProtocolError(
                                f"GET {path} returned {resp.status}: {text}", resp.status
                            )

                        # IEEE 2030.5 chain validation (once per session)
                        self._validate_chain(resp)

                        body = await resp.read()
                        exchange.response_body(body)
                        result = _parse_body(body, model_type, path)
                        self._note_inbound(body)
                        self._record_traffic_success("GET", path, resp.status, body)
                        self._record_contact(reachable=True)
                        self._last_error = None
                        return result, body
                except Sep2PayloadError as exc:
                    # Server replied 200 but body is unusable. Server is reachable
                    # (this is a payload issue, not connectivity), so it counts as
                    # contact; recorded as _last_error for the UI.
                    self._record_contact(reachable=True)
                    self._last_error = str(exc)
                    raise
                except Sep2NoContentError:
                    # A 204 is a successful, validated contact -- the 204 branch
                    # above already validated the chain and recorded it.
                    # Propagate the signal without the not-validated bookkeeping
                    # below (this clause must precede the Sep2ProtocolError
                    # handler: it's a subclass).
                    raise
                except (Sep2ProtocolError, Sep2RateLimitError, Sep2RedirectError):
                    # Server answered (error status / 429 / 301) over a
                    # handshake-validated connection -- a reachable, valid peer.
                    self._record_contact(reachable=True)
                    self._last_error = None
                    raise
                except CertChainError as exc:
                    self._record_contact(reachable=False, error=exc)
                    self._chain_validated = False
                    self._last_error = str(exc)
                    await self.close()
                    raise
                except ssl.SSLError as exc:
                    self._record_contact(reachable=False, error=exc)
                    self._chain_validated = False
                    self._last_error = str(exc)
                    raise
                except aiohttp.InvalidURL as exc:
                    raise Sep2Error(f"Invalid request URL: {exc}") from exc
                except aiohttp.ClientError as exc:
                    exchange.failed(exc)
                    self._record_contact(reachable=False, error=exc)
                    self._chain_validated = False
                    self._last_error = str(exc)
                    self._record_traffic_response("GET", path, error=str(exc))
                    raise OSError(str(exc)) from exc
                except OSError as exc:
                    self._record_contact(reachable=False, error=exc)
                    self._chain_validated = False
                    self._last_error = str(exc)
                    self._record_traffic_response("GET", path, error=str(exc))
                    raise

        return await self._retry_observed(_do_get)

    async def get_list(
        self, path: str, model_type: type[T], *, absent_as_empty: bool = True
    ) -> list[T]:
        """GET a list resource, fetching all pages.

        model_type should be the list container type (e.g. EndDeviceList).
        Returns all items across pages by following the `all` and `results` attributes.

        A 404 (Not Found) or 204 (No Content) on the first page is treated as
        "no resources exist" and returns an empty list immediately. This is
        expected for endpoints like DERControlList where the server returns 404
        (or 204) when no controls are configured yet — it is not a transient
        error. A non-first-page 404/204 is not normalized and surfaces as a
        protocol error (a pagination/data-integrity issue).

        ``absent_as_empty=False`` raises :class:`Sep2ListNotFoundError` for a
        first-page 404 instead, for a caller that must tell a list the server
        does not serve from a list served empty. A first-page 204 still returns
        an empty list.
        """
        items: list[Any] = []
        start = 0
        limit = 50
        sep = "&" if "?" in path else "?"

        while True:
            page_path = f"{path}{sep}s={start}&l={limit}"
            try:
                page: Any = await self.get(page_path, model_type)
            except Sep2NoContentError as exc:
                # 204 No Content on the first page = empty list. On a later page
                # it's a pagination/data-integrity error (the server returned
                # items then "no content"); re-raise as a plain protocol error so
                # it surfaces rather than being treated as benign "no content".
                if start == 0:
                    logger.debug("GET %s returned 204 No Content, treating as empty list", path)
                    return []
                raise Sep2ProtocolError(
                    f"GET {path}: 204 No Content on page (start={start}) mid-pagination", 204
                ) from exc
            except Sep2ProtocolError as exc:
                # 404 (absent) on the first page also means "no items".
                if exc.status_code == 404 and start == 0:
                    if not absent_as_empty:
                        raise Sep2ListNotFoundError(f"GET {path}: 404 Not Found") from exc
                    logger.debug("GET %s returned 404, treating as empty list", path)
                    return []
                raise

            items.append(page)

            all_count = int(getattr(page, "all_", None) or getattr(page, "all", 0) or 0)
            results: int = getattr(page, "results", 0)
            start += results
            if start >= all_count or results == 0:
                break

        return items

    async def post(self, path: str, resource: object) -> str | None:
        """POST a resource. Returns the Location header if present."""
        body = to_xml(
            resource,
            include_csipaus=self.csip_aus_mode,
            csipaus_namespace=self._csipaus_namespace,
            profile=self._profile,
        )
        return await self._post_body(path, body, resource.__class__.__name__)

    async def post_bytes(self, path: str, body: bytes) -> str | None:
        """POST pre-serialized XML bytes. Returns the Location header if present.

        Use this when custom XML serialization is needed (e.g., legacy compatibility).
        """
        return await self._post_body(path, body, None)

    async def _post_body(self, path: str, body: bytes, resource_hint: str | None) -> str | None:
        """POST an XML body, and learn the device a MirrorUsagePoint location belongs to."""
        # A MirrorUsagePoint is POSTed to the list, which names no device, so
        # it is attributed by the deviceLFDI it carries, and so is the
        # location the server gives it, where its readings are POSTed.
        # IEEE 2030.5-2023 §10.11: deviceLFDI is the LFDI of the device whose
        # readings the MirrorUsagePoint mirrors.
        mup_lfdi = _mirror_usage_point_lfdi(body)
        mirrored = self._registered_device(mup_lfdi)
        attempts = itertools.count(1)

        async def _do_post() -> str | None:
            session = self._get_session()
            url = f"{self._base_url}{path}"
            self._record_traffic_request("POST", path, body)
            logger.debug("POST %s", url)
            with self._exchange(
                "POST",
                path,
                url,
                body,
                attempt=next(attempts),
                resource_hint=resource_hint,
                expected=(200, 201, 204),
                device_lfdi=mirrored,
            ) as exchange:
                try:
                    async with session.post(_wire_url(url), data=body, ssl=self._ssl) as resp:
                        logger.debug("POST %s -> %s", url, resp.status)
                        exchange.response(resp)
                        await self._check_and_record_write(
                            "POST", path, resp, (200, 201, 204), exchange
                        )
                        location = self._location_href(resp, path)
                        if location is not None and mup_lfdi is not None:
                            if mirrored is not None:
                                self._device_lfdi_by_mup[location] = mirrored
                            else:
                                self._device_lfdi_by_mup.pop(location, None)
                        return location
                except ssl.SSLError:
                    raise
                except aiohttp.InvalidURL as exc:
                    raise Sep2Error(f"Invalid request URL: {exc}") from exc
                except aiohttp.ClientError as exc:
                    exchange.failed(exc)
                    raise OSError(str(exc)) from exc

        return await self._send_tracked(_do_post)

    async def put_bytes(self, path: str, body: bytes) -> int:
        """PUT pre-serialized XML bytes. Returns the HTTP status code.

        Use this when custom XML serialization is needed (e.g., DERStatus).
        """
        return await self._put_body(path, body, None)

    async def put(self, path: str, resource: object) -> int:
        """PUT a resource. Returns the HTTP status code."""
        body = to_xml(
            resource,
            include_csipaus=self.csip_aus_mode,
            csipaus_namespace=self._csipaus_namespace,
            profile=self._profile,
        )
        return await self._put_body(path, body, resource.__class__.__name__)

    async def _put_body(self, path: str, body: bytes, resource_hint: str | None) -> int:
        """PUT an XML body and return the HTTP status code."""
        attempts = itertools.count(1)

        async def _do_put() -> int:
            session = self._get_session()
            url = f"{self._base_url}{path}"
            self._record_traffic_request("PUT", path, body)
            logger.debug("PUT %s", url)
            with self._exchange(
                "PUT",
                path,
                url,
                body,
                attempt=next(attempts),
                resource_hint=resource_hint,
                expected=(200, 204),
            ) as exchange:
                try:
                    async with session.put(_wire_url(url), data=body, ssl=self._ssl) as resp:
                        logger.debug("PUT %s -> %s", url, resp.status)
                        exchange.response(resp)
                        await self._check_and_record_write("PUT", path, resp, (200, 204), exchange)
                        return int(resp.status)
                except ssl.SSLError:
                    raise
                except aiohttp.InvalidURL as exc:
                    raise Sep2Error(f"Invalid request URL: {exc}") from exc
                except aiohttp.ClientError as exc:
                    exchange.failed(exc)
                    raise OSError(str(exc)) from exc

        return await self._send_tracked(_do_put)

    async def delete(self, path: str) -> int:
        """DELETE a resource. Returns the HTTP status code."""
        attempts = itertools.count(1)

        async def _do_delete() -> int:
            session = self._get_session()
            url = f"{self._base_url}{path}"
            logger.debug("DELETE %s", url)
            with self._exchange(
                "DELETE", path, url, None, attempt=next(attempts), expected=(200, 204)
            ) as exchange:
                try:
                    async with session.delete(_wire_url(url), ssl=self._ssl) as resp:
                        logger.debug("DELETE %s -> %s", url, resp.status)
                        exchange.response(resp)
                        await self._check_and_record_write(
                            "DELETE", path, resp, (200, 204), exchange
                        )
                        return int(resp.status)
                except ssl.SSLError:
                    raise
                except aiohttp.InvalidURL as exc:
                    raise Sep2Error(f"Invalid request URL: {exc}") from exc
                except aiohttp.ClientError as exc:
                    exchange.failed(exc)
                    raise OSError(str(exc)) from exc

        return await self._send_tracked(_do_delete)

    @staticmethod
    def _check_redirect_or_rate_limit(resp: aiohttp.ClientResponse, method: str, path: str) -> None:
        """Check for redirect (301/302/307/308) or 429 responses and raise.

        IEEE 5.5.2.7: On 301 Moved Permanently, clients SHOULD re-discover. We
        surface the other HTTP redirects (302/307/308) the same way so any
        redirect triggers re-discovery rather than a generic protocol error.
        IEEE 5.5.2.17: On 429 Too Many Requests, clients SHOULD back off.
        """
        if resp.status in (301, 302, 307, 308):
            location = resp.headers.get("Location", "")
            raise Sep2RedirectError(
                f"{method} {path} returned {resp.status} (redirect) -> {location}",
                location=location,
                status_code=resp.status,
            )
        if resp.status == 429:
            retry_after_raw = resp.headers.get("Retry-After")
            retry_after: int | None = None
            if retry_after_raw is not None:
                with contextlib.suppress(ValueError):
                    retry_after = int(retry_after_raw)
            raise Sep2RateLimitError(
                f"{method} {path} returned 429 Too Many Requests",
                retry_after=retry_after,
            )

    def _location_href(self, resp: aiohttp.ClientResponse, request_path: str) -> str | None:
        """Return the Location header as a path to request on this client.

        Every request builds its URL as base URL + path, so the header is
        resolved against the URL that was requested (RFC 3986 section 5) and
        reduced to its path, less any path the base URL carries. Otherwise an
        absolute Location (RFC 9110 permits one) would be prefixed with the base
        URL a second time, and a relative one such as ``upt/7`` would be
        appended to the base URL with no separator. A Location on another
        origin, or one that does not parse, cannot be reached that way and is
        treated as absent, which leaves callers on their no-Location path.
        """
        location = resp.headers.get("Location")
        if not location:
            return None
        base = urlsplit(self._base_url)
        try:
            parsed = urlsplit(urljoin(f"{self._base_url}{request_path}", location))
            same_origin = (parsed.scheme, parsed.hostname, _port(parsed)) == (
                base.scheme,
                base.hostname,
                _port(base),
            )
        except ValueError:
            logger.warning("Ignoring a Location header that does not parse as a URL")
            return None
        if not same_origin:
            # Origins only: the Location is peer-controlled and may carry
            # userinfo or signed query parameters.
            logger.warning(
                "Ignoring Location on %s://%s: it is not on the server origin %s://%s",
                parsed.scheme,
                parsed.hostname,
                base.scheme,
                base.hostname,
            )
            return None
        path = parsed.path or "/"
        if base.path and (path == base.path or path.startswith(f"{base.path}/")):
            path = path[len(base.path) :] or "/"
        return f"{path}?{parsed.query}" if parsed.query else path

    def _record_traffic_request(self, method: str, path: str, body: bytes) -> None:
        """Record an outbound request body in Live Traffic."""
        if self._traffic_recorder is not None:
            self._traffic_recorder.record_request(method=method, url=path, body=body)

    def _record_traffic_success(self, method: str, path: str, status: int, body: bytes) -> None:
        """Record a successful GET response in Live Traffic."""
        if self._traffic_recorder is not None:
            self._traffic_recorder.record_response(
                method=method, url=path, status=status, body=body
            )

    def _record_traffic_response(
        self,
        method: str,
        path: str,
        *,
        status: int | None = None,
        body: object = None,
        error: str | None = None,
    ) -> None:
        """Record a response in Live Traffic.

        GET successes are captured via ``_record_traffic_success``; this surfaces the
        rest: error responses (non-2xx, with the server's error body), GET
        transport failures (no response -> ``status=None`` + ``error``), and write
        (POST/PUT/DELETE) result statuses. Write *transport* failures (no
        response) are not recorded here -- they surface via connectivity health.
        """
        if self._traffic_recorder is not None:
            self._traffic_recorder.record_response(
                method=method, url=path, status=status, body=body, error=error
            )

    async def _check_and_record_write(
        self,
        method: str,
        path: str,
        resp: aiohttp.ClientResponse,
        ok_statuses: tuple[int, ...],
        exchange: ExchangeScope | NullScope,
    ) -> None:
        """Validate a write (POST/PUT/DELETE) response, record it, and drain it.

        On a non-ok status, records the server's error body and raises
        ``Sep2ProtocolError``; on success, records the result status. Reads the
        body either way so the connection is drained. The matching request body
        for POST/PUT is captured separately via ``_record_traffic_request``.
        """
        # Read raw bytes (not resp.text()) so a non-text/bad-charset error
        # body can't raise, and the recorder gets the byte-safe truncation
        # path; decode with errors="replace" only for the exception message.
        raw = await resp.read()
        exchange.response_body(raw)
        if resp.status not in ok_statuses:
            self._record_traffic_response(method, path, status=resp.status, body=raw)
            text = raw.decode("utf-8", errors="replace")
            raise Sep2ProtocolError(f"{method} {path} returned {resp.status}: {text}", resp.status)
        self._record_traffic_response(method, path, status=resp.status)

    async def close(self) -> None:
        """Close the underlying HTTP session."""
        if self._session and not self._session.closed:
            await self._session.close()

    async def __aenter__(self) -> Sep2Client:
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc_val: BaseException | None,
        _exc_tb: TracebackType | None,
    ) -> None:
        await self.close()
