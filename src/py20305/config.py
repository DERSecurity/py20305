"""The configuration file a deployed client is started from.

One document describes a running client: which server to talk to, which
certificate to present, which devices to drive, and what to expose locally.
It is validated on load, so a mistake surfaces at startup with a message
naming the field rather than hours later as a failed poll.

Loading is separate from the models on purpose. Anything embedding this client
in its own application already has configuration of its own and should build
:class:`ClientConfig` directly, or skip it and construct the client itself --
:func:`load_config` exists for the command-line runner, not as the only way in.
"""

from __future__ import annotations

import json
import warnings
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from py20305._log import get_logger
from py20305.client.dnssd.wire import DEFAULT_SERVICE, validate_service, validate_subtype
from py20305.connectors.config import DeviceConfig
from py20305.history.config import HistoryConfig
from py20305.server_profile import Edition, ServerProfile
from py20305.tls_policy import TlsPolicy

logger = get_logger(__name__)

#: Suffixes understood by :func:`load_config`.
_YAML_SUFFIXES = {".yaml", ".yml"}
_JSON_SUFFIXES = {".json"}


class ConfigError(Exception):
    """A configuration file could not be read, parsed, or validated."""


class _Strict(BaseModel):
    """Base for every configuration model: unknown keys are an error.

    Pydantic ignores unknown fields by default, which would make a misspelling
    silently do nothing -- ``retry_foreverr: false`` would validate, and the
    client would retry forever anyway. That directly contradicts the promise
    that a configuration mistake surfaces at startup, and it is the failure
    mode an operator is least able to diagnose, because everything appears to
    have been accepted.
    """

    model_config = ConfigDict(extra="forbid")


class ServerSchemaConfig(_Strict):
    """Which IEEE 2030.5 schemas the server speaks, and so what the client may send it.

    Inbound, the client reads any element either edition defines. Outbound, it
    sends only what the base edition defines, plus the elements of the listed
    ``features`` and ``extensions``.
    """

    base: Literal["auto", "2018", "2023"] = Field(
        default="auto",
        description=(
            "The edition the server implements. `auto` reads the DeviceCapability: "
            'schemaVer "2.2" or higher means 2023, and anything else, including no '
            "schemaVer, means 2018. The decision and its evidence are logged."
        ),
    )
    features: list[str] = Field(
        default_factory=list,
        description=(
            "Functions the server borrows from another edition, for example "
            "`import_export_limits` on a 2018 server that takes the 2023 import and "
            "export limits. Never detected; listed here or off."
        ),
    )
    extensions: Literal["auto"] | list[str] = Field(
        default="auto",
        description=(
            "Schemas in other namespaces: `csip-aus-1.2`, `csip-aus-1.3`. `auto` detects "
            "them from the namespaces the server declares."
        ),
    )

    @field_validator("base", mode="before")
    @classmethod
    def _edition_as_text(cls, v: object) -> object:
        """Accept ``base: 2018`` and ``base: 2023``, which YAML reads as integers."""
        if isinstance(v, int) and not isinstance(v, bool) and v in (2018, 2023):
            return str(v)
        return v

    @field_validator("features")
    @classmethod
    def _known_features(cls, v: list[str]) -> list[str]:
        from py20305.server_profile import FEATURES

        unknown = sorted(set(v) - set(FEATURES))
        if unknown:
            known = ", ".join(sorted(FEATURES))
            raise ValueError(f"unknown feature {', '.join(unknown)}; known: {known}")
        return v

    @field_validator("extensions")
    @classmethod
    def _known_extensions(cls, v: str | list[str]) -> str | list[str]:
        from py20305.server_profile import EXTENSIONS

        if isinstance(v, list):
            unknown = sorted(set(v) - set(EXTENSIONS))
            if unknown:
                known = ", ".join(sorted(EXTENSIONS))
                raise ValueError(f"unknown extension {', '.join(unknown)}; known: {known}")
        return v


class ServerConfig(_Strict):
    """The IEEE 2030.5 server this client talks to."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    url: str | None = Field(
        default=None,
        description=(
            "Base URL of the server, e.g. https://server.example.com:8443. Omit it to "
            "have the client locate a server by DNS-SD query at startup, which is what "
            "IEEE 2030.5 §6.9.2 asks a client to do; `discovery` then has to be enabled."
        ),
    )

    dcap_path: str = Field(
        default="/dcap",
        description="Path of the DeviceCapability resource. Standard servers use /dcap.",
    )
    poll_now_on_start: bool = Field(
        default=True,
        description="Poll once immediately after connecting rather than waiting for the schedule.",
    )
    schema_profile: ServerSchemaConfig = Field(
        default_factory=ServerSchemaConfig,
        alias="schema",
        description="Which IEEE 2030.5 schemas the server speaks (`server.schema`).",
    )
    missing_location_fallback: bool = Field(
        default=False,
        description=(
            "Accept a subscription the server created without a Location header, under a "
            "synthetic URI. Both editions require the header on 201 Created, so this is a "
            "workaround for a non-conforming server."
        ),
    )
    server_2018_compat: bool | None = Field(
        default=None,
        description=(
            "Deprecated. `true` is `schema.base: 2018` plus "
            "`missing_location_fallback: true`; use those."
        ),
    )
    use_server_time: bool = Field(
        default=True,
        description=(
            "Follow the server's Time resource for scheduling rather than the local clock. "
            "The local clock is never modified either way."
        ),
    )
    fsa_stale_seconds: float | None = Field(
        default=None,
        gt=0,
        description=(
            "How old an FSA's own Time observation may get before scheduling for its "
            "programs falls back to the global timebase. Unset derives it from the Time "
            "poll cadence (three polls, at least an hour), which is what a healthy "
            "deployment wants; set it only to override that."
        ),
    )

    @model_validator(mode="after")
    def _warn_about_the_deprecated_flag(self) -> ServerConfig:
        if self.server_2018_compat is not None:
            message = (
                "server.server_2018_compat is deprecated; use server.schema.base: 2018 and, "
                "for a server that omits the Location header on a created subscription, "
                "server.missing_location_fallback: true"
            )
            warnings.warn(message, DeprecationWarning, stacklevel=2)
            logger.warning(message)
        return self

    def profile(self) -> ServerProfile:
        """Return the schema profile this configuration describes.

        The deprecated ``server_2018_compat: true`` stands for base 2018 plus the
        missing-Location fallback; ``false`` for base 2023. An explicit
        ``schema.base`` wins over it.
        """
        schema = self.schema_profile
        base = None if schema.base == "auto" else Edition(int(schema.base))
        fallback = self.missing_location_fallback
        evidence = "configured" if base is not None else ""
        if self.server_2018_compat is not None:
            if base is None:
                base = Edition.E2018 if self.server_2018_compat else Edition.E2023
                evidence = "server_2018_compat"
            fallback = fallback or self.server_2018_compat
        return ServerProfile(
            base=base,
            features=frozenset(schema.features),
            extensions=None if schema.extensions == "auto" else frozenset(schema.extensions),
            missing_location_fallback=fallback,
            evidence=evidence,
        )

    @field_validator("url")
    @classmethod
    def _must_be_a_usable_https_url(cls, v: str | None) -> str | None:
        """Reject an unusable URL at load rather than at handshake.

        IEEE 2030.5 is mutual TLS throughout, so a plain http:// URL cannot
        work. The URL is parsed rather than prefix-matched because
        ``https://`` alone passes a prefix check and then fails much later
        inside the HTTP client, outside this module's error handling and
        looking like the server is down.
        """
        if v is None:
            return None
        parsed = urlparse(v)
        if parsed.scheme != "https":
            raise ValueError(f"must be an https:// URL (IEEE 2030.5 requires TLS), got {v!r}")
        if not parsed.hostname:
            raise ValueError(f"must include a host, got {v!r}")
        return v.rstrip("/")


class DiscoveryConfig(_Strict):
    """Locate an IEEE 2030.5 server by DNS-SD query, per Clause 7.

    On by default because the standard puts it on the client: §6.9.2 says
    "Clients SHALL locate local services by performing DNS service discovery
    (DNS-SD) queries to the local network." It only runs when no `server.url`
    is configured, though, because §7.6 a) lists "use known URI(s) to
    DeviceCapability resource(s) of interest" as an equally valid way to find
    a server, and an operator who named one has already answered the question.

    Retrying a query that found nothing is governed by the `connection` block,
    the same as retrying a connection that failed. A client that starts before
    its server is on the network and a client whose server is briefly down are
    the same situation to whoever set that policy.
    """

    enabled: bool = Field(
        default=True,
        description=(
            "Locate a server by DNS-SD query when no server.url is set. Turning this "
            "off makes server.url required."
        ),
    )
    transport: Literal["mdns", "xmdns", "both"] = Field(
        default="mdns",
        description=(
            "Which multicast transport to query over. mdns is normative in "
            "IEEE 2030.5-2023 (.local); xmdns is the 2018 transport (.site) and is "
            "deprecated; both queries each in turn."
        ),
    )
    timeout_seconds: float = Field(
        default=3.0,
        gt=0,
        le=60,
        description="How long to listen for answers, per transport.",
    )
    subtype: str | None = Field(
        default=None,
        description=(
            "Narrow the query to one function set using a IEEE 2030.5 §7.5 Table 17 "
            "subtype, such as `derp`. Unset asks for the client's own EndDevice first "
            "and then for any server, which is the sequence Annex C describes."
        ),
    )
    interface: str | None = Field(
        default=None,
        description=(
            "Interface to query from -- an address for IPv4, a name for IPv6. Unset "
            "uses the route to the multicast group, which on a gateway with both a "
            "utility uplink and a device LAN may not be the intended one."
        ),
    )

    @field_validator("subtype")
    @classmethod
    def _subtype_is_one_label(cls, v: str | None) -> str | None:
        """§7.5: a subtype string is one DNS label and does not start with `_`."""
        if v is None:
            return v
        try:
            return validate_subtype(v)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc


class AdvertiseConfig(_Strict):
    """Announce this client on the local network over multicast DNS-SD.

    IEEE 2030.5 §7.1 defines two multicast transports and the editions differ
    over which is normative: the 2018 edition on xmDNS (site-local
    ``FF05::FB``, the ``.site`` domain) and the 2023 edition on plain mDNS
    (link-local, ``.local``), where xmDNS is retained but deprecated. The
    records themselves are identical either way, so the choice is a transport
    rather than a format.
    """

    transport: Literal["mdns", "xmdns", "both", "off"] = Field(
        default="off",
        description=(
            "Which multicast transport to announce on. mdns uses the .local domain "
            "and xmdns the .site one, both announces on each, and off announces "
            "nothing. Off by default: announcing is not part of IEEE 2030.5, and it "
            "publishes this client's LFDI and SFDI to everything on the segment."
        ),
    )
    service: str = Field(
        default=DEFAULT_SERVICE,
        description=(
            "The DNS-SD service to announce under. The default is deliberately not "
            "the registered _smartenergy._tcp: this client is not an IEEE 2030.5 "
            "server, and claiming that name would have conformant clients try to "
            "read a DeviceCapability resource it does not serve."
        ),
    )
    port: int | None = Field(
        default=None,
        gt=0,
        le=65535,
        description=(
            "The TCP port to advertise. Unset advertises the management API when it "
            "is enabled, otherwise the notification server, and announces nothing "
            "when neither is -- a service record has to point at something."
        ),
    )
    instance: str | None = Field(
        default=None,
        description=(
            "Override the instance name. The default ends with this client's SFDI, "
            "which IEEE 2030.5 §7.2 gives as the way to keep the name unique; set "
            "this only when two clients share one certificate."
        ),
    )
    interface: str | None = Field(
        default=None,
        description=(
            "Interface to announce from -- an address for IPv4, a name for IPv6. "
            "Unset uses the route to the multicast group, which on a gateway with "
            "both a utility uplink and a device LAN may not be the intended one."
        ),
    )
    txt: dict[str, str] = Field(
        default_factory=dict,
        description="Additional TXT record keys to publish alongside the defaults.",
    )

    @field_validator("service")
    @classmethod
    def _must_be_a_dns_sd_service(cls, v: str) -> str:
        """Reject a malformed service name at load rather than at announcement.

        Deferring it would surface as a name nothing ever answers, which looks
        like a network fault rather than a typo in this field.
        """
        try:
            validate_service(v)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        return v

    @field_validator("instance")
    @classmethod
    def _instance_fits_a_label(cls, v: str | None) -> str | None:
        """§7.2: an instance label is up to 63 bytes of UTF-8."""
        if v is None:
            return v
        if not v:
            raise ValueError("instance must not be empty")
        if len(v.encode("utf-8")) > 63:
            raise ValueError(f"instance {v!r} is longer than 63 bytes (IEEE 2030.5 §7.2)")
        return v


class TlsFileConfig(_Strict):
    """The certificate material this client presents and trusts.

    Paths are resolved relative to the configuration file, so a deployment can
    be moved without rewriting them.
    """

    client_cert: Path = Field(description="Client certificate (PEM). Its LFDI identifies you.")
    client_key: Path = Field(description="Private key for the client certificate (PEM).")
    ca_cert: Path = Field(description="CA bundle that signed the server's certificate (PEM).")

    check_hostname: bool = Field(
        default=True,
        description=(
            "Verify the server's certificate names the host being connected to. "
            "Turn off only for a server reached by an address its certificate does not carry."
        ),
    )
    additional_ciphers: tuple[str, ...] = Field(
        default=(),
        description=(
            "Extra TLS 1.2 cipher suites, each naming exactly one suite. For peers presenting "
            "RSA certificates, which the IEEE 2030.5 ECDSA-only baseline cannot handshake with. "
            "Deprecated: list every suite in ciphers instead."
        ),
    )
    min_version: Literal["1.2", "1.3"] | None = Field(
        default=None,
        description="Lowest TLS version. IEEE 2030.5 allows TLS 1.2 only (§6.4).",
    )
    max_version: Literal["1.2", "1.3"] | None = Field(
        default=None,
        description="Highest TLS version. IEEE 2030.5 allows TLS 1.2 only (§6.4).",
    )
    ciphers: tuple[str, ...] | None = Field(
        default=None,
        description=(
            "TLS 1.2 cipher suites that replace the IEEE 2030.5 list, each naming exactly "
            "one suite, such as ECDHE-ECDSA-AES128-CCM8."
        ),
    )
    ciphersuites: tuple[str, ...] | None = Field(
        default=None,
        description="TLS 1.3 cipher suites, in order, such as TLS_AES_256_GCM_SHA384.",
    )
    groups: tuple[str, ...] | None = Field(
        default=None,
        description="Key-exchange groups, in order, such as X25519MLKEM768 or secp256r1.",
    )
    sigalgs: tuple[str, ...] | None = Field(
        default=None,
        description="Signature schemes, such as mldsa65 or ecdsa_secp256r1_sha256.",
    )
    pqc: bool = Field(
        default=False,
        description=(
            "Post-quantum only: TLS 1.3 with ML-KEM key exchange and ML-DSA signatures, and an "
            "ML-DSA client certificate. Outside IEEE 2030.5, which allows TLS 1.2 only; use it "
            "only with a server that supports it."
        ),
    )

    @model_validator(mode="after")
    def _policy_is_valid(self) -> TlsFileConfig:
        """Refuse a TLS policy that is inconsistent, before any connection is tried."""
        policy = self.policy()
        if self.additional_ciphers and (policy.ciphers is not None or policy.pqc):
            other = "ciphers" if policy.ciphers is not None else "pqc"
            raise ValueError(f"tls.additional_ciphers cannot be combined with tls.{other}")
        return self

    def policy(self) -> TlsPolicy:
        """Return the TLS policy these settings name."""
        return TlsPolicy.from_mapping(self.model_dump(), where="tls")


class SubscriptionConfig(_Strict):
    """Subscribe/notify instead of relying on polling alone.

    Off by default: enabling it opens a listening socket for the server's
    notifications, which a deployment should choose rather than inherit.
    """

    enabled: bool = Field(
        default=False,
        description="Subscribe to server resources and receive notifications",
    )
    notification_host: str = Field(
        default="0.0.0.0",
        description="Address the notification listener binds",
    )
    notification_port: int = Field(
        default=10443,
        ge=1,
        le=65535,
        description="Port the notification listener binds",
    )
    notification_external_host: str | None = Field(
        default=None,
        description=(
            "Hostname or IP the server should deliver notifications to -- what goes "
            "into each subscription's notificationURI. Required when enabled: the "
            "bind address is not it, and advertising 0.0.0.0 would subscribe with a "
            "callback no server can reach."
        ),
    )
    notification_client_cert_mode: Literal["off", "warn", "enforce"] = Field(
        default="warn",
        description="How strictly the listener checks the notifying server's client certificate",
    )
    renewal_method: Literal["post", "put"] = Field(
        default="post",
        description=(
            "How a subscription is renewed. 'post' re-POSTs it to its SubscriptionList. "
            "'put' PUTs it to its own href (IEEE 2030.5 Annex A.2.7.2), and POSTs a new "
            "one to the list when the server answers 404 or 405."
        ),
    )
    adopt_existing: bool = Field(
        default=False,
        description=(
            "At startup, take over the subscriptions the server already holds for this "
            "EndDevice with this client's notificationURI, instead of creating new ones. "
            "For a client that takes over from another instance of itself with the same "
            "certificate and notification address."
        ),
    )
    remove_duplicates: bool = Field(
        default=False,
        description=(
            "With adopt_existing, DELETE the further subscriptions of this client's that "
            "the server holds for a resource it adopted. Subscriptions with another "
            "notificationURI are never touched."
        ),
    )
    unsubscribe_on_close: bool = Field(
        default=True,
        description=(
            "DELETE this client's subscriptions when it shuts down. Set false for an "
            "instance that hands over to another instance with the same certificate and "
            "notification address, which adopts them (adopt_existing)."
        ),
    )
    backstop_poll_seconds: float = Field(
        default=900.0,
        gt=0,
        description=(
            "How often a resource with an active subscription is still polled, in case "
            "the server stops notifying while it still lists the subscription. Never "
            "faster than the resource's pollRate."
        ),
    )

    @model_validator(mode="after")
    def _external_host_when_enabled(self) -> SubscriptionConfig:
        """The advertised callback host cannot be guessed, so it must be stated."""
        if self.enabled and not self.notification_external_host:
            raise ValueError(
                "subscription.enabled requires subscription.notification_external_host -- "
                "it becomes the notificationURI the server delivers to"
            )
        return self

    @model_validator(mode="after")
    def _remove_duplicates_needs_adoption(self) -> SubscriptionConfig:
        """Duplicates are found while adopting, so removal has nothing to act on alone."""
        if self.remove_duplicates and not self.adopt_existing:
            raise ValueError(
                "subscription.remove_duplicates requires subscription.adopt_existing: true"
            )
        return self


class TelemetryConfig(_Strict):
    """Reporting each device's measurements and state back to the server.

    On by default: a utility program expects the devices in it to report, and a
    client that registers and then says nothing looks to the server like one
    that has failed. Set ``enabled: false`` for a deployment that should
    observe and dispatch without reporting.

    One switch covers both halves, because they are one conversation with the
    utility: readings mirrored as MirrorUsagePoints, and the DER resources
    (DERCapability, DERSettings, DERStatus, DERAvailability) PUT for each
    device. A server exposing no MirrorUsagePointList disables the readings
    only -- it still expects the DER resources.
    """

    enabled: bool = Field(
        default=True,
        description="Read each configured device on a schedule and report it to the server",
    )
    post_rate_seconds: int = Field(
        default=300,
        gt=0,
        description=(
            "How often each device is read, its readings posted and its DERStatus PUT. "
            "The server's EndDevice.postRate takes precedence when it specifies one."
        ),
    )
    der_capability_poll_rate_seconds: int = Field(
        default=86400,
        gt=0,
        description="How often DERCapability is PUT. Nameplate data, so a day by default.",
    )
    der_settings_poll_rate_seconds: int = Field(
        default=60,
        gt=0,
        description="How often DERSettings is PUT, when it has changed",
    )
    der_resource_put_policy: Literal["periodic", "on_change"] = Field(
        default="periodic",
        description=(
            "When DERCapability and DERSettings are PUT. 'periodic' PUTs them on their "
            "poll rates. 'on_change' PUTs each once, then only when its content changes "
            "(a changed DERCapability also resends DERSettings), and again after a "
            "reconnect from a sustained loss of contact (CSIP G29)."
        ),
    )
    reading_profile: Literal["default", "signed_load_convention", "signed_as_reported"] = Field(
        default="default",
        description=(
            "How MirrorMeterReadings are encoded. 'signed_load_convention' carries the "
            "sign on each value (flowDirection 0) with export and reactive power "
            "injection negative, and adds line-to-line voltage and State of Energy "
            "readings when the device supplies them. 'signed_as_reported' posts real power, "
            "reactive power and power factor with the sign the connector reports, in "
            "mRIDs of its own, omits flowDirection, "
            "registers no energy totals, and sends no readings on a cycle with none. "
            "Applied at startup."
        ),
    )
    power_direction: Literal["default", "net", "split"] = Field(
        default="default",
        description=(
            "How real and reactive power carry their direction under the default "
            "reading profile. 'default' sets flowDirection once, from the sign when the "
            "MirrorUsagePoint is created, and posts magnitudes, so a battery that later "
            "changes direction keeps the first one. 'net' posts flowDirection 4 with the "
            "sign on the value. 'split' posts a Forward (1) and a Reverse (19) reading for "
            "each quantity. Applied at startup."
        ),
    )

    state_file: Path | None = Field(
        default=None,
        description=(
            "A file that keeps the readings registered with the server across restarts. "
            "IEEE 2030.5-2023 10.10.3 rule n) forbids changing a registered ReadingType, "
            "and under the default reading profile a power reading's flowDirection comes "
            "from the sign of its value when it is first registered. With a state file the "
            "client repeats the earlier registration after a restart. Unset, nothing is "
            "kept and each restart registers from the current sign. A relative path is "
            "relative to the configuration file."
        ),
    )

    @model_validator(mode="after")
    def _direction_needs_the_default_profile(self) -> TelemetryConfig:
        if self.power_direction != "default" and self.reading_profile != "default":
            raise ValueError(
                "telemetry.power_direction applies to the default reading profile only; "
                f"{self.reading_profile} already signs every value"
            )
        return self


class LoggingConfig(_Strict):
    """How much the runner says while it works."""

    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    file: Path | None = Field(
        default=None,
        description="Also write to this file. Logs go to stderr regardless.",
    )


class ApiConfig(_Strict):
    """The optional local management API."""

    enabled: bool = False
    host: str = Field(
        default="127.0.0.1",
        description=(
            "Bind address. Loopback by default: the API is unauthenticated, so exposing it "
            "on a routable address makes the client's controls available to that network."
        ),
    )
    port: int = Field(default=8080, ge=1, le=65535)


class ConnectionConfig(_Strict):
    """What to do when the server cannot be reached.

    A client on a gateway is expected to outlive the server's outages, so it
    retries indefinitely by default rather than exiting and relying on
    something else to restart it.
    """

    retry_forever: bool = Field(default=True, description="Keep retrying the initial connection.")
    max_attempts: int = Field(
        default=0,
        ge=0,
        description="Give up after this many attempts. 0 means never, and requires retry_forever.",
    )
    initial_delay_seconds: float = Field(default=5.0, gt=0)
    max_delay_seconds: float = Field(default=300.0, gt=0)
    backoff_factor: float = Field(default=2.0, ge=1.0)


class ClientConfig(_Strict):
    """A complete description of one running client."""

    server: ServerConfig
    tls: TlsFileConfig
    devices: list[Annotated[DeviceConfig, Field(discriminator="type")]] = Field(
        default_factory=list,
        description="The devices this client drives. An empty list monitors without dispatching.",
    )

    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    connection: ConnectionConfig = Field(default_factory=ConnectionConfig)
    telemetry: TelemetryConfig = Field(default_factory=TelemetryConfig)
    subscription: SubscriptionConfig = Field(default_factory=SubscriptionConfig)
    discovery: DiscoveryConfig = Field(default_factory=DiscoveryConfig)
    advertise: AdvertiseConfig = Field(default_factory=AdvertiseConfig)
    history: HistoryConfig = Field(
        default_factory=HistoryConfig,
        description=(
            "Keep an operations history on disk: event lifecycles and responses, "
            "device writes, and measured intervals. On by default; each part can be "
            "switched off, or all of it with `enabled: false`."
        ),
    )

    registration_pins: dict[str, int] = Field(
        default_factory=dict,
        description=(
            "Expected Registration PIN per device LFDI (40 hex characters). When a "
            "device's Registration resource carries a different pIN, the mismatch is "
            "reported at discovery -- the check a utility's registration flow expects."
        ),
    )
    register_on_start: bool = Field(
        default=True,
        description=(
            "Register an EndDevice for this client's own certificate identity if the server "
            "does not already have one. Registering when it does would create a duplicate."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _forwarders_section_was_removed(cls, data: Any) -> Any:
        """Name the removed ``forwarders`` section rather than report an unknown key."""
        if isinstance(data, dict) and "forwarders" in data:
            raise ValueError(
                "the forwarders section was removed: the client no longer publishes "
                "traffic itself. An embedding application attaches observers "
                "(py20305.observers) and publishes the records it receives"
            )
        return data

    @field_validator("registration_pins")
    @classmethod
    def _pins_keyed_by_lfdi(cls, pins: dict[str, int]) -> dict[str, int]:
        """A mistyped key would silently verify nothing."""
        for lfdi in pins:
            if len(lfdi) != 40 or any(c not in "0123456789abcdefABCDEF" for c in lfdi):
                raise ValueError(f"registration_pins key {lfdi!r} is not a 40-hex LFDI")
        return {k.lower(): v for k, v in pins.items()}

    @field_validator("devices")
    @classmethod
    def _reject_duplicate_lfdis(cls, devices: list[Any]) -> list[Any]:
        """Two entries for one device is a configuration error, not a merge.

        The registry keys on LFDI, so a duplicate silently wins over the other
        and the operator sees one of their two devices never being polled.
        """
        seen: set[str] = set()
        for device in devices:
            lfdi = device.lfdi.lower()
            if lfdi in seen:
                raise ValueError(f"duplicate device lfdi {device.lfdi!r}")
            seen.add(lfdi)
        return devices

    @model_validator(mode="after")
    def _a_server_has_to_be_findable(self) -> ClientConfig:
        """Either name a server or leave discovery able to find one.

        With neither, the client has no way to reach anything and would fail
        at the first connect attempt, which reads as an unreachable server
        rather than as the configuration gap it is.
        """
        if self.server.url is None and not self.discovery.enabled:
            raise ValueError(
                "set server.url, or leave discovery.enabled on so the client can "
                "locate a server by DNS-SD query (IEEE 2030.5 §6.9.2)"
            )
        return self

    def resolve_paths(self, base: Path) -> ClientConfig:
        """Return a copy with relative certificate paths resolved against ``base``.

        Relative to the configuration file rather than the working directory,
        so the same deployment works whichever directory it is started from --
        which is not the same directory under systemd as it is by hand.
        """
        tls = self.tls.model_copy(
            update={
                field: (base / value).resolve()
                for field in ("client_cert", "client_key", "ca_cert")
                if not (value := getattr(self.tls, field)).is_absolute()
            }
        )
        logging_config = self.logging
        if logging_config.file is not None and not logging_config.file.is_absolute():
            logging_config = logging_config.model_copy(
                update={"file": (base / logging_config.file).resolve()}
            )

        telemetry = self.telemetry
        if telemetry.state_file is not None and not telemetry.state_file.is_absolute():
            telemetry = telemetry.model_copy(
                update={"state_file": (base / telemetry.state_file).resolve()}
            )

        # A device speaking Modbus over TLS carries its own certificate paths,
        # and they go straight to an SSL context. Resolving only the server's
        # would make the same relative path mean different things depending on
        # which section it appeared in.
        devices = [self._resolve_device_paths(device, base) for device in self.devices]

        return self.model_copy(
            update={
                "tls": tls,
                "logging": logging_config,
                "telemetry": telemetry,
                "devices": devices,
            }
        )

    @staticmethod
    def _resolve_device_paths(device: Any, base: Path) -> Any:
        """Resolve a device's own certificate paths, if it has any."""
        updates = {
            field: str((base / value).resolve())
            for field in ("ca_path", "cert_path", "key_path")
            if (value := getattr(device, field, None)) and not Path(value).is_absolute()
        }
        return device.model_copy(update=updates) if updates else device


def load_config(path: str | Path) -> ClientConfig:
    """Load, parse and validate a configuration file.

    Accepts YAML (``.yaml``/``.yml``) or JSON (``.json``). Certificate paths
    are resolved relative to the file.

    Raises:
        ConfigError: If the file is missing, unparseable, or invalid. The
            message names the file and, for a validation failure, the field --
            an operator reading a startup log should not have to map a
            pydantic traceback back onto their document.
    """
    path = Path(path)
    if not path.is_file():
        raise ConfigError(f"configuration file not found: {path}")

    suffix = path.suffix.lower()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"could not read {path}: {exc}") from exc

    if suffix in _YAML_SUFFIXES:
        raw = _parse_yaml(text, path)
    elif suffix in _JSON_SUFFIXES:
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{path} is not valid JSON: {exc}") from exc
    else:
        known = ", ".join(sorted(_YAML_SUFFIXES | _JSON_SUFFIXES))
        raise ConfigError(
            f"unsupported configuration format {suffix!r} for {path} (expected {known})"
        )

    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must contain a mapping at the top level")

    try:
        config = ClientConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"invalid configuration in {path}:\n{_describe(exc)}") from exc

    return config.resolve_paths(path.parent.resolve())


def _parse_yaml(text: str, path: Path) -> Any:
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - depends on the install
        raise ConfigError(
            f"{path} is YAML, which needs PyYAML. Install it with "
            f"`pip install py20305[cli]`, or use a .json file instead."
        ) from exc

    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc


def _describe(exc: ValidationError) -> str:
    """Render a validation failure as one readable line per bad field."""
    lines = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"]) or "(top level)"
        lines.append(f"  {location}: {error['msg']}")
    return "\n".join(lines)
