"""TelemetryManager for IEEE 2030.5 MirrorUsagePoint posting.

Manages the lifecycle of telemetry posting for DER devices:
- Creates MUP on first metering cycle
- Posts meter readings on subsequent cycles
- Handles 404 recovery by re-creating MUP
- Posts LogEvents when alarm status is non-zero
- PUTs DERAvailability when href is discovered
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any

from py20305._log import get_logger
from py20305.client.errors import Sep2ConnectionError, Sep2ProtocolError
from py20305.client.polling import PollScheduler
from py20305.client.timebase import ServerTimebase
from py20305.connectors.base import ConnectorError
from py20305.connectors.reading import Reading, ReadingIdentity
from py20305.models.sep import MirrorUsagePoint, MirrorUsagePointList
from py20305.readings import (
    DeviceSnapshot,
    DirectConnectorSource,
    MeasurementSource,
    Quality,
)
from py20305.telemetry.checkpoint import (
    CHECKPOINT_VERSION,
    reading_from_dict,
    reading_to_dict,
)
from py20305.telemetry.der_availability import build_der_availability
from py20305.telemetry.log_events import (
    DER_ALARM_NAMES,
    FUNCTION_SET_DER,
    IEEE_2030_5_PEN,
    MAPPED_ALARM_MASK,
    PROFILE_IEEE_2030_5,
    alarm_bits_to_log_events,
    create_log_event_xml,
    extract_alarm_status,
    unmapped_alarm_bits,
)
from py20305.telemetry.mup import (
    DeviceRole,
    PowerDirection,
    ReadingProfile,
    RegisteredReading,
    create_meter_reading_list,
    create_mup,
    mup_mrid,
    plan_registration,
    undeclared_readings,
)
from py20305.xml.serialization import to_xml

if TYPE_CHECKING:
    from py20305.client.http import Sep2Client
    from py20305.connectors.base import BaseConnector
    from py20305.connectors.device_telemetry import DeviceTelemetryEmitter
    from py20305.history.intervals import IntervalHistory

logger = get_logger(__name__)

#: Fastest postRate a server can impose through the MirrorUsagePoint. The rate
#: also sets how often the device is read, so it is held well above the poll-rate
#: minimum. A client that posts faster by its own configuration keeps its rate.
MIN_POST_RATE = 30


def _snapshot_readings(snapshot: DeviceSnapshot) -> list[Reading]:
    """Return the readings in a snapshot, in the order the connector gave them."""
    return [entry.reading for entry in snapshot.entries.values()]


#: Phase codes of a single line; any other phase is a total.
_PER_LINE_PHASES = frozenset({128, 129, 64, 65, 32, 33})


def _total(readings: list[Reading], uom: int) -> float | None:
    """Return the instantaneous total of ``uom`` (W or var) across the device, if read."""
    for reading in readings:
        if (
            reading.uom == uom
            and reading.phase not in _PER_LINE_PHASES
            and reading.kind == 37
            and reading.data_qualifier == 12
            and reading.flow_direction in (None, 4)
        ):
            return reading.value
    return None


@dataclass
class DeviceTelemetryState:
    """Per-device telemetry tracking state."""

    lfdi: str
    mup_posted: bool = False
    mup_href: str | None = None
    #: MirrorMeterReadings the last successful MUP POST registered, by mRID.
    #: Kept across a 400/404 reset so the re-created MUP still registers
    #: readings absent that cycle, with the ReadingTypes the server holds.
    registered: dict[bytes, RegisteredReading] = field(default_factory=dict)
    #: mRIDs of a re-POST the server refused with a 4xx. Not retried until the
    #: registration changes again or the process restarts; a 5xx or a
    #: connection error is retried every cycle.
    rejected_registration: frozenset[bytes] | None = None
    #: The connector's declared readings the last successful MUP POST was built
    #: from (SIGNED_AS_REPORTED). Readings outside it are not posted, since the
    #: MUP holds no ReadingType for them (Rule h.3).
    registered_declaration: frozenset[ReadingIdentity] | None = None
    #: Returned-but-undeclared readings last warned about, so the warning is
    #: repeated only when that set changes.
    warned_undeclared: frozenset[ReadingIdentity] = frozenset()
    post_rate: int = 300
    #: postRate read back from the created MUP (B.17.1). It outranks the
    #: ``post_rate`` a later ``start_metering`` passes in, since the MUP is
    #: not re-POSTed and its rate is not read back again.
    server_post_rate: int | None = None
    log_event_list_href: str | None = None
    der_availability_href: str | None = None
    log_event_id_counter: int = 0
    #: Last alarm bitmap seen from the connector. LogEvents are posted on
    #: TRANSITION (CSIP s4.6.3: alarms and their return-to-normal messages are
    #: reported "as they occur"), so a persisting alarm isn't re-posted every
    #: metering cycle and a cleared bit still produces its RTN event.
    last_alarm_status: int = 0
    posted_log_events: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=20))
    # Set when the server rejects a MUP / readings POST with 403 Forbidden
    # (a conformant server enforces IEEE 2030.5-2023 §10.11.3 Rule e: only the MUP's
    # creator may POST to it). Retrying with the same LFDI cannot make the
    # request succeed -- something external must change (server admin clears
    # state, the operator restarts metering with a different identity, etc.).
    # While ``telemetry_blocked`` is set, the metering cycle skips POST
    # attempts to avoid quietly hammering an unaccepting server.
    #
    # Sticky-flag invariants:
    # * Idempotent ``TelemetryManager.start_metering(lfdi=...)`` calls (a
    #   no-op restart from config reload, etc.) PRESERVE the block. The
    #   carry-over in ``start_metering`` copies ``telemetry_blocked`` /
    #   ``blocked_reason`` from any existing state for this LFDI; otherwise
    #   a re-call would clear the block and resume hammering.
    # * Process restart clears the block (the in-memory state is gone).
    # * ``stop_metering(lfdi)`` followed by ``start_metering(lfdi, ...)``
    #   clears the block. ``stop_metering`` removes the device entry
    #   entirely, so the next ``start_metering`` finds no existing state
    #   to inherit from and defaults to ``telemetry_blocked=False``. This
    #   is the documented recovery path for an operator who has fixed the
    #   server-side identity issue.
    telemetry_blocked: bool = False
    blocked_reason: str | None = None
    #: What the device measures. Sets the MUP roleFlags and the sign of W and var
    #: under SIGNED_LOAD_CONVENTION, and a meter posts no LogEvents and no
    #: DERAvailability.
    role: DeviceRole = DeviceRole.DER
    revenue_quality: bool = False
    #: LFDI of the EndDevice the MUP is posted under, when not the device's own.
    #: The mRIDs still derive from ``lfdi``.
    mirror_lfdi: str | None = None

    @property
    def posted_under(self) -> str:
        """Return the LFDI of the EndDevice this device's MUP is posted under."""
        return self.mirror_lfdi or self.lfdi


class TelemetryManager:
    """Manages telemetry posting for all devices.

    The manager handles the full MUP lifecycle:
    1. On first metering cycle, creates and POSTs the MUP
    2. On subsequent cycles, POSTs meter reading updates
    3. On 404 response, resets state to re-create MUP

    Additionally, on each cycle (after the MUP/readings stage):
    4. POSTs LogEvent if alarm status is non-zero
    5. PUTs DERAvailability if href is discovered

    Each posting stage is independently error-handled so failures
    don't cascade across posting types.

    LFDI keys are normalized to lowercase to avoid case mismatch bugs.
    """

    def __init__(
        self,
        client: Sep2Client,
        mup_list_href: str | Callable[[], str],
        connector_resolver: Callable[[str], BaseConnector | Awaitable[BaseConnector]],
        is_provisioned: Callable[[str], bool] | None = None,
        source: MeasurementSource | None = None,
        device_telemetry: DeviceTelemetryEmitter | None = None,
        reading_profile: ReadingProfile = ReadingProfile.DEFAULT,
        interval_history: IntervalHistory | None = None,
        power_direction: PowerDirection = PowerDirection.DEFAULT,
        site_interval_history: IntervalHistory | None = None,
    ) -> None:
        """Initialize the TelemetryManager.

        Args:
            client: IEEE 2030.5 HTTP client
            mup_list_href: Server path for MirrorUsagePointList, or a callable
                returning it. Pass a callable when the path can change under
                you -- rediscovery after an upstream restart moves it, and a
                snapshot would keep posting where the server no longer serves.
            is_provisioned: Optional gate. When set, the metering cycle posts a
                device's MirrorUsagePoint/readings only if ``is_provisioned(lfdi)``
                returns True (e.g. the LFDI is in the server's EndDeviceList).
                ``lfdi`` is the LFDI the MUP is posted under, which for a site
                meter is the site's EndDevice rather than the meter's own.
                Re-checked each cycle, so mirroring starts/stops as the device is
                provisioned/removed. ``None`` (default) mirrors every device.
            connector_resolver: Callback to resolve LFDI -> connector.
                May be either sync (``Callable[[str], BaseConnector]``)
                or async (``Callable[[str], Awaitable[BaseConnector]]``);
                the metering cycle awaits the result iff it's awaitable.
                Async resolvers are preferred so first-touch construction
                of a real Modbus connector can offload its scan +
                readiness retries to a worker thread instead of blocking
                the event loop (see ``_aresolve_connector``
                on the client).
            source: Where measurements come from. Omitted, the manager reads
                the connector directly on every cycle, which is correct for a
                deployment with one upstream interface. A host application serving
                several passes a store-backed source instead, so the metering
                cycle and a concurrent management-API request collapse onto one
                device poll -- the manager does not know which it was given.
            device_telemetry: Reports each device read to the monitoring
                system. Covers the LogEvent-cycle status and availability
                reads this manager issues itself, and — when no ``source`` is
                passed — the metering reads of the source constructed here; a
                caller passing its own ``source`` configures that source's
                reporting there instead. Optional and disabled by default.
            reading_profile: How MirrorMeterReadings are encoded, for every
                device. Fixed for the manager's lifetime: a change of profile
                changes units and sign on existing mRIDs, so it is a restart.
            interval_history: Integrates each reading, and each available-power
                reading, into the operations history. Optional.
            power_direction: How W and var carry their direction under the
                DEFAULT reading profile. Fixed for the manager's lifetime, like
                the profile.
            site_interval_history: Integrates each site meter's readings into
                the site series of the operations history, apart from the
                devices. Optional.
        """
        self._client = client
        self._reading_profile = reading_profile
        self._power_direction = power_direction
        # Server timebase for telemetry timestamp defaults. isinstance guard
        # keeps AsyncMock clients in tests (whose .timebase is a Mock)
        # falling back to an identity timebase; production Sep2Client always
        # carries the real shared instance.
        tb = getattr(client, "timebase", None)
        self._timebase = tb if isinstance(tb, ServerTimebase) else ServerTimebase()
        #: Read through a callable when one is given, because an upstream
        #: restart makes the client rediscover its resource paths and the
        #: MirrorUsagePointList can move. A snapshot taken at construction
        #: would keep posting to the path the server no longer serves.
        self._mup_list_href_source = (
            mup_list_href if callable(mup_list_href) else (lambda: mup_list_href)
        )
        self._resolve_connector = connector_resolver
        self._is_provisioned = is_provisioned
        # Held for the status/availability reads this manager issues itself;
        # the metering-poll reads reach it only through the source built here,
        # and a caller supplying its own `source` wires it there.
        self._telemetry = device_telemetry
        self._source = source or DirectConnectorSource(
            connector_resolver, telemetry=device_telemetry
        )
        self._devices: dict[str, DeviceTelemetryState] = {}
        #: Registrations restored from a checkpoint, by device LFDI, for a device
        #: that has not been started yet.
        self._restored: dict[str, dict[bytes, RegisteredReading]] = {}
        self._on_registration_change: Callable[[], None] | None = None
        self._scheduler = PollScheduler()
        self._intervals = interval_history
        self._site_intervals = site_interval_history

    # One keyword per DeviceTelemetryState setting.
    def start_metering(  # pylint: disable=too-many-arguments
        self,
        lfdi: str,
        post_rate: int,
        log_event_list_href: str | None = None,
        der_availability_href: str | None = None,
        *,
        role: DeviceRole = DeviceRole.DER,
        revenue_quality: bool = False,
        mirror_lfdi: str | None = None,
    ) -> None:
        """Start metering loop for a device.

        Args:
            lfdi: Device LFDI
            post_rate: Posting interval in seconds
            log_event_list_href: Server path for LogEventList POST
            der_availability_href: Server path for DERAvailability PUT
            role: What the device measures (see :class:`DeviceRole`). It sets
                the sign of W and var under SIGNED_LOAD_CONVENTION. A meter
                posts no LogEvents and no DERAvailability.
            revenue_quality: Set isRevenueQuality in the MUP roleFlags.
            mirror_lfdi: LFDI of the EndDevice to post the MUP under, when not
                the device's own. The mRIDs still derive from ``lfdi``.
        """
        lfdi_norm = lfdi.lower()
        existing = self._devices.get(lfdi_norm)
        new_state = DeviceTelemetryState(
            lfdi=lfdi_norm,
            post_rate=post_rate,
            log_event_list_href=log_event_list_href,
            der_availability_href=der_availability_href,
            role=role,
            revenue_quality=revenue_quality,
            mirror_lfdi=mirror_lfdi.lower() if mirror_lfdi else None,
        )
        if existing is not None:
            # Preserve MUP state from a previous metering session so we
            # don't re-POST a MirrorUsagePoint that the server already
            # knows about.
            if existing.mup_posted:
                new_state.mup_posted = existing.mup_posted
                new_state.mup_href = existing.mup_href
                new_state.registered = existing.registered
                new_state.registered_declaration = existing.registered_declaration
                new_state.warned_undeclared = existing.warned_undeclared
                new_state.rejected_registration = existing.rejected_registration
                if existing.server_post_rate is not None:
                    new_state.server_post_rate = existing.server_post_rate
                    new_state.post_rate = existing.server_post_rate
                new_state.log_event_id_counter = existing.log_event_id_counter
            # Alarm-transition state is independent of MUP registration, so it
            # carries over unconditionally: an idempotent start_metering (config
            # reload) must not re-announce alarms that are already active.
            new_state.last_alarm_status = existing.last_alarm_status
            # Preserve the Rule e block across an idempotent start_metering
            # call (e.g. config reload, a host application starting device telemetry
            # re-running for an already-started device). Without this carry-
            # over, a re-call of start_metering would silently clear the
            # block and resume hammering an unaccepting server. The
            # documented recovery path is stop_metering -> start_metering:
            # stop_metering removes the device entry entirely, so the
            # second start_metering finds no `existing` to inherit from
            # and the new state defaults to telemetry_blocked=False.
            new_state.telemetry_blocked = existing.telemetry_blocked
            new_state.blocked_reason = existing.blocked_reason
        if not new_state.registered and lfdi_norm in self._restored:
            new_state.registered = dict(self._restored[lfdi_norm])
        self._devices[lfdi_norm] = new_state
        # The planner acquires on this cadence; the metering cycle reads what
        # it stored. Declared as post_rate so a default deployment sees the
        # same device poll rate it did before acquisition was decoupled.
        self._source.declare(lfdi_norm, float(new_state.post_rate))
        callback: Callable[[], Awaitable[None]] = partial(self._metering_cycle, lfdi_norm)
        self._scheduler.schedule(
            f"metering_{lfdi_norm}",
            new_state.post_rate,
            callback,
        )
        logger.info(
            "Started metering for device %s at %ds interval", lfdi_norm[:8], new_state.post_rate
        )

    def stop_metering(self, lfdi: str) -> None:
        """Stop metering for a device.

        Args:
            lfdi: Device LFDI
        """
        lfdi_norm = lfdi.lower()
        if lfdi_norm in self._devices:
            del self._devices[lfdi_norm]
            self._source.release(lfdi_norm)
            # Scheduler will handle task cleanup on next cancel_all

    async def _read(self, connector: Any, method: str, lfdi: str) -> dict[str, Any]:
        """Read one resource off a device, reporting it to the monitoring system.

        These reads run on every metering cycle and do not pass through the
        measurement source, so without this they are routine client-initiated
        southbound traffic a monitoring system never sees. Mirrors
        ``DerResourceManager._read``.

        Args:
            connector: The device connector to read from.
            method: The connector method to call, e.g. ``"fetch_status"``.
            lfdi: The device's LFDI, for attribution.

        Returns:
            Whatever the connector returned, unchanged.
        """
        values = await getattr(connector, method)()
        if self._telemetry is not None and isinstance(values, dict):
            self._telemetry.record_read(
                lfdi, values, connector=connector, lfdi=lfdi, resource=method.removeprefix("fetch_")
            )
        return values  # type: ignore[no-any-return]

    async def _metering_cycle(self, lfdi: str) -> None:
        """Single metering cycle: MUP/readings, then LogEvent and DERAvailability.

        Each posting stage is independently try/excepted so failures in one
        don't prevent the others from executing.
        """
        state = self._devices.get(lfdi)
        if state is None:
            logger.warning("Metering cycle for unknown device %s", lfdi[:8])
            return

        # Server enforced Rule e and rejected this device's POST. The blocked
        # flag is sticky -- retrying with the same LFDI can't recover, so we
        # short-circuit here rather than hammering the server every cycle.
        # The diagnostics entry that set the flag is the operator-visible
        # signal; the per-cycle log here stays at debug to avoid log spam.
        if state.telemetry_blocked:
            logger.debug(
                "Telemetry cycle skipped for %s (blocked: %s)",
                state.lfdi[:8],
                state.blocked_reason or "unspecified",
            )
            return

        # only_mirror_discovered_devices gate: skip mirroring a device that the
        # server hasn't provisioned (not in its EndDeviceList). Re-checked each
        # cycle, so it starts automatically once the device is provisioned. The
        # EndDevice that has to be listed is the one the MUP is posted under.
        if self._is_provisioned is not None and not self._is_provisioned(state.posted_under):
            logger.debug(
                "Metering cycle for %s skipped: %s not in the server's "
                "EndDeviceList (only_mirror_discovered_devices)",
                state.lfdi[:8],
                state.posted_under[:8],
            )
            return

        logger.debug(
            "Metering cycle for %s: mup_posted=%s, mup_href=%s",
            state.lfdi[:8],
            state.mup_posted,
            state.mup_href,
        )

        connector_name = "unknown"
        try:
            # First-touch construction can block (Modbus scan + retries);
            # the async resolver path offloads that to a worker thread on
            # the first call and short-circuits on subsequent cycles
            # . Sync resolvers are still accepted for backward
            # compat with embedded callers that wire in a custom callback.
            # Still resolved here for the LogEvent and DERAvailability stages,
            # which read the connector directly.
            result = self._resolve_connector(lfdi)
            connector = await result if inspect.isawaitable(result) else result
            connector_name = type(connector).__name__
        except Exception as e:
            self._report_acquisition_failure(lfdi, connector_name, e)
            return

        # The source decides whether that costs a device read. Freshness comes
        # back already resolved against whatever demand it knows about, so the
        # cycle below reasons about quality without knowing the cadence.
        #
        # The source resolves the connector itself rather than being handed the
        # one resolved above: taking a pre-resolved connector would put the
        # southbound object back into an interface whose whole purpose is to
        # keep it out. That costs a second resolver call per cycle, which is a
        # cache hit for any memoizing resolver -- the documented requirement on
        # both this source and AcquisitionService.
        snapshot = await self._source.read(lfdi)

        if snapshot.last_success is None:
            # Never read successfully -- there is no value to post, not even a
            # stale one. Distinct from comm-lost with history, which does post.
            self._report_acquisition_failure(lfdi, connector_name, snapshot.error)
            return

        if snapshot.quality is not Quality.GOOD:
            # Keep posting. MUP.013/014 are replace-on-receipt, so
            # omitting leaves the pre-outage value live on the server with no
            # staleness marker -- the fabrication that flagging avoids.
            self._report_acquisition_failure(lfdi, connector_name, snapshot.error)

        readings = _snapshot_readings(snapshot)
        # The acquisition instant, carried into the server timebase rather
        # than read from it. A second now() call would reintroduce post time.
        acquired_at = int(snapshot.last_success + self._timebase.offset())
        stale = snapshot.quality is not Quality.GOOD
        self._keep_interval(lfdi, snapshot.last_success + self._timebase.offset(), readings, stale)

        # Stage 1: MUP creation or meter readings
        if not state.mup_posted:
            await self._post_mup(state, readings, snapshot.declared_readings)
        else:
            self._warn_undeclared(state, readings)
            if self._registration_grew(state, readings):
                # A reading first supplied after the MUP was posted needs its
                # ReadingType registered before readings for it are posted
                # (Rule h.2); without it the server answers 400 (Rule h.3).
                await self._post_mup(state, readings)
            refused = await self._post_cycle_readings(state, readings, acquired_at, stale)
            if refused:
                # The server no longer knows this MUP. Create it again and post
                # the same readings now, rather than losing this cycle's and
                # the next one's. Only one re-POST is made: a second refusal
                # resets the state and leaves the retry to the next cycle,
                # as does a failed re-POST.
                await self._post_mup(state, readings, snapshot.declared_readings)
                if state.mup_posted:
                    await self._post_cycle_readings(state, readings, acquired_at, stale)

        # A meter has no DER alarms and no DER availability.
        if state.role is not DeviceRole.DER:
            return

        # Stage 2: LogEvent POST (alarm-driven)
        await self._post_log_event(state, connector)

        # Stage 3: DERAvailability PUT
        await self._put_der_availability(state, connector)

    async def _post_cycle_readings(
        self,
        state: DeviceTelemetryState,
        readings: list[Reading],
        acquired_at: int,
        stale: bool,
    ) -> bool:
        """POST one cycle's readings; return True when the server refused the MUP.

        Post cadence, not acquisition cadence -- see create_meter_reading_list.
        The planner may read sooner (a tighter consumer) or much later (a device
        in backoff); the next POST is the one thing we can promise. The time is
        taken here, after any re-POST of the MUP, whose readback may have
        changed ``post_rate``.
        """
        next_update = int(self._timebase.now()) + state.post_rate
        return await self._post_readings(
            state,
            readings,
            timestamp=acquired_at,
            next_update_time=next_update,
            stale=stale,
        )

    def _history_for(self, lfdi: str) -> IntervalHistory | None:
        """Return the interval history a device's readings go to.

        A site meter's readings go to the site series, kept apart from the
        devices so a premises total is never summed with the devices behind it.
        """
        state = self._devices.get(lfdi)
        if state is not None and state.role is DeviceRole.SITE_METER:
            return self._site_intervals
        return self._intervals

    def _keep_interval(self, lfdi: str, at: float, readings: list[Reading], stale: bool) -> None:
        """Integrate one reading into the interval history. Never raises.

        A stale reading is not integrated: it repeats an old value, and holding
        it would count energy nobody measured. It ends the hold on the last
        good reading instead.
        """
        history = self._history_for(lfdi)
        if history is None:
            return
        try:
            if stale:
                history.interrupt(lfdi)
            else:
                history.observe(lfdi, at, {"W": _total(readings, 38), "Var": _total(readings, 63)})
        except Exception:
            logger.debug("Interval history failed for %s", lfdi[:8], exc_info=True)

    def _report_acquisition_failure(
        self, lfdi: str, connector_name: str, error: Exception | None
    ) -> None:
        """Report a failed monitoring acquisition to diagnostics.

        Kept here rather than in the store layer so the operator-facing
        identity (source, dedup key, wording) stays with the consumer that
        cares about it -- the management API describes the same failure
        differently.
        """
        # The device could not be read, so its last reading stops counting:
        # holding it across the failure would report energy nobody measured.
        history = self._history_for(lfdi)
        if history is not None:
            try:
                history.interrupt(lfdi)
            except Exception:
                logger.debug("Interval history failed for %s", lfdi[:8], exc_info=True)
        if error is None:
            return

        from py20305.diagnostics import report

        details = {"lfdi": lfdi, "connector": connector_name, "error": str(error)}
        if isinstance(error, ConnectorError | OSError):
            report(
                "warnings",
                f"Connector unreachable for {lfdi[:8]} ({connector_name}): {error}",
                source="telemetry",
                dedup_key=f"telemetry:{lfdi}:connector_unreachable",
                details=details,
            )
        else:
            report(
                "warnings",
                f"Failed to fetch monitoring for {lfdi[:8]} from {connector_name}: {error}",
                source="telemetry",
                dedup_key=f"telemetry:{lfdi}:fetch_monitoring",
                details=details,
                exc_info=error,
            )

    async def _post_mup(
        self,
        state: DeviceTelemetryState,
        readings: list[Reading],
        declared: frozenset[ReadingIdentity] | None = None,
    ) -> None:
        """POST MUP to server, track location and server-preferred postRate.

        The first POST of a device's MUP posts no readings that cycle; they
        begin on the next one. A re-POST, made when the registered set grows or
        when the server refused the cycle's readings with 400 or 404, is followed
        by that cycle's readings.

        IEEE B.17.1: The server MAY modify postRate to indicate its preferred
        posting rate. We read back the created MUP to honour the server's rate.
        """
        plan = plan_registration(
            state.lfdi,
            readings,
            profile=self._reading_profile,
            power_direction=self._power_direction,
            registered=state.registered,
            declared=declared,
        )
        mup = create_mup(
            state.lfdi,
            readings,
            state.post_rate,
            profile=self._reading_profile,
            registered=state.registered,
            power_direction=self._power_direction,
            role=state.role,
            revenue_quality=state.revenue_quality,
            device_lfdi=state.posted_under,
            declared=declared,
        )
        body = to_xml(mup, profile=self._client.profile)

        try:
            location = await self._client.post_bytes(self._mup_list_href_source(), body)
            first_registration = not state.registered
            registration_changed = plan.keys() != state.registered.keys()
            state.mup_posted = True
            state.registered = plan
            state.registered_declaration = declared
            state.rejected_registration = None
            if first_registration:
                self._warn_registered_from_sign(state)
            if registration_changed:
                self._registration_changed()

            if location:
                state.mup_href = location
                logger.debug("MUP posted for %s, location: %s", state.lfdi[:8], location)
                await self._readback_post_rate(state, location)
            else:
                logger.debug("MUP posted for %s, no location header", state.lfdi[:8])
        except Sep2ProtocolError as e:
            if state.mup_posted and 400 <= e.status_code < 500:
                # A re-POST of a MUP this LFDI already created. The server
                # refused the new registration, not the device -- a 403 too,
                # which here is not the Rule e block below -- so the registered
                # readings keep posting and this registration is not retried.
                state.rejected_registration = frozenset(plan)
            elif e.status_code == 403:
                # IEEE 2030.5-2023 §10.11.3 Rule e + a.4: the body's mRID
                # already exists on the server and is owned by a different
                # LFDI. The server treats this as a duplicate-mRID re-POST
                # from a non-creator and refuses. Same blocking semantics
                # as the readings 403 -- retry can't help.
                from py20305.diagnostics import report

                state.telemetry_blocked = True
                state.blocked_reason = (
                    f"403 Forbidden on POST {self._mup_list_href_source()} -- the MUP "
                    "mRID already exists on the server under a different "
                    "creator LFDI (Rule e). Manual intervention required."
                )
                report(
                    "errors",
                    (
                        f"Telemetry blocked for {state.lfdi[:8]}: server returned "
                        f"403 Forbidden on initial POST {self._mup_list_href_source()}. "
                        "The MUP's mRID is already owned by a different LFDI on "
                        "the server (per IEEE 2030.5-2023 §10.11.3 Rule e). "
                        "Subsequent metering cycles will skip until restarted."
                    ),
                    source="telemetry",
                    dedup_key=f"telemetry:{state.lfdi}:rule_e_blocked",
                    details={
                        "lfdi": state.lfdi,
                        "op": "mup_post",
                        "mup_list_href": self._mup_list_href_source(),
                        "status_code": 403,
                        "error": str(e),
                    },
                )
                return
            from py20305.client.errors import compat_hint_suffix
            from py20305.diagnostics import report

            hint = compat_hint_suffix(e, self._client.profile)
            report(
                "warnings",
                (
                    f"Failed to POST MUP for {state.lfdi[:8]}: "
                    f"status={e.status_code}, error={e}{hint}"
                ),
                source="telemetry",
                dedup_key=f"telemetry:{state.lfdi}:mup_post",
                details={
                    "lfdi": state.lfdi,
                    "op": "mup_post",
                    "status_code": e.status_code,
                    "error": str(e),
                },
            )
        except Sep2ConnectionError as e:
            from py20305.diagnostics import report

            report(
                "warnings",
                f"Server unreachable posting MUP for {state.lfdi[:8]}: {e}",
                source="telemetry",
                dedup_key=f"telemetry:{state.lfdi}:mup_post",
                details={"lfdi": state.lfdi, "op": "mup_post", "error": str(e)},
            )
        except Exception as e:
            from py20305.diagnostics import report

            report(
                "warnings",
                f"Unexpected error posting MUP for {state.lfdi[:8]}: {e}",
                source="telemetry",
                dedup_key=f"telemetry:{state.lfdi}:mup_post",
                details={"lfdi": state.lfdi, "op": "mup_post", "error": str(e)},
                exc_info=True,
            )

    def _warn_registered_from_sign(self, state: DeviceTelemetryState) -> None:
        """Warn once when the default profile registered from the current sign.

        The flowDirection of a power reading comes from the sign of its value
        under the default profile. With no saved registration to repeat, a
        device that registered earlier with another sign now registers with this
        one, and IEEE 2030.5-2023 section 10.10.3 rule n) forbids the server's
        ReadingType from changing.
        """
        if (
            self._reading_profile is ReadingProfile.DEFAULT
            and self._power_direction is PowerDirection.DEFAULT
            and state.lfdi not in self._restored
        ):
            logger.warning(
                "No saved registration for %s: its ReadingTypes are registered from the "
                "current sign of each value and may differ from an earlier registration. "
                "Set telemetry.state_file to keep registrations across restarts.",
                state.lfdi[:8],
            )

    def set_on_registration_change(self, callback: Callable[[], None] | None) -> None:
        """Call ``callback`` after a MUP POST registered a different set of readings.

        Use it to store :meth:`to_checkpoint`. An exception the callback raises
        is logged and does not stop the metering cycle.
        """
        self._on_registration_change = callback

    def _registration_changed(self) -> None:
        if self._on_registration_change is None:
            return
        try:
            self._on_registration_change()
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("the registration checkpoint callback failed")

    def to_checkpoint(self) -> dict[str, Any]:
        """Return the registered readings of every device as JSON-safe data.

        Store it and hand it to :meth:`restore_from_checkpoint` after a restart,
        so the readings register again with the ReadingTypes the server holds.
        """
        devices: dict[str, dict[bytes, RegisteredReading]] = {
            lfdi: dict(registered) for lfdi, registered in self._restored.items()
        }
        for lfdi, state in self._devices.items():
            if state.registered:
                devices[lfdi] = dict(state.registered)
        return {
            "version": CHECKPOINT_VERSION,
            "reading_profile": self._reading_profile.value,
            "power_direction": self._power_direction.value,
            "devices": [
                {
                    "lfdi": lfdi,
                    "mup_mrid": mup_mrid(lfdi).hex(),
                    "readings": [reading_to_dict(r) for r in registered.values()],
                }
                for lfdi, registered in sorted(devices.items())
                if registered
            ],
        }

    def restore_from_checkpoint(self, data: Any) -> int:
        """Load registrations from :meth:`to_checkpoint` data; return how many devices.

        Anything that cannot be used is ignored with a warning: data of another
        version or shape, a checkpoint written under another reading profile or
        power direction, and any device or reading that does not parse. A device
        already started with registrations of its own keeps them.
        """
        if not isinstance(data, dict) or data.get("version") != CHECKPOINT_VERSION:
            logger.warning(
                "Ignoring the telemetry checkpoint: it is not version %d data", CHECKPOINT_VERSION
            )
            return 0
        if (
            data.get("reading_profile") != self._reading_profile.value
            or data.get("power_direction") != self._power_direction.value
        ):
            logger.warning(
                "Ignoring the telemetry checkpoint: it was written under reading_profile "
                "%r and power_direction %r, not %r and %r",
                data.get("reading_profile"),
                data.get("power_direction"),
                self._reading_profile.value,
                self._power_direction.value,
            )
            return 0
        entries = data.get("devices")
        if not isinstance(entries, list):
            logger.warning("Ignoring the telemetry checkpoint: devices is not a list")
            return 0
        restored = 0
        for entry in entries:
            try:
                lfdi, registered = self._parse_device(entry)
            except ValueError as exc:
                logger.warning("Ignoring a device in the telemetry checkpoint: %s", exc)
                continue
            self._restored[lfdi] = registered
            state = self._devices.get(lfdi)
            if state is not None and not state.registered:
                state.registered = dict(registered)
            restored += 1
        return restored

    @staticmethod
    def _parse_device(entry: Any) -> tuple[str, dict[bytes, RegisteredReading]]:
        if not isinstance(entry, dict):
            raise ValueError("a device entry must be an object")
        lfdi = entry.get("lfdi")
        if not isinstance(lfdi, str) or len(lfdi) != 40:
            raise ValueError("lfdi must be 40 hex characters")
        try:
            lfdi = lfdi.lower()
            expected = mup_mrid(lfdi).hex()
        except ValueError as exc:
            raise ValueError("lfdi must be 40 hex characters") from exc
        if entry.get("mup_mrid") != expected:
            raise ValueError(f"the MirrorUsagePoint mRID does not belong to {lfdi[:8]}")
        readings = entry.get("readings")
        if not isinstance(readings, list):
            raise ValueError("readings must be a list")
        registered: dict[bytes, RegisteredReading] = {}
        for item in readings:
            try:
                reading = reading_from_dict(item)
            except ValueError as exc:
                logger.warning(
                    "Ignoring a reading of %s in the telemetry checkpoint: %s", lfdi[:8], exc
                )
                continue
            registered[reading.mrid] = reading
        if not registered:
            raise ValueError(f"no usable readings for {lfdi[:8]}")
        return lfdi, registered

    def _registration_grew(self, state: DeviceTelemetryState, readings: list[Reading]) -> bool:
        """Return whether this cycle supplies a reading the posted MUP did not register.

        A re-POST repeats every registered ReadingType unchanged (see
        :func:`~py20305.telemetry.mup.plan_registration`), so it never changes
        a ReadingType the server holds (Rule n).
        """
        plan = plan_registration(
            state.lfdi,
            readings,
            profile=self._reading_profile,
            power_direction=self._power_direction,
            registered=state.registered,
            declared=state.registered_declaration,
        )
        if frozenset(plan) == state.rejected_registration:
            return False
        return plan.keys() != state.registered.keys()

    def _warn_undeclared(self, state: DeviceTelemetryState, readings: list[Reading]) -> None:
        """Warn when the connector returns readings it did not declare.

        They are not posted -- the MUP holds no ReadingType for them -- which a
        connector author would otherwise discover only from a missing series.
        Repeated only when the set changes, not every cycle.
        """
        declared = state.registered_declaration
        if self._reading_profile is not ReadingProfile.SIGNED_AS_REPORTED or declared is None:
            return
        undeclared = undeclared_readings(readings, declared)
        if undeclared and undeclared != state.warned_undeclared:
            logger.warning(
                "Readings %s for %s are not declared by its connector and are not posted; "
                "add them to declared_readings() to register them",
                ", ".join(sorted(repr(identity) for identity in undeclared)),
                state.lfdi[:8],
            )
        state.warned_undeclared = undeclared

    async def _readback_post_rate(
        self,
        state: DeviceTelemetryState,
        mup_href: str,
    ) -> None:
        """GET the created MUP and adopt server-preferred postRate if changed."""
        try:
            mup = await self._client.get(mup_href, MirrorUsagePoint)
        except Exception:
            logger.warning(
                "Could not read back MUP postRate for %s; posting every %ds",
                state.lfdi[:8],
                state.post_rate,
            )
            return
        if mup.post_rate is None or mup.post_rate <= 0:
            return
        # The adopted rate also sets how often the device is read, so a server
        # cannot push it below MIN_POST_RATE: a device behind a slow serial link
        # is the thing least able to absorb a server asking for one post a
        # second. The floor never rises above the rate this client posted with,
        # so a server echoing a client's own short rate is agreeing with it.
        floor = min(MIN_POST_RATE, state.post_rate)
        rate = max(floor, mup.post_rate)
        if rate != mup.post_rate:
            logger.warning(
                "Server postRate for %s is %d s; posting every %d s, the minimum",
                state.lfdi[:8],
                mup.post_rate,
                rate,
            )
        state.server_post_rate = rate
        if rate == state.post_rate:
            return
        logger.info(
            "Server adjusted postRate for %s: %d -> %d",
            state.lfdi[:8],
            state.post_rate,
            rate,
        )
        state.post_rate = rate
        # Readings are both acquired and posted on this cadence; changing
        # only state.post_rate would leave both running at the old rate.
        self._source.declare(state.lfdi, float(rate))
        self._scheduler.set_interval(f"metering_{state.lfdi}", rate)

    async def _post_readings(
        self,
        state: DeviceTelemetryState,
        readings: list[Reading],
        *,
        timestamp: int | None = None,
        next_update_time: int | None = None,
        stale: bool = False,
    ) -> bool:
        """POST meter readings to MUP location.

        ``timestamp`` is the acquisition instant in the server timebase.
        Defaults to post time only for callers that have no acquisition to
        cite, which after the poll planner is just tests.

        Returns True when the server answered 400 or 404, in which case the
        MUP state is reset and the caller may re-POST the MUP.
        """
        # Discover MUP href if not known
        if not state.mup_href:
            state.mup_href = await self._discover_mup_href(state)

        if not state.mup_href:
            logger.warning("No MUP href for %s, cannot post readings", state.lfdi[:8])
            return False

        reading_list = create_meter_reading_list(
            state.lfdi,
            readings,
            timestamp=int(self._timebase.now()) if timestamp is None else timestamp,
            post_rate=state.post_rate,
            next_update_time=next_update_time,
            stale=stale,
            profile=self._reading_profile,
            registered=state.registered,
            power_direction=self._power_direction,
            role=state.role,
            declared=state.registered_declaration,
        )
        if self._reading_profile is ReadingProfile.SIGNED_AS_REPORTED and not (
            reading_list.mirror_meter_reading
        ):
            # A device with nothing to report this cycle (an EV charger with no
            # vehicle plugged in, say) sends nothing rather than an empty list
            # (CSIP G27: data a DER cannot provide SHALL not be sent).
            logger.debug("No readings for %s this cycle, skipping POST", state.lfdi[:8])
            return False
        body = to_xml(reading_list, profile=self._client.profile)

        try:
            await self._client.post_bytes(state.mup_href, body)
            logger.debug("Readings posted for %s", state.lfdi[:8])
        except Sep2ProtocolError as e:
            if e.status_code in (400, 404):
                # 404: MUP was deleted by server, reset state to recreate.
                # 400: server rejected the readings POST. The new IEEE
                # 2030.5-2023 §10.11.3 Rule h.3 enforcement on /mup/{N}
                # produces 400 in two scenarios we can recover from:
                # (a) version skew -- server upgraded ahead of a client
                # that still uses unstable mRIDs; (b) server lost
                # /upt/{N}/mr state while /mup/{N} survived. Both recover
                # via re-POST /mup, which goes through Rule a.4 and rebuilds
                # /upt/{N}/mr from the readings loop. We don't know for
                # sure that 400 means "stale state" (it could also be a
                # malformed body) but the recovery cost is low: a redundant
                # MUP re-POST either succeeds or also 400s, in which case
                # the operator sees a persistent failure on the MUP path
                # -- a much clearer signal than an infinite readings retry.
                logger.info("MUP %s for %s, will recreate", e.status_code, state.lfdi[:8])
                state.mup_posted = False
                state.mup_href = None
                return True
            elif e.status_code == 403:
                # A conformant server (IEEE 2030.5-2023 §10.11.3 Rule e) rejects
                # POSTs to a MUP from any LFDI other than its creator's.
                # Retrying with the same LFDI cannot recover. Mark the
                # device as blocked so subsequent cycles skip cleanly,
                # and surface to the operator at error level. Recreating
                # the MUP from a different LFDI is intentionally NOT
                # automatic -- it would either succeed (defeating the
                # protection) or also 403 with no progress.
                from py20305.diagnostics import report

                state.telemetry_blocked = True
                state.blocked_reason = (
                    f"403 Forbidden on POST {state.mup_href} -- the server "
                    "treats this LFDI as not the MUP creator (Rule e). "
                    "Manual intervention required."
                )
                report(
                    "errors",
                    (
                        f"Telemetry blocked for {state.lfdi[:8]}: server returned "
                        f"403 Forbidden on POST {state.mup_href}. The MUP was "
                        "created by a different client (per IEEE 2030.5-2023 "
                        "§10.11.3 Rule e). Subsequent metering cycles will "
                        "skip POSTs until the device is restarted or the "
                        "server-side state is cleared."
                    ),
                    source="telemetry",
                    dedup_key=f"telemetry:{state.lfdi}:rule_e_blocked",
                    details={
                        "lfdi": state.lfdi,
                        "op": "readings_post",
                        "mup_href": state.mup_href,
                        "status_code": 403,
                        "error": str(e),
                    },
                )
            else:
                from py20305.client.errors import compat_hint_suffix
                from py20305.diagnostics import report

                hint = compat_hint_suffix(e, self._client.profile)
                report(
                    "warnings",
                    f"Failed to POST readings for {state.lfdi[:8]}: {e}{hint}",
                    source="telemetry",
                    dedup_key=f"telemetry:{state.lfdi}:readings_post",
                    details={
                        "lfdi": state.lfdi,
                        "op": "readings_post",
                        "status_code": e.status_code,
                        "error": str(e),
                    },
                )
        except Sep2ConnectionError as e:
            from py20305.diagnostics import report

            report(
                "warnings",
                f"Server unreachable posting readings for {state.lfdi[:8]}: {e}",
                source="telemetry",
                dedup_key=f"telemetry:{state.lfdi}:readings_post",
                details={"lfdi": state.lfdi, "op": "readings_post", "error": str(e)},
            )
        except Exception as e:
            from py20305.diagnostics import report

            report(
                "warnings",
                f"Unexpected error posting readings for {state.lfdi[:8]}: {e}",
                source="telemetry",
                dedup_key=f"telemetry:{state.lfdi}:readings_post",
                details={"lfdi": state.lfdi, "op": "readings_post", "error": str(e)},
                exc_info=True,
            )
        return False

    async def _post_log_event(
        self,
        state: DeviceTelemetryState,
        connector: BaseConnector,
    ) -> None:
        """POST LogEvents for DER alarm transitions (CSIP s4.6.3 / s5.2.5.3).

        One LogEvent per changed alarm bit: a newly-set bit posts its alarm
        code, a newly-cleared bit posts its return-to-normal code. A persisting
        alarm posts nothing (alarms are reported "as they occur"), and a clear
        to zero still posts the RTNs -- so this deliberately has no
        ``alarm == 0`` early-out.
        """
        if not state.log_event_list_href:
            return

        try:
            status = await self._read(connector, "fetch_status", state.lfdi)
            alarm = extract_alarm_status(status)
            events = alarm_bits_to_log_events(state.last_alarm_status, alarm)
            # Sync bits that can never produce a LogEvent (IEEE-reserved, 11+)
            # straight into the baseline -- there is nothing to post for them,
            # so they must not keep re-appearing in the diff every cycle. Bits
            # that DO map are advanced one at a time below, only once their
            # POST has landed.
            state.last_alarm_status = (state.last_alarm_status & MAPPED_ALARM_MASK) | (
                alarm & ~MAPPED_ALARM_MASK
            )

            unmapped = unmapped_alarm_bits(alarm)
            if unmapped:
                from py20305.diagnostics import report

                report(
                    "info",
                    f"DER alarm bits {unmapped} on {state.lfdi[:8]} have no "
                    "IEEE 2030.5-assigned LogEvent code (bits 11+ are reserved); "
                    "they are still reported in DERStatus alarmStatus.",
                    source="telemetry",
                    dedup_key=f"telemetry:{state.lfdi}:unmapped_alarm_bits",
                    details={"lfdi": state.lfdi, "bits": unmapped, "alarm_status": alarm},
                )

            for bit, code in events:
                await self._post_and_record_log_event(state, code, details=DER_ALARM_NAMES.get(bit))
                # Advance the baseline one bit at a time, AFTER the POST lands.
                # If a later POST fails, the bits already delivered stay synced
                # and the rest remain pending, so the next cycle retries exactly
                # the transitions the server never received (CSIP s4.6.3 requires
                # alarms and their RTNs to be reported).
                if alarm & (1 << bit):
                    state.last_alarm_status |= 1 << bit
                else:
                    state.last_alarm_status &= ~(1 << bit)
                logger.debug(
                    "LogEvent posted for %s: bit=%d code=%d (%s)",
                    state.lfdi[:8],
                    bit,
                    code,
                    DER_ALARM_NAMES.get(bit, "?"),
                )
        except (Sep2ConnectionError, ConnectorError, OSError) as e:
            from py20305.diagnostics import report

            report(
                "warnings",
                f"Failed to post LogEvent for {state.lfdi[:8]}: {e}",
                source="telemetry",
                dedup_key=f"telemetry:{state.lfdi}:logevent_post",
                details={"lfdi": state.lfdi, "op": "logevent_post", "error": str(e)},
            )
        except Exception as e:
            from py20305.diagnostics import report

            report(
                "warnings",
                f"Unexpected error posting LogEvent for {state.lfdi[:8]}: {e}",
                source="telemetry",
                dedup_key=f"telemetry:{state.lfdi}:logevent_post",
                details={"lfdi": state.lfdi, "op": "logevent_post", "error": str(e)},
                exc_info=True,
            )

    async def post_log_event(
        self,
        state: DeviceTelemetryState,
        alarm_status: int,
        details: str | None = None,
    ) -> None:
        """POST a manually triggered LogEvent for a device.

        Args:
            state: Device telemetry state (must have log_event_list_href).
            alarm_status: Alarm status bitmap.
            details: Optional human-readable detail string.

        Raises:
            Sep2ProtocolError: If the POST fails.
            ValueError: If device has no log_event_list_href.
        """
        if not state.log_event_list_href:
            raise ValueError(f"Device {state.lfdi[:8]} has no log_event_list_href")
        # Fan out one LogEvent per set alarm bit, using the IEEE-assigned code
        # for each. alarm_status=0 means "no alarms" and posts nothing -- code 0
        # is Over Current, so emitting it for an empty bitmap would report a
        # fault that isn't there.
        for bit, code in alarm_bits_to_log_events(0, alarm_status):
            await self._post_and_record_log_event(
                state, code, details=details or DER_ALARM_NAMES.get(bit)
            )
            logger.debug("LogEvent triggered for %s: bit=%d code=%d", state.lfdi[:8], bit, code)

    async def _post_and_record_log_event(
        self,
        state: DeviceTelemetryState,
        log_event_code: int,
        details: str | None = None,
    ) -> None:
        """POST one LogEvent and record it for the management API.

        Single place that builds the wire body and the ``posted_log_events``
        entry, so the code surfaced by ``GET /api/v1/logevents`` can't drift
        from the code actually sent.
        """
        assert state.log_event_list_href is not None  # callers check
        xml = create_log_event_xml(
            log_event_code,
            log_event_id=state.log_event_id_counter,
            details=details,
            profile=self._client.profile,
            created_time=int(self._timebase.now()),
        )
        await self._client.post_bytes(state.log_event_list_href, xml)
        state.posted_log_events.append(
            {
                "logEventID": state.log_event_id_counter,
                "functionSet": FUNCTION_SET_DER,
                "logEventCode": log_event_code,
                "logEventPEN": IEEE_2030_5_PEN,
                "profileID": PROFILE_IEEE_2030_5,
                "timestamp": time.time(),
            }
        )
        state.log_event_id_counter += 1

    _LOG_EVENT_BURST_COUNT = 5  # BASIC-027 requires 5 LogEvents per trigger

    async def post_log_event_burst(
        self,
        lfdi: str,
        alarm_status: int = 1,
        details: str | None = None,
        interval: float = 1.0,
    ) -> int:
        """Post a burst of LogEvents for BASIC-027 conformance.

        Posts exactly ``_LOG_EVENT_BURST_COUNT`` LogEvents with incrementing
        logEventIDs, spaced by *interval* seconds so each has a distinct
        createdDateTime.

        ``alarm_status`` must resolve to exactly ONE mapped alarm bit. The
        burst posts that bit's code N times, so the returned count is a true
        POST count (the caller derives ``log_event_ids`` from it). Routing a
        multi-bit bitmap through here would post N x bits events while
        reporting N -- and BASIC-027 wants exactly N.

        Args:
            lfdi: Device LFDI (case-insensitive).
            alarm_status: Alarm bitmap with exactly one IEEE-mapped bit set.
            details: Optional human-readable detail string.
            interval: Seconds between each POST (0 = no delay).

        Returns:
            Number of events successfully posted.

        Raises:
            ValueError: If the device is unknown, has no log_event_list_href,
                or ``alarm_status`` does not resolve to exactly one mapped bit.
        """
        state = self.get_device_state(lfdi)
        if state is None:
            raise ValueError(f"Device {lfdi[:8]}... not found in telemetry manager")
        if not state.log_event_list_href:
            raise ValueError(f"Device {lfdi[:8]}... has no log_event_list_href")

        events = alarm_bits_to_log_events(0, alarm_status)
        if len(events) != 1:
            raise ValueError(
                f"LogEvent burst needs exactly one IEEE-mapped alarm bit; "
                f"alarm_status=0x{alarm_status:X} resolves to {len(events)} "
                f"(0 = no mapped bit set -- bits 11+ are reserved; "
                f">1 = multi-bit, which would post {len(events)} events per iteration)"
            )
        bit, code = events[0]

        posted = 0
        for i in range(self._LOG_EVENT_BURST_COUNT):
            if interval > 0 and i > 0:
                await asyncio.sleep(interval)
            try:
                await self._post_and_record_log_event(
                    state, code, details=details or DER_ALARM_NAMES.get(bit)
                )
                posted += 1
            except Exception:
                logger.exception("LogEvent burst POST %d failed for %s", i, lfdi[:8])
                break

        logger.info(
            "LogEvent burst for %s: posted %d/%d events",
            lfdi[:8],
            posted,
            self._LOG_EVENT_BURST_COUNT,
        )
        return posted

    def find_device_with_log_events(self) -> str | None:
        """Return the first active device LFDI that has a log_event_list_href."""
        for lfdi, state in self._devices.items():
            if state.log_event_list_href:
                return lfdi
        return None

    async def _put_der_availability(
        self,
        state: DeviceTelemetryState,
        connector: BaseConnector,
    ) -> None:
        """PUT DERAvailability if href is discovered."""
        if not state.der_availability_href:
            return

        try:
            data = await self._read(connector, "fetch_availability", state.lfdi)
            if self._intervals is not None:
                self._intervals.observe_availability(
                    state.lfdi, self._timebase.now(), data.get("statWAvail")
                )
            model = build_der_availability(data, default_time=int(self._timebase.now()))
            await self._client.put_bytes(
                state.der_availability_href,
                to_xml(model, profile=self._client.profile),
            )
            logger.debug("DERAvailability PUT for %s", state.lfdi[:8])
        except (Sep2ConnectionError, ConnectorError, OSError) as e:
            from py20305.diagnostics import report

            report(
                "warnings",
                f"Failed to PUT DERAvailability for {state.lfdi[:8]}: {e}",
                source="telemetry",
                dedup_key=f"telemetry:{state.lfdi}:der_availability_put",
                details={
                    "lfdi": state.lfdi,
                    "op": "der_availability_put",
                    "error": str(e),
                },
            )
        except Exception as e:
            from py20305.diagnostics import report

            report(
                "warnings",
                f"Unexpected error putting DERAvailability for {state.lfdi[:8]}: {e}",
                source="telemetry",
                dedup_key=f"telemetry:{state.lfdi}:der_availability_put",
                details={
                    "lfdi": state.lfdi,
                    "op": "der_availability_put",
                    "error": str(e),
                },
                exc_info=True,
            )

    async def _discover_mup_href(self, state: DeviceTelemetryState) -> str | None:
        """Scan server MUP list to find our MUP by deviceLFDI and mRID.

        This is a fallback when the server didn't return a Location header
        after the MUP POST. The mRID is compared too, because a site meter
        mirrored under the site's EndDevice shares its deviceLFDI with the DER
        that EndDevice belongs to.
        """
        lfdi = state.lfdi
        expected_mrid = mup_mrid(state.lfdi)
        try:
            pages = await self._client.get_list(self._mup_list_href_source(), MirrorUsagePointList)
            for page in pages:
                for mup in page.mirror_usage_point or []:
                    if (
                        mup.device_lfdi
                        and mup.device_lfdi.hex().lower() == state.posted_under
                        and (mup.m_rid is None or mup.m_rid.value == expected_mrid)
                    ):
                        logger.debug("Discovered MUP href for %s: %s", lfdi[:8], mup.href)
                        return mup.href
        except Sep2ConnectionError as e:
            from py20305.diagnostics import report

            report(
                "warnings",
                f"Server unreachable discovering MUP for {lfdi[:8]}: {e}",
                source="telemetry",
                dedup_key=f"telemetry:{lfdi}:mup_discovery",
                details={"lfdi": lfdi, "op": "mup_discovery", "error": str(e)},
            )
        except Exception as e:
            from py20305.diagnostics import report

            report(
                "warnings",
                f"Failed to discover MUP href for {lfdi[:8]}: {e}",
                source="telemetry",
                dedup_key=f"telemetry:{lfdi}:mup_discovery",
                details={"lfdi": lfdi, "op": "mup_discovery", "error": str(e)},
                exc_info=True,
            )

        return None

    @property
    def active_devices(self) -> list[str]:
        """Return list of LFDIs with active metering."""
        return list(self._devices.keys())

    def get_device_state(self, lfdi: str) -> DeviceTelemetryState | None:
        """Get telemetry state for a device."""
        return self._devices.get(lfdi.lower())

    def get_all_posted_log_events(self) -> list[dict[str, Any]]:
        """Return all posted log events across all devices."""
        events: list[dict[str, Any]] = []
        for state in self._devices.values():
            for ev in state.posted_log_events:
                events.append({**ev, "device": state.lfdi[:16]})
        events.sort(key=lambda e: e["timestamp"])
        return events

    async def shutdown(self) -> None:
        """Stop all metering tasks."""
        await self._scheduler.cancel_all()
        self._devices.clear()
        logger.info("TelemetryManager shutdown complete")
