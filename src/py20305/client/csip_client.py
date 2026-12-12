"""High-level CSIP client with lifecycle, polling, and 404 recovery."""

from __future__ import annotations

import asyncio
import contextlib
import math
import time
from collections.abc import Awaitable, Callable, Iterable
from functools import partial
from types import TracebackType
from typing import TYPE_CHECKING, Any

from py20305._log import get_logger
from py20305.audit import AuditEmitter
from py20305.client.discovery import (
    _extract_href,
    aggregations_poll_interval,
    discover,
    refresh_aggregations,
    refresh_assignments,
    refresh_der_controls,
    refresh_der_controls_for_program,
    refresh_der_programs,
    refresh_end_device_lists,
    refresh_function_set_assignments,
    refresh_tariffs,
)
from py20305.client.errors import (
    Sep2Error,
    Sep2NoContentError,
    Sep2PayloadError,
    Sep2ProtocolError,
    Sep2RedirectError,
)
from py20305.client.http import Sep2Client
from py20305.client.poll_rate import DEFAULT_POLL_RATE, normalize_poll_rate
from py20305.client.polling import PollScheduler
from py20305.client.retry import RetryPolicy
from py20305.client.scope import DeviceFilter
from py20305.client.state import DiscoveredState
from py20305.client.timebase import ServerTimebase, observe_time_resource
from py20305.client.tls import TlsConfig
from py20305.events.comms_loss import CommsLossState
from py20305.events.dispatch import ControlDispatcher, NullDispatcher
from py20305.events.processor import EventProcessor
from py20305.events.tariff import TariffProcessor
from py20305.observers import Observers
from py20305.server_profile import ServerProfile, profile_for_constructor
from py20305.subscription.manager import (
    AdoptionResult,
    StoredNotification,
    SubscriptionManager,
)
from py20305.subscription.notification_server import (
    STATUS_CANCELLED,
    STATUS_DEFAULT,
    STATUS_DEFINITION_CHANGED,
    STATUS_RESOURCE_DELETED,
    STATUS_RESOURCE_MOVED,
    NotificationServer,
)

if TYPE_CHECKING:
    from py20305.client.aggregation import AggregationInfo
    from py20305.client.programs import ProgramSource
    from py20305.client.request_budget import RequestLimiter
    from py20305.client.state import DerProgramState
    from py20305.events.shared_state import EventStateStore
    from py20305.history import History
    from py20305.models.sep.sep import Notification

logger = get_logger(__name__)

# Maps subscription resource_type to the poll scheduler key it covers, so an
# active subscription suppresses the corresponding poll (the server pushes
# notifications instead). Every subscribable resource type that also has a poll
# loop MUST appear here, or the client subscribes AND keeps polling it --
# TestPollSuppression.test_subscribable_list_types_all_mapped guards against that.
# One key may cover several types: the "derp" poll fetches the program, its
# controls, and the DefaultDERControl together.
_RESOURCE_TYPE_TO_POLL_KEY: dict[str, str] = {
    "EndDeviceList": "edev",
    "FSAList": "fsa",
    "DERProgramList": "derp",
    "DERControlList": "derp",
    "DefaultDERControl": "derp",
    "TariffProfileList": "tariff",
    "TimeTariffIntervalList": "tariff",
}

# Subscription resource_type -> notification routing category. The type is set at
# subscribe time from the discovered topology (which link we subscribed to), so
# classifying by it is independent of how the server names its URLs -- unlike
# parsing the notification path. The path heuristics (_is_structural_resource /
# _is_control_resource) are only a fallback when the notification's subscription
# isn't tracked locally. DERProgramList is in neither set -> a plain re-poll.
_STRUCTURAL_RESOURCE_TYPES: frozenset[str] = frozenset({"EndDeviceList", "FSAList"})
_CONTROL_RESOURCE_TYPES: frozenset[str] = frozenset({"DERControlList", "DefaultDERControl"})
# Pricing notifications re-poll the tariff tree (refresh + relay) rather than
# rediscover or targeted-fetch a control.
_TARIFF_RESOURCE_TYPES: frozenset[str] = frozenset({"TariffProfileList", "TimeTariffIntervalList"})

# Hard cap on rediscovery re-runs within a single trigger_rediscovery() call.
# Each pass clears the pending flag; a structural notification arriving mid-pass
# re-sets it and the loop runs again. A server that echoes a structural
# notification on every subscription write -- a behavior seen in the field --
# could keep that flag set indefinitely, so we bound the loop as a safety net.
# Normal convergence takes 1-2 passes.
_MAX_REDISCOVERY_PASSES = 5

# How often a deferred notification re-poll checks whether rediscovery finished.
_REDISCOVERY_WAIT_INTERVAL_S = 0.1

# Delay before retrying a rediscovery that failed partway, doubled after each
# failed retry up to the maximum. A failed pass leaves the state partial, and
# DERProgram polls do not prune programs until a rediscovery completes, so the
# client keeps retrying rather than waiting for a notification or a reconnect.
_REDISCOVERY_RETRY_INITIAL_S = 30.0
_REDISCOVERY_RETRY_MAX_S = 600.0

# Longest sleep of the tariff boundary timer between clock checks. Re-checking
# lets a wall-clock step or a new server time offset move the firing time.
_TARIFF_TIMER_TICK_S = 1.0

# After this many consecutive poll failures, treat a subsequent recovery
# as "the upstream server probably restarted" and trigger full
# rediscovery instead of just re-subscribing. Rationale: a single
# transient failure (network blip, brief 5xx) recovers naturally via
# the next poll tick, but sustained failure followed by recovery
# almost always means the server lost its in-memory state -- its
# subscription store is empty, telemetry MUPs are gone, and our
# cached resource paths may not even resolve. Rediscovery rebuilds
# everything; without it the client stays half-wired indefinitely
# (subscriptions marked active on our side, gone on the server's,
# notifications never arriving).
_SERVER_RESTART_DETECTION_THRESHOLD: int = 3


def _is_absent_fsa_time(exc: Exception, *, is_global: bool) -> bool:
    """Whether *exc* means "this FSA simply has no Time resource".

    Mirrors what discovery already concludes from the same statuses on the same
    hrefs (404 or 204 on an FSA's TimeLink is benign absence). Deliberately not
    extended to the global href: DeviceCapability advertised that link, so the
    same status there means the resource moved or went away, which is a real
    finding and the trigger for rediscovery.
    """
    if is_global:
        return False
    return isinstance(exc, Sep2ProtocolError) and exc.status_code in (404, 204)


def _needs_poll_recovery(exc: Exception, *, is_global: bool) -> bool:
    """Whether *exc* has to reach ``_poll_with_404_recovery`` rather than be isolated.

    Two kinds qualify. A redirect on any Time href says resources moved
    (IEEE 2030.5 §5.5.2.7) and rediscovery is the response. Any protocol error
    on the *global* href qualifies because that is precisely the path whose
    silent stall this method exists to prevent -- a 404 there means the client's
    view of the server is out of date, and isolating it would leave the timebase
    refreshing from FSAs while the scope every status surface reports quietly
    froze.
    """
    if isinstance(exc, Sep2RedirectError):
        return True
    return is_global and isinstance(exc, Sep2ProtocolError)


class CsipClient:
    """Async IEEE 2030.5 CSIP client with discovery, polling, and shutdown.

    Several processes can act as one client; see the guide "Running one client
    in several processes". ``device_filter`` limits the EndDevices this process
    acts for, ``own_end_device`` says whether it does the client's own-EndDevice
    work, and ``request_limiter`` paces its requests against a shared budget.
    ``event_state_store`` shares the event state of each EndDevice, so another
    process can take a device over (see :meth:`take_over_devices`).

    ``assignments`` makes this process read DERPrograms for the others: it
    walks no EndDevice, reads the FunctionSetAssignments named by href and the
    DERPrograms they name, polls them and subscribes to them, and serves them
    through :meth:`programs_for`. ``on_programs_read`` is awaited with the
    hrefs of the assignments whose programs it has just read.
    ``program_source`` makes this process take the DERPrograms its
    FunctionSetAssignments name from the host instead of the server (see
    :mod:`py20305.client.programs`).
    """

    def __init__(
        self,
        base_url: str,
        *,
        tls: TlsConfig | None = None,
        retry: RetryPolicy | None = None,
        dispatcher: ControlDispatcher | None = None,
        subscription_manager: SubscriptionManager | None = None,
        notification_server: NotificationServer | None = None,
        on_structural_change: Callable[[], Awaitable[None]] | None = None,
        on_device_removed: Callable[[str], Awaitable[None]] | None = None,
        profile: ServerProfile | None = None,
        always_send_alarm_status: bool = False,
        request_headers: dict[str, str] | None = None,
        dcap_path: str = "/dcap",
        heartbeat_enabled: bool = True,
        heartbeat_seconds: float | None = None,
        on_reconnect: Callable[[], None] | None = None,
        connection_heartbeat_seconds: int = 120,
        reconcile_enabled: bool = True,
        reconcile_interval_seconds: int = 0,
        renewal_interval_seconds: int = 86400,
        group_lookup: Callable[[str], list[str] | None] | None = None,
        registration_pins: dict[str, int] | None = None,
        comms_loss_seconds: int = 0,
        comms_loss_eval_seconds: int = 30,
        use_server_time: bool = True,
        time_drift_warn_seconds: int = 30,
        fsa_stale_seconds: float | None = None,
        pricing_enabled: bool = False,
        server_2018_compat: bool | None = None,
        device_filter: DeviceFilter | None = None,
        own_end_device: bool = True,
        request_limiter: RequestLimiter | None = None,
        event_state_store: EventStateStore | None = None,
        assignments: Iterable[str] | None = None,
        program_source: ProgramSource | None = None,
        on_programs_read: Callable[[set[str]], Awaitable[None]] | None = None,
    ) -> None:
        if assignments is not None and device_filter is not None:
            raise ValueError(
                "assignments and device_filter cannot both be set: "
                "a client with assignments walks no EndDevice"
            )
        if assignments is not None and program_source is not None:
            raise ValueError(
                "assignments and program_source cannot both be set: "
                "a client either reads programs or takes them from a source"
            )
        if on_programs_read is not None and assignments is None:
            raise ValueError("on_programs_read needs assignments")
        #: Application-level server timebase :
        #: time-of-day-sensitive operations follow the head-end's Time resource;
        #: the OS clock is never touched. Shared via Sep2Client (discovery,
        #: telemetry) and EventProcessor.
        self._timebase = ServerTimebase(
            enabled=use_server_time,
            drift_warn_seconds=time_drift_warn_seconds,
            fsa_stale_seconds=fsa_stale_seconds,
        )
        self._http = Sep2Client(
            base_url,
            tls=tls,
            retry=retry,
            profile=profile_for_constructor(profile, server_2018_compat),
            always_send_alarm_status=always_send_alarm_status,
            request_headers=request_headers,
            timebase=self._timebase,
            request_limiter=request_limiter,
        )
        self._state = DiscoveredState()
        #: The EndDevices this process acts for; None is every one.
        self._device_filter = device_filter
        #: Whether this process does the client's own-EndDevice work. See
        #: the ``own_end_device`` property.
        self._own_end_device = own_end_device
        #: The FunctionSetAssignments a program-only process reads; None in any
        #: other process. See the ``assignments`` property.
        self._assignments: frozenset[str] | None = (
            frozenset(assignments) if assignments is not None else None
        )
        #: Where this process takes its DERPrograms from instead of the server.
        self._program_source = program_source
        self._on_programs_read = on_programs_read
        #: Pricing function set opt-in (config-driven). Preserved across
        #: rediscovery (state.clear() keeps it) and gates tariff discovery/poll.
        self._state.pricing_enabled = pricing_enabled
        self._heartbeat_enabled = heartbeat_enabled
        self._heartbeat_seconds = heartbeat_seconds
        #: Called when the server is reachable again after a sustained loss of
        #: contact, before the rediscovery that follows, so the host can treat
        #: what it sent before the outage as possibly lost.
        self._on_reconnect = on_reconnect
        #: Library components told the same, ahead of ``on_reconnect``; see
        #: ``add_reconnect_listener``.
        self._reconnect_listeners: list[Callable[[], None]] = []
        self._connection_heartbeat_seconds = connection_heartbeat_seconds
        self._reconcile_enabled = reconcile_enabled
        self._reconcile_interval_seconds = reconcile_interval_seconds
        self._renewal_interval_seconds = renewal_interval_seconds
        self._scheduler = self._new_scheduler()
        # Monotonic time each aggregation EndDevice was last read by the "adev" poll.
        self._aggregation_reads: dict[str, float] = {}
        self._shutdown_event = asyncio.Event()
        self._rediscovery_lock = asyncio.Lock()
        #: A poll task that started rediscovery, left running by the scheduler
        #: rediscovery replaced. Shutdown cancels it: stopping the current
        #: scheduler does not reach it.
        self._detached_poll: asyncio.Task[None] | None = None
        #: Held while the own EndDevice is checked for and registered. Recoveries
        #: run from polls with separate locks, and two would POST it twice.
        self._reregistration_lock = asyncio.Lock()
        #: Held by a DERProgram refresh and by rediscovery while it clears and
        #: rebuilds the discovered state. A refresh run on a partly rebuilt
        #: state sees only the EndDevices walked so far, so it would prune the
        #: programs of the rest and cancel events the server still serves.
        self._program_state_lock = asyncio.Lock()
        self._state_ready = asyncio.Event()
        self._state_ready.set()  # state is valid initially
        self._dispatcher: ControlDispatcher = dispatcher or NullDispatcher()
        #: Loss-of-communications mode. Shared with the EventProcessor so the
        #: time-based detector here can flip it and the processor gates control
        #: application on it. Zero seconds disables detection entirely.
        if comms_loss_seconds > 0 and comms_loss_eval_seconds <= 0:
            # A non-positive cadence would make the scheduler busy-loop
            # (wait_for timeout of 0). The configuration model enforces ge=1; this
            # guards direct constructions.
            raise ValueError(
                "comms_loss_eval_seconds must be positive when comms-loss "
                "detection is enabled (comms_loss_seconds > 0)"
            )
        self._comms_loss_seconds = comms_loss_seconds
        self._comms_loss_eval_seconds = comms_loss_eval_seconds
        self._comms_loss = CommsLossState()
        #: Expiry timer for an operator-triggered outage simulation. A window is
        #: never open-ended: a forgotten one would strand a live site at the
        #: planning limit.
        self._comm_loss_simulation_expiry: asyncio.Task[None] | None = None
        #: Pending follow-up re-polls for suppressed duplicate notifications,
        #: keyed by subscribed resource. See _schedule_notification_followup().
        self._notification_followups: dict[str, asyncio.Task[None]] = {}
        #: Every follow-up task until it finishes, including one already routing
        #: its re-poll, so shutdown can cancel and await it.
        self._live_followups: set[asyncio.Task[None]] = set()
        #: Serializes simulate/clear/expiry. Without it a timer that has already
        #: begun clearing can finish against a window someone else has since
        #: opened, marking a live simulation recovered.
        self._comm_loss_lifecycle = asyncio.Lock()
        #: Incremented per window, so an older timer can tell it woke too late.
        self._comm_loss_generation = 0
        #: The client's own certificate LFDI, captured at connect() for in-band
        #: self-reregistration on comms-loss recovery. Cert-derived and stable.
        self._own_lfdi: str | None = None
        #: Audit trail for event lifecycle and loss-of-communications records.
        #: Disabled until the host attaches a history or an audit observer.
        self._audit = AuditEmitter()
        self._history: History | None = None
        #: Whether the current comms-loss episode was a simulation, so the
        #: clear record attributes it the same way the entry record did.
        self._comms_loss_simulated = False
        #: Monotonic time the current comms-loss episode began, for how long it
        #: lasted. Monotonic because the server timebase can move under it.
        self._comms_loss_entered_monotonic: float | None = None
        self._event_processor = EventProcessor(
            self._http,
            self._state,
            self._dispatcher,
            self._shutdown_event,
            state_ready=self._state_ready,
            group_lookup=group_lookup,
            comms_loss=self._comms_loss,
            timebase=self._timebase,
            audit=self._audit,
            state_store=event_state_store,
        )
        #: Pricing function set: relays active-interval prices to connectors.
        #: Constructed unconditionally but only driven by the tariff poll when
        #: pricing is enabled (see _start_polls).
        self._tariff_processor = TariffProcessor(
            self._http, self._state, self._dispatcher, timebase=self._timebase
        )
        #: Serializes tariff refreshes and processing. Re-polls from the
        #: scheduler, from notifications and from the boundary timer would
        #: otherwise interleave, and an older read could be relayed after a
        #: newer one.
        self._tariff_lock = asyncio.Lock()
        #: Runs the tariff processor at the next interval boundary. See
        #: _arm_tariff_timer().
        self._tariff_timer: asyncio.Task[None] | None = None
        self._subscription_manager = subscription_manager
        if subscription_manager is not None:
            subscription_manager.on_reestablished = self._on_subscriptions_reestablished
        self._notification_server = notification_server
        self._on_structural_change = on_structural_change
        self._on_rediscovered: Callable[[], Awaitable[None]] | None = None
        self._on_device_removed = on_device_removed
        #: The exception that ended the last failed rediscovery pass, or None.
        self._rediscovery_error: Exception | None = None
        #: Rediscovery passes started, and the number of the last one that
        #: completed. take_over_devices checks a pass started after it did.
        self._rediscovery_passes = 0
        self._last_completed_pass = 0
        #: The hrefs this process acted for when the running rediscovery began.
        #: A lifecycle notification during the rediscovery is matched against it.
        self._scope_before_rediscovery: set[str] = set()
        #: The program resources the source provided when the running
        #: rediscovery began. Notifications about them stay excluded while the
        #: rediscovery rebuilds the state, and after one that failed.
        self._provided_before_rediscovery: set[str] = set()
        #: Serializes a refresh of the assignments with set_assignments, so a
        #: refresh never commits the state for an assignment set replaced
        #: while it read.
        self._assignments_lock = asyncio.Lock()
        self._dcap_path = dcap_path
        #: LFDI hex -> expected registration PIN. Verified once during the
        #: initial connect() discovery (not on rediscovery). Empty/None
        #: disables the check.
        self._registration_pins = registration_pins or None
        self._renewal_task: asyncio.Task[None] | None = None
        #: Gap 4: Track consecutive poll failures for connectivity recovery
        self._poll_failure_count = 0
        #: Set when trigger_rediscovery() is called while rediscovery is already running.
        #: The running rediscovery will loop once more after completing.
        self._rediscovery_pending = False
        #: Timer task that retries a failed rediscovery, and the delay before it.
        self._rediscovery_retry_task: asyncio.Task[None] | None = None
        self._rediscovery_retry_delay = _REDISCOVERY_RETRY_INITIAL_S
        #: Programs held before the last rediscovery that rebuilt the state.
        #: Kept across failed passes, so a later pass compares against them.
        self._programs_before_rediscovery: set[str] = set()
        #: One-shot guard for the "no SubscriptionListLink anywhere" warning.
        #: ``_auto_subscribe`` is called on every poll (default 900s) and after every
        #: rediscovery; without this guard a server that never exposes the link would
        #: emit a WARNING ~96 times/day. Reset to False once a link is discovered so a
        #: subsequent server-side fix is also logged (and a regression re-warns).
        self._no_sub_link_warned = False

    @property
    def device_filter(self) -> DeviceFilter | None:
        """The filter choosing the EndDevices this process acts for; None is every one.

        Read at each discovery, so a filter whose answers change (a
        :class:`~py20305.client.scope.DeviceSet` the host edits) takes effect at
        the next rediscovery.
        """
        return self._device_filter

    @property
    def assignments(self) -> frozenset[str] | None:
        """The FunctionSetAssignments hrefs this process reads DERPrograms for, or None.

        A client with assignments walks no EndDevice. It reads each
        FunctionSetAssignments by href (or, for the DeviceCapability's
        DERProgramListLink, the list itself), the DERProgramList it names, and
        each DERProgram with its DERControlList, DefaultDERControl and
        DERCurveList, once however many assignments name it. It polls them,
        subscribes to them when it has a subscription manager, and applies and
        answers no control. Change the set with :meth:`set_assignments`.
        None, the default, reads DERPrograms through the EndDevices.
        """
        return self._assignments

    @property
    def program_source(self) -> ProgramSource | None:
        """Where this process takes its DERPrograms from instead of the server, or None.

        With a source, discovery and the program poll read the EndDevices and
        FunctionSetAssignments from the server as before, and take the
        DERPrograms each FunctionSetAssignments names, with their DERControls,
        DefaultDERControl and DERCurves, from the source. The process neither
        reads nor subscribes to the DERProgramLists and programs, and does not
        act on notifications about them; the host calls :meth:`poll_now` when
        the source changes. Event processing runs on what the source gives as
        it runs on what the server gives.
        """
        return self._program_source

    async def programs_for(self, assignment_href: str) -> list[DerProgramState] | None:
        """Return the DERPrograms one assignment names, as this process last read them.

        Serves a client built with ``assignments`` as a
        :class:`~py20305.client.programs.ProgramSource` for other clients.
        Returns None for an href that is not one of its assignments, or whose
        DERProgramList has not been read yet. The states returned are the ones
        this process holds; a caller must not modify them.
        """
        assignment = self._state.assignments.get(assignment_href)
        if assignment is None or not assignment.programs_read:
            return None
        programs = self._state.der_programs
        return [programs[href] for href in assignment.program_hrefs if href in programs]

    async def set_assignments(self, assignment_hrefs: Iterable[str]) -> None:
        """Replace the FunctionSetAssignments this program-only process reads.

        Reads the new assignments and the programs they name that are not held
        yet, drops the assignments left out and the programs no assignment
        names any more, and subscribes to what is new. Programs already held
        are not read again, and no rediscovery runs. Before :meth:`connect`
        this only records the set.

        Raises ``RuntimeError`` in a client built without ``assignments``.
        """
        if self._assignments is None:
            raise RuntimeError("set_assignments needs a client built with assignments")
        hrefs = frozenset(assignment_hrefs)
        read: set[str] = set()
        # The program state lock keeps these reads apart from a rediscovery's
        # rebuild. The rediscovery lock is not taken: while it is held,
        # acts_for_resource claims every href, which would claim resources of
        # the assignments being dropped.
        async with self._program_state_lock, self._assignments_lock:
            self._assignments = hrefs
            if self._state.dcap is not None:
                _, read = await refresh_assignments(self._http, self._state, hrefs, reread=False)
                if self._subscription_manager is not None:
                    await self._auto_subscribe()
                    self._update_poll_suppression()
        await self._programs_read(read)

    async def _programs_read(self, assignment_hrefs: set[str]) -> None:
        """Tell the host which assignments' programs this process has just read."""
        if self._on_programs_read is None or not assignment_hrefs:
            return
        try:
            await self._on_programs_read(assignment_hrefs)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            from py20305.diagnostics import report

            report(
                "warnings",
                f"on_programs_read raised {type(exc).__name__}: {exc}",
                source="client",
                dedup_key=f"programs_read:{type(exc).__name__}",
                details={"error": str(exc)},
                exc_info=True,
            )

    def _read_assignment_hrefs(self) -> set[str]:
        """Return the assignments whose DERProgramList has been read."""
        return {href for href, a in self._state.assignments.items() if a.programs_read}

    async def _process_programs(self, program_hrefs: Iterable[str]) -> None:
        """Process the DERControls of each program, in a process that acts for EndDevices.

        A program-only process holds no EndDevice, so it applies and answers nothing.
        """
        if self._assignments is not None:
            return
        for href in program_hrefs:
            await self._event_processor.process_controls(href)

    async def _refresh_programs(self, withdrawn: list[tuple[str, str]]) -> list[str]:
        """Read the DERProgram lists again, from the server or the program source.

        Returns the hrefs of the programs dropped.
        """
        if self._assignments is not None:
            async with self._assignments_lock:
                # Read the set under the lock: set_assignments may have
                # replaced it while this waited.
                removed, _ = await refresh_assignments(self._http, self._state, self._assignments)
            return removed
        if self._program_source is None:
            return await refresh_der_programs(self._http, self._state, withdrawn=withdrawn) or []
        return (
            await refresh_der_programs(
                self._http,
                self._state,
                withdrawn=withdrawn,
                program_source=self._program_source,
            )
            or []
        )

    async def _refresh_controls(self) -> None:
        """Read each program's DERControls, DefaultDERControl and DERCurves again.

        A process with a program source took them with the programs, so it reads nothing.
        """
        if self._program_source is None:
            await refresh_der_controls(self._http, self._state)

    def _provided_resource_hrefs(self) -> set[str]:
        """Return the program resources a process with a program source takes from the host."""
        state = self._state
        hrefs: set[str | None] = set()
        if state.dcap is not None:
            hrefs.add(_extract_href(state.dcap.derprogram_list_link))
        for edev_state in state.end_devices.values():
            for fsa in edev_state.fsa_list:
                hrefs.add(_extract_href(fsa.derprogram_list_link))
        for program_href, derp_state in state.der_programs.items():
            hrefs.add(program_href)
            hrefs.add(_extract_href(derp_state.program.dercontrol_list_link))
            hrefs.add(_extract_href(derp_state.program.default_dercontrol_link))
        return {href for href in hrefs if href}

    def _limits_scope(self) -> bool:
        """Return whether this process acts for only part of what the client sees."""
        return self._device_filter is not None or self._assignments is not None

    @property
    def own_end_device(self) -> bool:
        """Whether this process does the work of the client's own EndDevice.

        That work is: renewing the subscriptions, reconciling them with the
        server's SubscriptionList, checking restored subscriptions at connect,
        renewing adopted subscriptions and removing duplicate ones, cancelling
        subscriptions at rediscovery and at shutdown, registering EndDevices,
        re-registering the client's own EndDevice after a loss of
        communications, and the telemetry a
        :class:`~py20305.telemetry.coordinator.TelemetryCoordinator` posts for
        the client's own LFDI. True, the default, does all of it.
        When several processes act as one client, give it to one of them.
        A process without it still creates subscriptions for the resources it
        needs that nobody has subscribed to yet.
        """
        return self._own_end_device

    @property
    def dispatcher(self) -> ControlDispatcher:
        """The dispatcher this client applies controls through."""
        return self._dispatcher

    @property
    def audit(self) -> AuditEmitter:
        """The audit trail emitter. Attach a history or an audit observer to enable it."""
        return self._audit

    @property
    def observers(self) -> Observers:
        """The exchange, connection and anomaly observers attached to this client."""
        return self._http.observers

    def attach_observers(self, observers: Observers | None) -> None:
        """Report this client's exchanges, connections and anomalies to ``observers``.

        Covers the requests the client sends and, once subscriptions are
        attached, the notifications its listener receives. None detaches them.
        """
        self._http.observers = observers
        if self._notification_server is not None:
            self._notification_server.observers = self._http.observers

    @property
    def history(self) -> History | None:
        """The operations history attached to this client, if any."""
        return self._history

    def attach_history(self, history: History | None) -> None:
        """Keep this client's event lifecycle and posted responses in ``history``.

        Only the event part is fed from here. The dispatcher feeds the write
        part and the telemetry manager the interval part; hand those parts to
        them. Device writes are put on this client's server timebase.
        """
        self._history = history
        events = history.events if history is not None else None
        self._audit.attach_history(events)
        self._event_processor.attach_event_history(events)
        if history is not None:
            history.use_timebase(self._timebase)

    @property
    def subscription_manager(self) -> SubscriptionManager | None:
        """The subscription manager, when subscriptions are wired."""
        return self._subscription_manager

    def attach_subscriptions(
        self,
        manager: SubscriptionManager,
        notification_server: NotificationServer | None = None,
    ) -> None:
        """Wire subscribe/notify into this client after construction.

        The manager needs this client's transport, which exists only once the
        client does, so a caller building both cannot pass them to
        ``__init__`` -- construction order forces attachment to come second.
        Attach before ``connect()``: auto-subscription and poll suppression
        consult the manager during connection.

        In a client without own-EndDevice work (see :attr:`own_end_device`)
        this sets the manager's ``maintains_set`` to False, so the manager
        never renews, cancels or removes the shared subscriptions.
        """
        if not self._own_end_device:
            manager.maintains_set = False
        manager.on_reestablished = self._on_subscriptions_reestablished
        self._subscription_manager = manager
        if notification_server is not None:
            self._notification_server = notification_server
            notification_server.on_notification = self._handle_notification
            notification_server.observers = self._http.observers

    def set_on_structural_change(self, callback: Callable[[], Awaitable[None]] | None) -> None:
        """Set the structural-change callback after construction.

        The same construction-order problem as ``attach_subscriptions``, one
        step later: telemetry is started once discovery has produced the hrefs
        it posts to, so what wants to hear about a later structural change does
        not exist when this client is built.

        Note what this callback replaces. Where a structural notification would
        otherwise call ``trigger_rediscovery()``, it calls this instead, so a
        callback that does not rediscover leaves the state it was called about
        unrefreshed. To act on rebuilt state, use ``set_on_rediscovered``.
        """
        self._on_structural_change = callback

    def set_on_rediscovered(self, callback: Callable[[], Awaitable[None]] | None) -> None:
        """Set a callback to run after any rediscovery pass that completed.

        Every path that rebuilds discovered state ends here -- a structural
        notification, 404 recovery, comms-loss recovery, a subscription lost,
        an operator's request through the management API -- so anything holding
        hrefs from the previous state refreshes once, in one place, rather than
        each trigger remembering to say so.

        Not called when discovery raised, because the state was not rebuilt,
        nor when the call coalesced into a running rediscovery, because that
        one calls it on completion.
        """
        self._on_rediscovered = callback

    def add_reconnect_listener(self, callback: Callable[[], None]) -> None:
        """Also call ``callback`` when ``on_reconnect`` would be called.

        For a component built after this client, such as the telemetry
        coordinator, that has to treat what it sent before an outage as lost.
        Listeners run in the order added, before ``on_reconnect``, and one that
        raises is logged without stopping the others or the rediscovery.
        """
        self._reconnect_listeners.append(callback)

    @property
    def http(self) -> Sep2Client:
        return self._http

    @property
    def state(self) -> DiscoveredState:
        return self._state

    @property
    def timebase(self) -> ServerTimebase:
        return self._timebase

    def aggregation(self, lfdi: str) -> AggregationInfo | None:
        """Return the aggregation the discovered EndDevice ``lfdi`` represents, or None.

        None when no discovered EndDevice has that LFDI or the EndDevice
        describes no aggregation (IEEE 2030.5-2023 §8.7). Read from the
        discovered state: the EndDevice's ``distribution``, its
        AggregatedDeviceList and, for a Priority distribution, its
        AggregationPriority (Annex C.3), as of the last discovery or EndDevice
        list refresh.
        """
        wanted = bytes.fromhex(lfdi)
        for edev_state in self._state.end_devices.values():
            if edev_state.lfdi == wanted:
                return edev_state.aggregation
        return None

    async def register_aggregated_device(
        self,
        *,
        aggregated_device_list_href: str,
        lfdi: str,
        device_category: int | None = None,
        check_duplicate: bool = True,
    ) -> str | None:
        """POST an AggregatedDevice to an AggregatedDeviceList and return its ``Location``.

        IEEE 2030.5-2023 §8.7.1 lets a client create an AggregatedDevice by a POST
        to the list, where the server allows it (Annex A.2.5.2: POST optional).
        ``lfdi`` is a 40-hex string; the ``sFDI`` is derived from it. With
        ``check_duplicate``, the list is first read with the ``sFDI`` query
        string parameter (§8.7.3.2), and an LFDI the list already holds raises
        ``ValueError``: clients SHALL NOT POST an AggregatedDevice the list
        already contains (§8.7.3.1). Raises ``Sep2ProtocolError`` on a server
        rejection status and ``RuntimeError`` in a process without
        own-EndDevice duties (see :attr:`own_end_device`).
        """
        if not self._own_end_device:
            raise RuntimeError(
                "this client process does not do own-EndDevice work; register devices "
                "from the process that does"
            )
        from py20305.models.sep.sep import (
            AggregatedDevice,
            AggregatedDeviceList,
            DeviceCategoryType,
            Sfditype,
            TimeType,
        )
        from py20305.security.identity import compute_sfdi

        # An LFDI is 160 bits: 40 hex characters. A shorter or longer string
        # would register a different identity.
        try:
            lfdi_bytes = bytes.fromhex(lfdi)
        except ValueError:
            raise ValueError(f"lfdi must be 40 hexadecimal characters, got {lfdi!r}") from None
        if len(lfdi_bytes) != 20 or len(lfdi) != 40:
            raise ValueError(f"lfdi must be 40 hexadecimal characters, got {lfdi!r}")
        sfdi = compute_sfdi(lfdi)
        if device_category is not None and not 0 <= device_category < 2**32:
            raise ValueError("device_category must be between 0 and 4294967295 (32-bit bitmap)")
        if check_duplicate:
            separator = "&" if "?" in aggregated_device_list_href else "?"
            query = f"{aggregated_device_list_href}{separator}sFDI={sfdi}"
            for page in await self._http.get_list(query, AggregatedDeviceList):
                if any(device.l_fdi == lfdi_bytes for device in page.aggregated_device):
                    raise ValueError(f"An AggregatedDevice with LFDI {lfdi} is already listed")
        device = AggregatedDevice(
            l_fdi=lfdi_bytes,
            s_fdi=Sfditype(value=sfdi),
            changed_time=TimeType(value=int(self._timebase.now())),
        )
        if device_category is not None:
            device.device_category = DeviceCategoryType(value=device_category.to_bytes(4, "big"))
        return await self._http.post(aggregated_device_list_href, device)

    async def run_redirect_probe(self) -> dict[str, Any]:
        """Run ERR-001 HTTP-to-HTTPS redirect probe using this client's session."""
        from py20305.client.redirect_probe import run_redirect_probe

        return await run_redirect_probe(self._http.host, self._http)

    async def register_end_device(
        self,
        *,
        lfdi: str,
        device_category: int | None = None,
        edev_list_href: str | None = None,
        check_duplicate: bool = True,
    ) -> str | None:
        """In-band registration: POST a managed EndDevice to the server's
        EndDeviceList and return the ``Location`` (the new ``/edev/{id}`` href).

        ``lfdi`` is a 40-hex string; ``sFDI`` is derived from it (never
        free-entered). ``device_category`` is an optional DeviceCategoryType
        bitmap. The target list defaults to the discovered
        ``dcap.end_device_list_link`` unless ``edev_list_href`` overrides it.

        Raises ``ValueError`` for a missing EndDeviceList href or, when
        ``check_duplicate``, an LFDI the server already lists (IEEE 2030.5 §8.5.3:
        clients SHALL NOT POST a duplicate EndDevice). Raises ``Sep2ProtocolError``
        on a server rejection status. Raises ``RuntimeError`` in a process
        without own-EndDevice duties (see :attr:`own_end_device`).
        """
        if not self._own_end_device:
            raise RuntimeError(
                "this client process does not do own-EndDevice work; register EndDevices "
                "from the process that does"
            )
        from py20305.models.sep.sep import (
            DeviceCategoryType,
            EndDevice,
            Sfditype,
            TimeType,
        )
        from py20305.security.identity import compute_sfdi

        lfdi_bytes = bytes.fromhex(lfdi)
        href = edev_list_href or _extract_href(
            self._state.dcap.end_device_list_link if self._state.dcap else None
        )
        if not href:
            raise ValueError(
                "No EndDeviceList href -- the server's DeviceCapability has not been discovered"
            )

        if check_duplicate and await self._server_lists_end_device(lfdi, edev_list_href=href):
            raise ValueError(f"An EndDevice with LFDI {lfdi} is already registered")

        end_device = EndDevice(
            l_fdi=lfdi_bytes,
            s_fdi=Sfditype(value=compute_sfdi(lfdi)),
            changed_time=TimeType(value=int(self._timebase.now())),
        )
        if device_category is not None:
            if not 0 <= device_category < 2**32:
                raise ValueError("device_category must be between 0 and 4294967295 (32-bit bitmap)")
            end_device.device_category = DeviceCategoryType(
                value=device_category.to_bytes(4, "big")
            )
        return await self._http.post(href, end_device)

    async def _server_lists_end_device(self, lfdi: str, edev_list_href: str | None = None) -> bool:
        """Whether the server's EndDeviceList currently contains ``lfdi``.

        Live paged GET against the discovered EndDeviceList (or
        ``edev_list_href``). Raises ``ValueError`` when no EndDeviceList href is
        known. Used for the §8.5.3 duplicate check in ``register_end_device``
        and to make comms-loss recovery reregistration conditional: some servers
        (e.g. certain utility head-ends) drop EndDevices during an outage and
        expect the client to re-register, while others retain them and must not
        receive a duplicate POST.
        """
        from py20305.models.sep.sep import EndDeviceList

        href = edev_list_href or _extract_href(
            self._state.dcap.end_device_list_link if self._state.dcap else None
        )
        if not href:
            raise ValueError(
                "No EndDeviceList href -- the server's DeviceCapability has not been discovered"
            )
        lfdi_bytes = bytes.fromhex(lfdi)
        for page in await self._http.get_list(href, EndDeviceList):
            for existing in page.end_device or []:
                if existing.l_fdi == lfdi_bytes:
                    return True
        return False

    async def connect(self) -> None:
        """Run initial resource discovery and auto-subscribe if configured."""
        if self._notification_server and not self._notification_server.running:
            await self._notification_server.start()
        await discover(
            self._http,
            self._state,
            registration_pins=self._registration_pins,
            dcap_path=self._dcap_path,
            device_filter=self._device_filter,
            assignments=self._assignments,
            program_source=self._program_source,
        )
        # Capture the client's own LFDI for comms-loss self-reregistration.
        # Cert-derived and stable across reset_session, so a single capture holds.
        if self._own_lfdi is None:
            self._own_lfdi = self._http.client_lfdi
        if self._subscription_manager:
            if self._own_end_device and self._subscription_manager.active_subscriptions:
                valid, removed = await self._subscription_manager.validate_restored_subscriptions()
                logger.info("Subscription validation: %d valid, %d removed", valid, removed)
            if self._subscription_manager.adopt_on_connect:
                await self.adopt_subscriptions()
            await self._auto_subscribe()
            self._update_poll_suppression()
            self._start_renewal_task()
        await self._programs_read(self._read_assignment_hrefs())

    def _start_renewal_task(self) -> None:
        """Start the subscription renewal task, in a process with own-EndDevice duties."""
        mgr = self._subscription_manager
        if mgr is None or not self._own_end_device or not mgr.active_subscriptions:
            return
        self._renewal_task = asyncio.create_task(
            mgr.start_renewal_task(
                self._shutdown_event, interval_seconds=self._renewal_interval_seconds
            )
        )

    async def adopt_subscriptions(
        self, *, remove_duplicates: bool | None = None
    ) -> AdoptionResult | None:
        """Take over the subscriptions the server already holds for this client.

        Calls :meth:`SubscriptionManager.adopt_existing` with this client's
        SubscriptionList and the resources it subscribes to. ``connect()`` calls
        this before creating subscriptions when the manager was built with
        ``adopt_on_connect``. ``remove_duplicates`` defaults to the manager's
        setting.

        Returns None when no subscription manager is attached or discovery has
        found no SubscriptionListLink.
        """
        mgr = self._subscription_manager
        if mgr is None:
            return None
        sub_list_href = self._find_agg_sub_href()
        if sub_list_href is None:
            return None
        if remove_duplicates is None:
            remove_duplicates = mgr.remove_duplicates
        result = await mgr.adopt_existing(
            sub_list_href,
            self._compute_desired_subscriptions(),
            remove_duplicates=remove_duplicates,
        )
        self._update_poll_suppression()
        return result

    async def run(self) -> None:
        """Start polling and block until shutdown is signaled."""
        logger.info("Starting poll loop")
        # Process controls from initial discovery immediately
        await self._process_programs(list(self._state.der_programs))
        self._start_polls()
        await self._shutdown_event.wait()
        logger.info("Poll loop exiting (shutdown signaled)")

    def _start_polls(self) -> None:
        rates = self._state.poll_rates
        logger.debug("Scheduling polls: %s", {k: v for k, v in rates.items() if v is not None})

        dcap_rate = rates.get("dcap")
        if dcap_rate is not None:
            self._scheduler.schedule("dcap", dcap_rate, self._poll_dcap)

        edev_rate = rates.get("edev")
        # A program-only process holds no EndDevice to refresh.
        if edev_rate is not None and self._assignments is None:
            self._scheduler.schedule("edev", edev_rate, self._poll_edev)

        fsa_rate = rates.get("fsa")
        if fsa_rate is not None:
            self._scheduler.schedule("fsa", fsa_rate, self._poll_fsa)

        self._schedule_aggregation_poll()

        derp_rate = rates.get("derp")
        if derp_rate is not None:
            self._scheduler.schedule("derp", derp_rate, self._poll_derp)

        # Pricing function set (opt-in). Uses the tariff pollRate captured in
        # discovery, or the default when a tariff tree hasn't been seen yet (so
        # tariffs that appear later are still picked up).
        if self._state.pricing_enabled:
            tariff_rate = rates.get("tariff") or DEFAULT_POLL_RATE
            self._scheduler.schedule("tariff", tariff_rate, self._poll_tariff)

        time_rate = rates.get("time")
        if time_rate is not None:
            # The staleness threshold has to know this: a per-FSA observation
            # is at its oldest just before the next successful refresh, so a
            # threshold shorter than the poll interval retires healthy scopes.
            self._timebase.note_time_poll_rate(time_rate)
            self._scheduler.schedule("time", time_rate, self._poll_time)

        # Connectivity liveness heartbeat (issue: stale server_alive). Runs on a
        # short, fixed cadence independent of resource poll rates so server_alive
        # / last_contact_epoch can't go stale-true while only telemetry PUT/POSTs
        # are in flight. Never subscription-suppressed; idle-gated in the probe.
        if self._connection_heartbeat_seconds > 0:
            self._scheduler.schedule(
                "connectivity", self._connection_heartbeat_seconds, self._poll_connectivity
            )

        # Loss-of-communications detector.
        # Time-based: enters when last_contact_epoch is older than the window,
        # recovers on the first fresh contact. The connectivity heartbeat above
        # keeps issuing GETs during the outage so contact refreshes on restore.
        # Re-scheduled on every rediscovery (_start_polls re-runs), so it
        # self-rearms.
        if self._comms_loss_seconds > 0:
            self._scheduler.schedule(
                "comms_loss", self._comms_loss_eval_seconds, self._comms_loss_probe
            )

        # SubscriptionList reconcile (issue: server drops a subscription after a
        # notification-delivery failure, and we never notice). Polls the server's
        # SubscriptionList and re-establishes any locally-active subscription it's
        # missing. Runs only when subscriptions exist; never subscription-
        # suppressed (the SubscriptionList itself isn't subscribed -- rule (r)).
        if (
            self._reconcile_enabled
            and self._own_end_device
            and self._subscription_manager is not None
        ):
            sub_rate = self._sub_poll_rate()
            if sub_rate is not None:
                self._scheduler.schedule("sub", sub_rate, self._poll_sub_reconcile)

    def _new_scheduler(self) -> PollScheduler:
        """A poll scheduler with this client's backstop settings."""
        return PollScheduler(
            heartbeat_enabled=self._heartbeat_enabled,
            heartbeat_seconds=self._heartbeat_seconds,
        )

    def _sub_poll_rate(self) -> int | None:
        """Cadence for the SubscriptionList reconcile poll, in seconds.

        Follows the server-advertised SubscriptionList ``pollRate`` (captured into
        ``poll_rates["sub"]`` at discovery, default 900s) unless
        ``reconcile_interval_seconds`` is set (>0), which forces a fixed override.
        The value is clamped to the same safe lower bound as other poll rates.
        """
        override = self._reconcile_interval_seconds
        raw_rate = override if override > 0 else self._state.poll_rates.get("sub")
        return normalize_poll_rate(raw_rate, resource_key="sub", default=DEFAULT_POLL_RATE)

    async def _poll_sub_reconcile(self) -> None:
        """Reconcile local subscriptions against the server's SubscriptionList."""
        if self._subscription_manager is None:
            return
        agg_sub_href = self._find_agg_sub_href()
        if agg_sub_href is None:
            return  # no SubscriptionList discovered yet; nothing to reconcile
        if not self._subscription_manager.active_subscriptions:
            return  # nothing to reconcile
        try:
            await self._subscription_manager.reconcile_with_server(
                agg_sub_href, raise_on_refusal=True
            )
        except Sep2ProtocolError as exc:
            # A server may refuse a GET on the list yet hold the subscriptions;
            # forgetting them would POST a duplicate set every interval.
            if exc.status_code == 403 and await self._server_serves_end_device_of(agg_sub_href):
                logger.warning(
                    "Server refused SubscriptionList %s (HTTP 403) but still serves its "
                    "EndDevice; skipping this reconcile",
                    agg_sub_href,
                )
                return
            # The resource polls stay suppressed by subscriptions the server no
            # longer holds, so nothing else would notice: a failover to a server
            # without this client's state, or a restart that lost it.
            logger.warning(
                "Server refused SubscriptionList %s (HTTP %s) -- it does not hold this "
                "client's registration; triggering full rediscovery",
                agg_sub_href,
                exc.status_code,
            )
            self._subscription_manager.forget_refused()
            self._update_poll_suppression()
            await self._reregister_own_end_device_if_missing("Refused SubscriptionList recovery")
            await self.trigger_rediscovery()
            return
        # Reconciliation re-creates a subscription the server dropped.
        await self._subscription_manager.report_reestablished()

    async def _server_serves_end_device_of(self, sub_list_href: str) -> bool:
        """Whether the server still serves the EndDevice that links ``sub_list_href``.

        False when that GET is refused with a 403 or 404, when it returns an
        EndDevice with another lFDI (a server that reuses the path for another
        device), or when no EndDevice is known to link the list. Any other
        failure counts as served, so a transient error does not start a recovery.
        """
        from py20305.models.sep.sep import EndDevice

        owner = next(
            (
                (edev_state.href, edev_state.lfdi)
                for edev_state in self._state.end_devices.values()
                if edev_state.subscription_list_href == sub_list_href
            ),
            None,
        )
        if owner is None and self._state.subscription_list_href == sub_list_href:
            # The EndDevice that links the list is outside this client's device filter.
            owner = self._state.subscription_list_owner
        if owner is None:
            return False
        edev_href, lfdi = owner
        try:
            served = await self._http.get(edev_href, EndDevice)
        except Sep2ProtocolError as exc:
            return exc.status_code not in (403, 404)
        except Sep2Error:
            return True
        return not lfdi or not served.l_fdi or served.l_fdi == lfdi

    async def _connectivity_probe(self) -> None:
        """Cheap liveness GET, but only when the connection isn't confirmed alive.

        The IEEE chain audit now runs at the TLS handshake, so *any* successful
        request -- a GET or a telemetry PUT/POST -- both sets ``server_alive`` True
        and refreshes ``last_validated_epoch``. So the gate is: skip only when the
        connection is currently alive *and* a request confirmed it within the
        heartbeat window. The probe still fires while ``server_alive`` is False, or
        when nothing has kept the connection warm within the window (e.g. a
        poll-suppressing subscription with only sparse traffic) -- issuing a small
        GET (Time, falling back to DeviceCapability) whose outcome refreshes
        ``server_alive`` via the normal request path. Telemetry reviving
        ``server_alive`` directly is what removes the old stuck-false-after-
        reconnect failure mode. Errors are expected when the server is down and are
        left to the poll loop's handler.
        """
        from py20305.models.sep.sep import DeviceCapability, Time

        if self._http.server_alive:
            # Every established connection is chain-validated, so the last contact
            # is also the last validated request.
            since_contact = self._http.seconds_since_contact()
            if since_contact is not None and since_contact < self._connection_heartbeat_seconds:
                return  # alive and a validated request confirmed it within the window

        if self._state.time_href:
            # Free timebase refresh: the probe already GETs Time, so feed the
            # response into the shared timebase instead of discarding it.
            t = await self._http.get(self._state.time_href, Time)
            observe_time_resource(self._timebase, t, href=self._state.time_href)
        else:
            await self._http.get(self._dcap_path, DeviceCapability)

    async def _comms_loss_probe(self) -> None:
        """Detect and recover from loss of communications (time-based).

        Enters comms-loss mode when the last reachable contact is older than
        ``comms_loss_seconds``; recovers on the first contact fresher than that.
        Never fires before the first contact (``last_contact_epoch is None``),
        avoiding cold-start false positives. Owns both the enter and exit edges,
        independent of the count-based server-restart detection in
        ``_note_successful_contact``.
        """
        # Boundary epochs are server-derived (event ends), so compare against
        # the server timebase; the silence detection below stays on the local
        # clock (elapsed, drift-immune). Integer comparison (like the recovery
        # clear) so a fractional now() can't drop the gate up to ~1s early.
        boundary = self._comms_loss.resume_after_epoch
        if (
            not self._comms_loss.active
            and boundary is not None
            and int(self._timebase.now()) > boundary
        ):
            # The opted-out window has fully elapsed: no event starting at/before
            # the boundary can still be pending, so the resume-after gate is done.
            self._comms_loss.resume_after_epoch = None
            logger.info("Comms-loss resume boundary passed (epoch %d); cleared", boundary)
        since_contact = self._http.seconds_since_contact()
        if since_contact is None:
            return
        elapsed = int(since_contact)
        if not self._comms_loss.active:
            if elapsed >= self._comms_loss_seconds:
                await self._enter_comms_loss(elapsed)
        elif elapsed < self._comms_loss_seconds:
            await self._recover_from_comms_loss()

    async def _enter_comms_loss(self, elapsed: int) -> None:
        """Flag comms-loss mode and opt out of active events (idempotent)."""
        if self._comms_loss.active:
            return
        self._comms_loss.active = True
        from py20305.diagnostics import report

        # Attribution is causal, not "was a window open at the time": a link
        # already down when the operator armed a simulation stays reported as
        # the genuine outage it is, and a real fault during a window is never
        # relabelled a test artifact and hidden.
        simulated = self._http.silence_is_simulated is True
        details: dict[str, Any] = {
            "elapsed_seconds": elapsed,
            "threshold": self._comms_loss_seconds,
        }
        if simulated:
            details["simulated"] = True
        report(
            "warnings",
            f"Loss of communications: no upstream contact for {elapsed}s "
            f"(>= {self._comms_loss_seconds}s). Opting out of active events and "
            "managing the DER at the planning limit (DefaultDERControl)."
            + (" Cause: operator-triggered simulation." if simulated else ""),
            source="client",
            # Separate dedup identity per mode. The diagnostics store keeps the
            # first entry's message and details for a repeated key, so sharing
            # one key would let a simulated outage's `simulated: true` stick to
            # every genuine outage that followed it, and the reverse.
            dedup_key="comms_loss:entered:simulated" if simulated else "comms_loss:entered",
            details=details,
        )
        logger.warning("Entering loss-of-communications mode (silent for %ds)", elapsed)
        self._comms_loss_simulated = simulated
        self._comms_loss_entered_monotonic = time.monotonic()
        # Recorded before any event is opted out, so the record that explains
        # the opt-outs and the fallback writes comes ahead of them in the trail,
        # and is not lost if reverting the fleet fails part way.
        self._audit.comms_loss(
            transition="entered",
            elapsed_seconds=elapsed,
            threshold=self._comms_loss_seconds,
            simulated=simulated,
            at=self._timebase.now(),
        )
        await self._event_processor.enter_comms_loss()

    def _comms_loss_duration(self) -> int:
        """Whole seconds in loss-of-communications mode so far, or 0 if unknown."""
        started = self._comms_loss_entered_monotonic
        return int(time.monotonic() - started) if started is not None else 0

    async def _current_end_device_list_href(self) -> str | None:
        """The EndDeviceList link from a DeviceCapability read now.

        Recovery runs before rediscovery, so the discovered DeviceCapability may
        be another server's: after a failover the EndDeviceList can be
        elsewhere. The DeviceCapability path itself does not change.
        """
        from py20305.models.sep.sep import DeviceCapability

        dcap = await self._http.get(self._dcap_path, DeviceCapability)
        return _extract_href(dcap.end_device_list_link)

    async def _reregister_own_end_device_if_missing(self, recovery: str) -> None:
        """Register the client's own EndDevice in-band, only if the server no longer lists it.

        Some head-ends remove EndDevices during an outage, and a server taken
        over in a failover may never have held it; both expect the client to
        register again. Others retain it and must not receive a duplicate POST
        (IEEE 2030.5 §8.5.3). Best-effort: a failure is logged and the caller's
        recovery continues. ``recovery`` names the caller in the log.
        """
        if self._own_lfdi is None or not self._own_end_device:
            return
        # The client method (unlike the web layer) does not refuse the own LFDI;
        # check_duplicate=False avoids re-fetching the list just checked.
        async with self._reregistration_lock:
            try:
                edev_list_href = await self._current_end_device_list_href()
                if edev_list_href is None:
                    logger.warning(
                        "%s: the server's DeviceCapability links no EndDeviceList; "
                        "skipping in-band reregistration",
                        recovery,
                    )
                    return
                if await self._server_lists_end_device(
                    self._own_lfdi, edev_list_href=edev_list_href
                ):
                    logger.info(
                        "%s: own EndDevice still listed by the server; "
                        "skipping in-band reregistration",
                        recovery,
                    )
                else:
                    await self.register_end_device(
                        lfdi=self._own_lfdi, edev_list_href=edev_list_href, check_duplicate=False
                    )
            except (Sep2Error, ValueError) as exc:
                logger.warning("%s: self-reregistration failed: %s", recovery, exc)

    async def _recover_from_comms_loss(self) -> None:
        """Recover once communications are restored.

        Reregisters the client's own EndDevice in-band, re-polls the latest
        schedules (superseding prior ones), resumes events after the last
        opted-out event via the resume-after boundary, then clears the mode.
        """
        logger.info("Communications restored -- recovering from loss-of-communications mode")
        # Before the re-poll, whose records it explains. Repeats if this
        # recovery fails and the next probe tick tries again.
        self._audit.comms_loss(
            transition="recovering",
            duration_seconds=self._comms_loss_duration(),
            threshold=self._comms_loss_seconds,
            simulated=self._comms_loss_simulated,
            at=self._timebase.now(),
        )
        # 1. In-band self-reregistration if the server no longer lists our
        #    EndDevice. A failure does not stop recovery: the re-poll below is
        #    what actually resumes control.
        await self._reregister_own_end_device_if_missing("Comms-loss recovery")
        # 2. Re-poll schedules, supersede, rebuild timers, manage idle devices per
        #    DDERC. The resume-after boundary makes process_controls skip the
        #    events opted out during the outage.
        if not await self.trigger_rediscovery():
            # Rediscovery raised (or coalesced): the schedule wasn't rebuilt. Stay
            # in comms-loss mode so scheduled events remain opted out, and let the
            # next probe tick retry the whole recovery (reregister + re-poll). The
            # boundary must stay set for that retry.
            logger.warning(
                "Comms-loss recovery: rediscovery did not complete; staying in "
                "loss-of-communications mode, will retry on the next probe tick"
            )
            return
        # 3. Clear the mode now the fresh schedule has been processed. The
        #    resume-after boundary is NOT cleared while it is still in the
        #    future: recovery's re-poll skips (does not store) opted-out-window
        #    events, so a later routine poll would re-classify them as new and
        #    late-apply them if the gate dropped early. The probe clears the
        #    boundary once it has passed. Opted-out event records likewise keep
        #    their opted_out flag until they prune (their end is at/before the
        #    boundary): they must not resume and must stay excluded from
        #    "other active" DDERC checks.
        self._comms_loss.active = False
        boundary = self._comms_loss.resume_after_epoch
        if boundary is not None and int(self._timebase.now()) > boundary:
            self._comms_loss.resume_after_epoch = None
        self._audit.comms_loss(
            transition="cleared",
            duration_seconds=self._comms_loss_duration(),
            threshold=self._comms_loss_seconds,
            simulated=self._comms_loss_simulated,
            at=self._timebase.now(),
            resume_after=self._comms_loss.resume_after_epoch,
        )
        self._comms_loss_entered_monotonic = None
        logger.info(
            "Loss-of-communications mode cleared%s",
            (
                f" (resume-after boundary {boundary} retained until it passes)"
                if self._comms_loss.resume_after_epoch is not None
                else ""
            ),
        )

    # ------------------------------------------------------------------
    # Operator-triggered comms-loss simulation
    # ------------------------------------------------------------------

    async def simulate_comm_loss(
        self, duration_seconds: float, *, drain_timeout: float = 5.0
    ) -> dict[str, Any]:
        """Cut this client off from the head-end for ``duration_seconds``.

        Mechanism, not policy: whether a simulation is permitted at all, and how
        long a window may reasonably run, are the caller's decisions. This
        method does what it is told and guarantees only that the window closes.

        Notifications are suspended before the transport gate closes, so a
        control cannot slip in through the inbound path while the outbound one
        is being shut. Both then drain: a request or handler already running
        would otherwise finish after the window opened, refreshing
        ``last_contact_epoch`` or applying a setpoint to a DER the operator
        believes is isolated.

        The returned status reports whether each drain completed. A drain that
        timed out does not abort the simulation -- the window is open either way
        -- but it tells the caller the isolation was not clean.
        """
        if not math.isfinite(duration_seconds) or duration_seconds <= 0:
            # An infinite or nonsensical duration would defeat the one guarantee
            # this method makes. Rejected before anything is suspended so a bad
            # call cannot half-isolate the client.
            raise ValueError(
                f"duration_seconds must be finite and greater than zero, got {duration_seconds!r}"
            )
        if not math.isfinite(drain_timeout) or drain_timeout < 0:
            # An unbounded drain would stall between arming the gates and
            # scheduling the timer that closes them -- isolated, with nothing
            # left to restore it.
            raise ValueError(
                f"drain_timeout must be finite and not negative, got {drain_timeout!r}"
            )

        async with self._comm_loss_lifecycle:
            # A generation per window. Everything that ends a window checks it,
            # so a timer or clear belonging to a previous one cannot reach in
            # and disarm the window that replaced it.
            self._comm_loss_generation += 1
            generation = self._comm_loss_generation
            # Cancelled, not awaited: an older timer may itself be waiting on
            # this lock, and awaiting it here would deadlock. The generation
            # check is what makes cancelling sufficient.
            self._cancel_comm_loss_simulation_expiry()

            expires_at = time.time() + duration_seconds
            # The sleep runs on the monotonic clock, like the rest of the
            # scheduler, so a wall-clock step cannot cut a window short or
            # stretch it. `expires_at` stays wall-clock because that is what an
            # operator reads.
            monotonic_deadline = time.monotonic() + duration_seconds

            notifications_drained = True
            try:
                if self._notification_server is not None:
                    notifications_drained = await self._notification_server.suspend(
                        drain_timeout=drain_timeout
                    )
                requests_drained = await self._http.arm_comm_loss_simulation(
                    expires_at=expires_at, drain_timeout=drain_timeout
                )
            except BaseException:
                # Both gates close before their drains await, so a cancellation
                # or failure part-way through would otherwise leave the client
                # isolated with no timer to restore it -- the one outcome this
                # must never produce. Roll back to a client that was never
                # isolated, and let the caller see the failure.
                self._http.comm_loss_simulation.abort()
                if self._notification_server is not None:
                    self._notification_server.resume()
                raise

            self._comm_loss_simulation_expiry = asyncio.create_task(
                self._expire_comm_loss_simulation(monotonic_deadline, generation),
                name="comm-loss-simulation-expiry",
            )

            logger.warning(
                "Comms-loss simulation started for %.0fs (operator-triggered); "
                "upstream traffic suppressed",
                duration_seconds,
            )
            status = self.comm_loss_simulation_status()
            status["requests_drained"] = requests_drained
            status["notifications_drained"] = notifications_drained
            return status

    async def clear_comm_loss_simulation(self) -> dict[str, Any]:
        """End the simulation and drive recovery, without waiting for a probe.

        Clearing the gate is not the same event as leaving comms-loss mode: the
        detector only exits once a request actually reaches the server, which
        waits on the connectivity heartbeat and then a probe tick -- some two
        and a half minutes of apparent inactivity on default settings. So
        recovery is driven here rather than left to the schedule.
        """
        async with self._comm_loss_lifecycle:
            return await self._clear_comm_loss_simulation_locked()

    async def _clear_comm_loss_simulation_locked(self) -> dict[str, Any]:
        """Restore the link and recover. Caller holds the lifecycle lock."""
        self._cancel_comm_loss_simulation_expiry()
        self._http.disarm_comm_loss_simulation()
        if self._notification_server is not None:
            self._notification_server.resume()

        simulation = self._http.comm_loss_simulation
        try:
            await self._recover_after_simulation()
        except Exception as exc:  # noqa: BLE001 - reported, not swallowed
            # Recovery re-polls schedules against a live head-end and can fail
            # for reasons that have nothing to do with the simulation. The
            # window is closed either way; the operator needs to see that
            # recovery did not complete rather than a bare "recovered".
            logger.warning("Comms-loss simulation cleared, but recovery failed: %s", exc)
            simulation.note_recovery_failed(str(exc))
            return self.comm_loss_simulation_status()

        if self._comms_loss.active:
            simulation.note_recovery_failed(
                "still in loss-of-communications mode; rediscovery did not complete"
            )
        else:
            simulation.note_recovered()
        return self.comm_loss_simulation_status()

    async def _recover_after_simulation(self) -> None:
        """Bring the client back up to date once the gate reopens.

        Full comms-loss recovery when the detector actually entered the mode.
        Otherwise a plain rediscovery, which still has to happen: notifications
        were accepted and dropped for the whole window, so a schedule or control
        change delivered only by notification is missing even though the
        detector never fired -- a short window, or a client with comms-loss
        detection disabled entirely.
        """
        if self._comms_loss.active:
            await self.recover_from_comms_loss_now()
            return
        await self._scheduler.run_exclusive("comms_loss", self._rediscover_after_simulation)

    async def _rediscover_after_simulation(self) -> None:
        if not await self.trigger_rediscovery():
            logger.warning(
                "Comms-loss simulation cleared, but rediscovery did not complete; "
                "resources delivered by notification during the window may be stale"
            )

    async def recover_from_comms_loss_now(self) -> None:
        """Run comms-loss recovery immediately, serialized with the scheduler.

        Takes the same per-key lock as the scheduled comms-loss probe. Calling
        ``_recover_from_comms_loss`` directly would bypass it, letting a
        scheduled tick overlap this one -- and recovery checks for and possibly
        re-POSTs the client's own EndDevice before it reaches the rediscovery
        lock, so two overlapping runs can register twice against a live
        head-end.

        The active check happens inside the lock, so a tick that recovered while
        this call was waiting is not undone by a second, redundant recovery.
        """

        async def _run() -> None:
            if not self._comms_loss.active:
                return
            await self._recover_from_comms_loss()

        await self._scheduler.run_exclusive("comms_loss", _run)

    def comm_loss_simulation_status(self) -> dict[str, Any]:
        """Report the simulation window and its recovery phase."""
        return self._http.comm_loss_simulation.status()

    def _cancel_comm_loss_simulation_expiry(self) -> None:
        """Stop the expiry timer, unless the caller *is* that timer.

        A timer clearing the window it owns must not cancel itself part-way
        through recovery, and the handle has to stay set so shutdown still has
        something to wait on while that recovery is in flight.
        """
        task = self._comm_loss_simulation_expiry
        if task is None or task is asyncio.current_task():
            return
        task.cancel()
        self._comm_loss_simulation_expiry = None

    async def _stop_comm_loss_simulation_expiry(self) -> None:
        """Cancel the expiry timer and wait for it to actually stop.

        Shutdown uses this rather than the bare cancel: a task merely asked to
        cancel has not run yet, and this one must be finished before the
        resources its clear path would touch are torn down.
        """
        task = self._comm_loss_simulation_expiry
        self._comm_loss_simulation_expiry = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _expire_comm_loss_simulation(self, deadline: float, generation: int) -> None:
        """Close the window on time, with no operator action.

        Sleeps to an absolute monotonic deadline rather than for the requested
        duration: the deadline is fixed when the caller asks, but this task only
        starts once both drains have finished, so sleeping the full duration
        would hold the window open past the ``expires`` already reported.
        """
        try:
            await asyncio.sleep(max(0.0, deadline - time.monotonic()))
        except asyncio.CancelledError:
            return
        async with self._comm_loss_lifecycle:
            if generation != self._comm_loss_generation:
                # A newer window owns the client now. This timer woke too late
                # to matter, and clearing here would disarm somebody else's
                # simulation.
                return
            if not self._http.comm_loss_simulation.active:
                return
            logger.info("Comms-loss simulation reached its deadline; restoring")
            # Cleared through the same path an operator would use, so expiry and
            # a manual clear cannot diverge. The handle is deliberately left
            # set: shutdown waits on it, and this recovery talks to the head-end.
            await self._clear_comm_loss_simulation_locked()

    async def _poll_dcap(self) -> None:
        await self._poll_with_404_recovery(self._do_poll_dcap)

    async def _poll_edev(self) -> None:
        await self._poll_with_404_recovery(self._do_poll_edev)

    async def _poll_fsa(self) -> None:
        await self._poll_with_404_recovery(self._do_poll_fsa)

    async def _poll_derp(self) -> None:
        await self._poll_with_404_recovery(self._do_poll_derp)

    async def _poll_tariff(self) -> None:
        await self._poll_with_404_recovery(self._do_poll_tariff)

    async def _poll_time(self) -> None:
        await self._poll_with_404_recovery(self._do_poll_time)

    async def _poll_connectivity(self) -> None:
        # While subscriptions suppress the resource polls, the probe is the only
        # scheduled request, so its outcomes must count toward restart detection.
        await self._poll_with_404_recovery(self._connectivity_probe)

    async def _do_poll_dcap(self) -> None:
        from py20305.models.sep.sep import DeviceCapability

        logger.debug("Polling dcap")
        self._state.dcap = await self._http.get(self._dcap_path, DeviceCapability)

        # Late MirrorUsagePoint adoption: if the link was absent at discovery but
        # this DeviceCapability now advertises one (the server brought the
        # MirrorUsagePoint function set online after connect), trigger rediscovery
        # so telemetry is wired up without a restart. Rediscovery re-extracts
        # mup_list_href and re-attempts telemetry setup via the structural-change
        # path (_restart_device_telemetry).
        if (
            self._state.mup_list_href is None
            and _extract_href(self._state.dcap.mirror_usage_point_list_link)
            and self._on_structural_change
        ):
            logger.info("MirrorUsagePointListLink now advertised, triggering rediscovery")
            await self._on_structural_change()

    async def _do_poll_edev(self) -> None:
        logger.debug(
            "Polling edev: refreshing end device lists for %d devices", len(self._state.end_devices)
        )
        await refresh_end_device_lists(self._http, self._state)
        # A refresh can add or remove an aggregation or change its list's pollRate.
        self._schedule_aggregation_poll()

    def _schedule_aggregation_poll(self) -> None:
        """Schedule the "adev" poll at the shortest aggregation poll interval.

        The AggregatedDeviceList and AggregationPriority are never subscribed,
        so this poll is never suppressed: an aggregation stays current while a
        subscription suppresses the EndDeviceList poll. Each run reads only the
        aggregations whose own interval has elapsed.
        """
        interval = aggregations_poll_interval(self._state)
        if interval is None:
            return
        if "adev" in self._scheduler.active_keys:
            self._scheduler.set_interval("adev", interval)
        else:
            self._scheduler.schedule("adev", interval, self._poll_aggregations)

    async def _poll_aggregations(self) -> None:
        await self._poll_with_404_recovery(self._do_poll_aggregations)

    async def _do_poll_aggregations(self) -> None:
        await refresh_aggregations(
            self._http, self._state, self._aggregation_reads, time.monotonic()
        )
        # A read can change a list's pollRate, and so the poll's interval.
        self._schedule_aggregation_poll()

    def _subscribed_fsa_hrefs(self) -> set[str]:
        """FSA list hrefs with an active subscription -- rule (r): don't poll them."""
        mgr = self._subscription_manager
        if mgr is None:
            return set()
        return {
            s.subscribed_resource for s in mgr.active_subscriptions if s.resource_type == "FSAList"
        }

    async def _do_poll_fsa(self, *, refresh_all: bool = False) -> None:
        """Refresh the FSA lists; ``refresh_all`` reads the subscribed ones too."""
        logger.debug(
            "Polling fsa: refreshing FSA lists for %d end devices", len(self._state.end_devices)
        )
        # Skip FSA lists we're subscribed to (rule r); a cancelled FSA is still
        # polled while its still-subscribed siblings are not. The poll is
        # suppressed only when every FSA list is subscribed, so a run of it then
        # is the backstop poll, which refreshes them all: skipping them would
        # fetch nothing and miss what a dropped notification carried. A read
        # after a subscription gap refreshes them all too, since the list being
        # recovered is a subscribed one.
        backstop = "fsa" in self._scheduler.suppressed_keys
        removed_programs = await refresh_function_set_assignments(
            self._http,
            self._state,
            skip_hrefs=None if backstop or refresh_all else self._subscribed_fsa_hrefs(),
        )

        # Gap 3: cancel events from removed FSA programs (IEEE 8.8.3)
        if removed_programs:
            logger.info(
                "Cancelling events from %d program(s) due to FSA removal",
                len(removed_programs),
            )
            for program_href in removed_programs:
                self._event_processor.cancel_program(program_href)
                self._state.forget_program(program_href)
                await self._event_processor.release_cancelled_program(program_href)

    async def _do_poll_derp(self) -> None:
        """Refresh the DER programs and their controls, then process the controls.

        Waits for a running rediscovery to finish rebuilding the state first.
        After a failed rediscovery the state is partial, so the programs are not
        refreshed or pruned: only the controls of the programs already known are.
        """
        async with self._program_state_lock:
            if self._rediscovery_error is not None:
                # The last rediscovery failed partway, so the state holds only
                # the EndDevices it walked. Pruning on it would cancel the
                # events of programs on the rest. Leave program removal to the
                # next rediscovery that completes; a failed one is retried on a
                # timer (_schedule_rediscovery_retry).
                logger.debug(
                    "Polling derp: last rediscovery failed; refreshing the controls of "
                    "known programs without pruning programs"
                )
            else:
                logger.debug(
                    "Polling derp: refreshing DER programs for %d end devices",
                    len(self._state.end_devices),
                )
                withdrawn: list[tuple[str, str]] = []
                removed_programs = await self._refresh_programs(withdrawn)
                for program_href in removed_programs:
                    self._event_processor.cancel_program(program_href)
                    await self._event_processor.release_cancelled_program(program_href)
                await self._event_processor.release_withdrawn_devices(withdrawn)
            n_progs = len(self._state.der_programs)
            logger.debug("Polling derp: refreshing controls for %d programs", n_progs)
            await self._refresh_controls()
            await self._process_programs(list(self._state.der_programs))
            # Releases of default values whose program is gone are retried here,
            # since no pass over a program reaches them when no program is left.
            await self._event_processor.settle_pending_removals()
            read = self._read_assignment_hrefs()
        # After the lock is released: the host's callback may call
        # set_assignments, which waits for it.
        await self._programs_read(read)

    async def _do_poll_tariff(self) -> None:
        """Pricing poll: re-walk the tariff tree, then relay any active-interval
        price change to connectors. No-op unless pricing is enabled.

        Waits for a running tariff re-poll to finish rather than skipping, so
        this run reads the newest server state. Then arms the boundary timer.
        """
        async with self._tariff_lock:
            await refresh_tariffs(self._http, self._state)
            await self._tariff_processor.process_tariffs()
        self._arm_tariff_timer()

    def _arm_tariff_timer(self) -> None:
        """Start the timer that re-runs the tariff processor when it is next due.

        Replaces any pending timer. Starts none when the processor has nothing
        due (no later interval boundary and no price fetch to retry) or after
        shutdown started.
        """
        pending = self._tariff_timer
        self._tariff_timer = None
        if pending is not None and pending is not asyncio.current_task():
            pending.cancel()
        if self._shutdown_event.is_set() or self._tariff_processor.next_run_delay() is None:
            return
        self._tariff_timer = asyncio.create_task(
            self._run_tariff_timer(), name="tariff-boundary-timer"
        )

    async def _run_tariff_timer(self) -> None:
        """Run the tariff processor at its next interval boundary, then re-arm.

        Processing uses the schedule already fetched; it does not refresh the
        tariff tree. It waits for a running rediscovery and a running tariff
        re-poll to finish first.
        """
        while True:
            delay = self._tariff_processor.next_run_delay()
            if delay is None:
                return
            if delay <= 0:
                break
            await asyncio.sleep(min(delay, _TARIFF_TIMER_TICK_S))
        while self._rediscovery_lock.locked():
            await asyncio.sleep(_REDISCOVERY_WAIT_INTERVAL_S)
        try:
            async with self._tariff_lock:
                await self._tariff_processor.process_tariffs()
        except Exception:
            logger.warning("Tariff processing at an interval boundary failed", exc_info=True)
        self._arm_tariff_timer()

    async def _cancel_tariff_timer(self) -> None:
        """Cancel the tariff boundary timer and wait for it to stop."""
        task = self._tariff_timer
        self._tariff_timer = None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _do_poll_derp_targeted(
        self, subscribed_resource: str, *, strict: bool = False
    ) -> bool:
        """Fetch controls for the single program that owns *subscribed_resource*.

        Returns True if a targeted refresh was performed, False if the
        resource could not be resolved to a known program (caller should
        fall back to full re-poll). ``strict`` raises a failed fetch instead
        of skipping it. Waits for a running rediscovery to finish rebuilding
        the state first.
        """
        if self._program_source is not None:
            # The source holds the programs: read them all from it again.
            await self._do_poll_derp()
            return True
        async with self._program_state_lock:
            program_href = self._state.find_program_for_resource(subscribed_resource)
            if program_href is None:
                logger.warning(
                    "Cannot resolve %s to a known program, falling back to full re-poll",
                    subscribed_resource,
                )
                return False

            logger.debug(
                "Targeted DERP refresh for program %s (from %s)",
                program_href,
                subscribed_resource,
            )
            found = await refresh_der_controls_for_program(
                self._http, self._state, program_href, strict=strict
            )
            if not found:
                return False
            await self._process_programs([program_href])
            read = {
                href
                for href, assignment in self._state.assignments.items()
                if program_href in assignment.program_hrefs
            }
        # After the lock is released: the host's callback may call
        # set_assignments, which waits for it.
        await self._programs_read(read)
        return True

    async def _do_poll_time(self) -> None:
        """Refresh every Time observation the timebase serves, global and per-FSA.

        Both scopes have to be renewed here. Event classification and timer
        firing read the FSA-scoped offset (IEEE 2030.5 §9.2.3), which
        :meth:`ServerTimebase.offset` prefers over the global one, so a per-FSA
        observation left at its discovery-time value is the offset the client
        actually runs on. Refreshing only the global scope produced a client
        whose reported drift was correct and whose scheduling was not: on a host
        with no NTP, events drifted with the local clock while ``/status`` looked
        healthy the whole time.

        Each distinct href is fetched once and observed for every scope that
        names it. A server commonly points DeviceCapability and every FSA at the
        same ``/tm``, and polling it once per FSA would multiply this poll by the
        FSA count for no new information.

        Isolation is deliberately partial. An error that ``_poll_with_404_recovery``
        exists to act on -- a redirect, or anything the global href answers other
        than 200 -- is re-raised even when other scopes refreshed fine, because
        swallowing it is the same silent failure this method fixes, one level up:
        the global Time href moves, the refresh quietly stops, and the recovery
        that would repair it never runs. The FSA hrefs keep the tolerant path
        that discovery already gives them, where an absent Time resource
        (404/204) means this FSA has none rather than that the server is broken.
        """
        from py20305.models.sep.sep import Time

        # href -> the scopes reading it; None is the global scope. The global
        # href goes in first, so when several fail it is its error that reaches
        # the recovery path -- the one that says the client's own view of the
        # server moved, rather than one FSA's endpoint being down.
        scopes: dict[str, list[str | None]] = {}
        if self._state.time_href:
            scopes.setdefault(self._state.time_href, []).append(None)
        for fsa_href, time_href in self._state.fsa_time_hrefs.items():
            scopes.setdefault(time_href, []).append(fsa_href)

        refreshed = 0
        recoverable: Exception | None = None  # must reach _poll_with_404_recovery
        last_error: Exception | None = None  # any real failure, for a total loss
        for time_href, hrefs in scopes.items():
            is_global = None in hrefs
            try:
                resource = await self._http.get(time_href, Time)
            except Exception as exc:
                if _is_absent_fsa_time(exc, is_global=is_global):
                    # Same reading discovery gives it: this FSA publishes no
                    # Time resource. Not a failure, and not a reason to
                    # rediscover on every poll for the life of the deployment.
                    logger.debug("FSA Time at %s absent; keeping prior observation", time_href)
                    continue
                # Otherwise one unreachable Time resource must not cost the
                # others their refresh: dropping the global observation because
                # an FSA's endpoint is down is how a local failure becomes a
                # fleet-wide clock problem. The stale observation stays until it
                # succeeds.
                last_error = exc
                if recoverable is None and _needs_poll_recovery(exc, is_global=is_global):
                    recoverable = exc
                logger.warning("Time refresh failed at %s; keeping prior observation", time_href)
                continue
            refreshed += 1
            for scope in hrefs:
                if scope is None:
                    self._state.time = resource
                else:
                    self._state.fsa_time[scope] = (time_href, resource)
                observe_time_resource(self._timebase, resource, fsa_href=scope, href=time_href)

        if recoverable is not None:
            # Raised even though other scopes refreshed. Selecting it up front
            # rather than re-raising whichever error came last is what keeps
            # this independent of href iteration order: a global 404 behind an
            # FSA connection error still reaches the rediscovery branch.
            raise recoverable

        if refreshed == 0 and last_error is not None:
            # Isolating each href must not turn a total failure into a success.
            # The caller treats a clean return as proof of contact and clears the
            # failure streak on it, so swallowing the last error here would keep
            # a server that answers nothing looking reachable -- and suppress the
            # rediscovery that recovers from it. Re-raise the original so the
            # 404 and 204 handling upstream still sees the status it needs.
            raise last_error

    async def _note_successful_contact(self) -> None:
        """Clear the poll-failure streak after the server is reachable again.

        Runs after a successful poll *or* a benign 204 (both prove the server
        responded). Gap 4 connectivity-recovery, two regimes:
          * Short failure (count < threshold) -- likely a network blip or brief
            5xx; re-check subscription state but keep current discovery state.
          * Sustained failure (count >= threshold) -- the server probably
            restarted; its in-memory subscription store, telemetry
            MUPs, and resource paths may all differ now, so trigger full
            rediscovery rather than leaving the client half-wired with dead
            subscriptions.
        """
        if self._poll_failure_count == 0:
            return
        recovered_after = self._poll_failure_count
        self._poll_failure_count = 0
        if recovered_after >= _SERVER_RESTART_DETECTION_THRESHOLD:
            logger.info(
                "Server reachable again after %d consecutive poll failures -- "
                "treating as upstream restart and triggering full rediscovery",
                recovered_after,
            )
            # A genuine reconnect: the server's subscription store is presumed gone,
            # so drop any honoured status=1 suppression and re-attempt every desired
            # resource from a clean session. This is the only place the
            # suppression is cleared -- not on every rediscovery.
            if self._subscription_manager is not None:
                self._subscription_manager.clear_resubscribe_suppression()
            callbacks = [*self._reconnect_listeners]
            if self._on_reconnect is not None:
                callbacks.append(self._on_reconnect)
            for callback in callbacks:
                # The failure streak is already cleared, so letting one raise
                # past here would skip the rediscovery for good.
                try:
                    callback()
                except Exception:
                    logger.warning(
                        "reconnect callback raised; continuing with rediscovery",
                        exc_info=True,
                    )
            await self._reregister_own_end_device_if_missing("Upstream restart recovery")
            await self.trigger_rediscovery()
        else:
            logger.info(
                "Connectivity recovered after %d failure(s), re-checking subscriptions",
                recovered_after,
            )
            if self._subscription_manager:
                await self._auto_subscribe()
                # IEEE 2030.5-2023 §8.9.3.4 g): after a perceived loss of
                # connectivity, poll the resources of interest, the subscribed
                # ones included. Their scheduled polls are suppressed, and a
                # notification sent during the loss never arrived.
                await self._repoll_subscribed_resources("a recovered connection")

    async def _poll_with_404_recovery(
        self,
        poll_fn: Callable[[], Awaitable[None]],
    ) -> None:
        contacts = self._http.contacts
        try:
            await poll_fn()
            # A poll that sent no request, such as a backstop poll whose
            # resources are all subscribed, says nothing about the server. Taken
            # as contact, it cleared the failure streak on every cycle, so an
            # outage was never treated as a restart.
            if self._http.contacts != contacts:
                await self._note_successful_contact()

        except Sep2NoContentError:
            # 204 No Content on a polled resource is benign (the resource is
            # present but empty) -- nothing to act on. Must be caught before the
            # generic Sep2ProtocolError below (it's a subclass) so an unexpected
            # 204 can never crash the poll loop (CSIP [GEN.037]). It is still a
            # *successful* contact, though, so it clears the failure streak and
            # runs the same recovery path as a normal poll.
            logger.debug("Poll got 204 No Content; treating as empty (benign)")
            await self._note_successful_contact()
        except Sep2RedirectError as exc:
            # Persistent redirect (the retry loop already retried transient ones):
            # resources moved, so re-discover from dcap (IEEE 2030.5 §5.5.2.7)
            # rather than propagating an error.
            logger.info("Poll got redirect -> %s; triggering rediscovery", exc.location or "(none)")
            self._poll_failure_count = 0
            await self.trigger_rediscovery()
        except Sep2ProtocolError as exc:
            self._poll_failure_count += 1
            if exc.status_code == 404:
                logger.warning("Got 404 during poll, triggering rediscovery")
                self._poll_failure_count = 0
                await self.trigger_rediscovery()
            else:
                raise
        except Sep2PayloadError as exc:
            # Server replied 200 but body was malformed/empty. This is an
            # operational issue with the upstream, not a client bug. Log a
            # clean one-line warning -- the message already includes the
            # path, length, and snippet -- and continue polling.
            self._poll_failure_count += 1
            logger.warning("Poll skipped due to unparseable response: %s", exc)
        except Exception:
            self._poll_failure_count += 1
            raise

    async def poll_now(self) -> int:
        """Trigger an immediate DER program control poll.

        Unlike trigger_rediscovery(), this does NOT reset the event processor
        or re-run discovery. It simply refreshes DERControl lists for all
        known programs and processes any new/changed controls through the
        existing event processor.

        Returns the number of programs polled.
        """
        logger.info("Immediate derp poll requested")
        await self._do_poll_derp()
        n = len(self._state.der_programs)
        logger.info("Immediate derp poll complete: %d program(s)", n)
        return n

    def _update_poll_suppression(self) -> None:
        """Suppress or unsuppress polls based on active subscriptions."""
        mgr = self._subscription_manager
        if mgr is None:
            return

        active_poll_keys = {
            _RESOURCE_TYPE_TO_POLL_KEY[rt]
            for rt in mgr.subscribed_resource_types()
            if rt in _RESOURCE_TYPE_TO_POLL_KEY
        }

        # FSA granularity: the "fsa" poll refreshes every
        # end device's FSA list, but suppression is per-key -- so a single
        # subscribed FSA would suppress polling of a *different*, cancelled FSA on
        # another EndDevice, losing its structural changes. Keep the fsa poll
        # running whenever a discovered FSA list is NOT actively subscribed (it
        # needs poll-only observation); _do_poll_fsa skips the subscribed ones
        # (rule r), so the still-subscribed siblings are never redundantly polled.
        subscribed_fsa = self._subscribed_fsa_hrefs()
        all_fsa = {
            _extract_href(ed.device.function_set_assignments_list_link)
            for ed in self._state.end_devices.values()
        }
        all_fsa.discard(None)
        if all_fsa - subscribed_fsa:
            active_poll_keys.discard("fsa")

        # Keep the tariff poll running even when subscribed. The boundary timer
        # relays interval starts and ends from the schedule already fetched; the
        # poll re-reads the schedule and re-arms that timer, and the
        # subscription only speeds up pickup of schedule edits between polls.
        active_poll_keys.discard("tariff")

        # A process with a program source reads its programs from the source on
        # the program poll, and subscribes to none of them, so the poll runs
        # whatever another process subscribed to.
        if self._program_source is not None:
            active_poll_keys.discard("derp")

        # Suppress keys covered by subscriptions
        for key in active_poll_keys:
            self._scheduler.suppress(key)

        # Unsuppress keys no longer covered
        for key in _RESOURCE_TYPE_TO_POLL_KEY.values():
            if key not in active_poll_keys:
                self._scheduler.unsuppress(key)

    def _find_agg_sub_href(self) -> str | None:
        """Find the client device's SubscriptionListLink href.

        Falls back to the one discovery recorded from an EndDevice the device
        filter left out, so a process acting for none of the EndDevices that
        carry the link can still subscribe.
        """
        for edev_state in self._state.end_devices.values():
            if edev_state.subscription_list_href:
                return edev_state.subscription_list_href
        return self._state.subscription_list_href

    def _compute_desired_subscriptions(self) -> set[tuple[str, str]]:
        """Return the set of (subscribed_resource, resource_type) tuples to subscribe to.

        Pure function over DiscoveredState -- no I/O. Used by both
        ``_auto_subscribe`` and ``trigger_rediscovery`` reconciliation.
        """
        desired: set[tuple[str, str]] = set()

        # EndDeviceList
        edev_list_href = _extract_href(
            self._state.dcap.end_device_list_link if self._state.dcap else None
        )
        # A program-only process walks no EndDevice and does not need the list.
        if edev_list_href and self._assignments is None:
            desired.add((edev_list_href, "EndDeviceList"))

        for edev_state in self._state.end_devices.values():
            # FSAList (only if server advertises subscribable)
            fsa_href = _extract_href(edev_state.device.function_set_assignments_list_link)
            if fsa_href and edev_state.fsa_list_subscribable:
                desired.add((fsa_href, "FSAList"))

            # DERProgramList per FSA (only if server advertises subscribable)
            if edev_state.derp_list_subscribable:
                for fsa in edev_state.fsa_list:
                    derp_href = _extract_href(fsa.derprogram_list_link)
                    if derp_href:
                        desired.add((derp_href, "DERProgramList"))

        # DERProgramList per assignment of a program-only process
        for assignment in self._state.assignments.values():
            if assignment.derp_list_href and assignment.derp_list_subscribable:
                desired.add((assignment.derp_list_href, "DERProgramList"))

        # DERControlList and DefaultDERControl per program. A process with a
        # program source leaves these to the process that reads the programs.
        programs = self._state.der_programs if self._program_source is None else {}
        for derp_state in programs.values():
            derc_href = _extract_href(derp_state.program.dercontrol_list_link)
            if derc_href and derp_state.derc_list_subscribable:
                desired.add((derc_href, "DERControlList"))
            dderc_href = _extract_href(derp_state.program.default_dercontrol_link)
            if dderc_href and derp_state.dderc_subscribable:
                desired.add((dderc_href, "DefaultDERControl"))

        # TimeTariffIntervalList per rate component (Pricing; only if subscribable).
        # tariff_profiles is only populated when pricing is enabled, but gate
        # explicitly so intent is clear.
        if self._state.pricing_enabled:
            for tp_state in self._state.tariff_profiles.values():
                for rc_state in tp_state.rate_components:
                    if rc_state.tti_list_subscribable and rc_state.tti_list_href:
                        desired.add((rc_state.tti_list_href, "TimeTariffIntervalList"))

        return desired

    async def _auto_subscribe(self) -> None:
        """Subscribe to key resources using the client's SubscriptionListLink."""
        mgr = self._subscription_manager
        if mgr is None:
            return

        agg_sub_href = self._find_agg_sub_href()
        if not agg_sub_href:
            # The server didn't expose a SubscriptionListLink on any discovered
            # EndDevice, so there's nowhere to POST a Subscription resource and the
            # client silently falls back to polling. CSIP CORE-018 Setup #1
            # requires servers that support subscriptions to include this link on
            # the client's EndDevice; without it the ``subscribable`` attribute is
            # an empty advertisement. Warn once so this isn't invisible.
            if not self._no_sub_link_warned:
                logger.warning(
                    "Subscriptions disabled: server did not expose a "
                    "SubscriptionListLink on any discovered EndDevice. Falling "
                    "back to polling. (CSIP CORE-018 Setup #1 requires the "
                    "EndDevice for this client's SFDI/LFDI to include a "
                    "SubscriptionListLink when the server supports subscriptions.)"
                )
                self._no_sub_link_warned = True
            return

        if self._no_sub_link_warned:
            logger.info(
                "Subscriptions now available: SubscriptionListLink discovered at %s",
                agg_sub_href,
            )
            self._no_sub_link_warned = False

        for resource, rtype in self._compute_desired_subscriptions():
            if mgr.resubscribe_suppressed(resource):
                # Server cancelled this resource's subscription (status=1); honour
                # it (poll-only) instead of re-subscribing. Cleared on rediscovery.
                continue
            await mgr.subscribe(agg_sub_href, resource, rtype)
        # Reads the resources whose subscription replaced a lost one.
        await mgr.report_reestablished()

    async def _on_subscriptions_reestablished(self, resources: list[tuple[str, str]]) -> None:
        """Read each resource whose subscription was just re-established.

        IEEE 2030.5-2023 §8.9.3.4 g): no notification covers a change made while
        the subscription was missing.
        """
        await self._repoll_resources(resources, "a re-established subscription")

    async def _repoll_resources(self, resources: list[tuple[str, str]], reason: str) -> None:
        """Read each ``(resource, resource type)`` now and act on what it holds.

        A DERControlList or DefaultDERControl is read for its program alone; a
        DERProgramList, FSAList, EndDeviceList or tariff list by the poll that
        covers it. While a rediscovery runs, each read is deferred until it
        finishes. A failure is logged and left to the resource's scheduled poll.
        """
        if self._rediscovery_lock.locked():
            # The rediscovery may already have read these resources before the
            # change, so read each again once it finishes.
            for resource, rtype in resources:
                self._schedule_notification_followup(resource, rtype, after_dedup_window=False)
            return
        kinds = {rtype for _resource, rtype in resources}
        controls = [r for r, t in resources if t in ("DERControlList", "DefaultDERControl")]
        polls: list[Callable[[], Awaitable[Any]]] = []
        if "EndDeviceList" in kinds:
            polls.append(self._do_poll_edev)
        if "FSAList" in kinds:
            polls.append(partial(self._do_poll_fsa, refresh_all=True))
        if "DERProgramList" in kinds:
            # The full program poll also reads every DERControlList and default.
            polls.append(self._do_poll_derp)
            controls = []
        if kinds & {"TariffProfileList", "TimeTariffIntervalList"}:
            polls.append(self._do_poll_tariff)
        for resource in dict.fromkeys(controls):
            polls.append(partial(self._repoll_control_resource, resource))
        logger.info("Reading %s after %s", ", ".join(sorted(r for r, _ in resources)), reason)
        for poll in polls:
            try:
                await poll()
            except Exception:
                logger.warning("Reading resources after %s failed", reason, exc_info=True)

    async def _repoll_control_resource(self, resource: str) -> None:
        """Read one program's controls, or every program's when the program is unknown."""
        if not await self._do_poll_derp_targeted(resource):
            await self._do_poll_derp()

    async def _repoll_subscribed_resources(self, reason: str) -> None:
        """Read every resource that has an active subscription."""
        mgr = self._subscription_manager
        if mgr is None:
            return
        resources = [(s.subscribed_resource, s.resource_type) for s in mgr.active_subscriptions]
        if resources:
            await self._repoll_resources(resources, reason)

    async def process_notification(self, notification: bytes | Notification) -> bool:
        """Process one notification received by any process acting as this client.

        For a host that receives notifications in one process and processes them
        in another: the listener's ``forward`` hands the raw body to the host,
        the host queues it, and the process acting for the affected EndDevice
        calls this with it. ``notification`` is the raw XML body as the server
        sent it, or a parsed Notification.

        Returns True when this process acted on the notification, False when it
        did not: it concerns no EndDevice this process acts for (see
        :meth:`acts_for_resource`), or a loss-of-communications simulation is
        running, during which notifications are dropped as the listener drops
        them. A host can therefore deliver every notification to every process.

        Raises ``ValueError`` when the body is not a valid Notification. An
        error while acting on it (a failed GET, or a failed rediscovery the
        notification started) is raised to the caller, so the host can keep the
        notification and retry it; a retry is not skipped as a duplicate. A
        notification that arrives while a rediscovery is running is left to
        that rediscovery and counts as acted on.
        """
        from py20305.models.sep.sep import Notification
        from py20305.subscription.notification_server import (
            parse_notification,
            validate_notification,
        )

        if isinstance(notification, Notification):
            parsed = notification
        else:
            try:
                parsed = parse_notification(notification)
            except Exception as exc:
                raise ValueError(f"not a valid IEEE 2030.5 Notification: {exc}") from exc
            if not validate_notification(parsed, notification):
                raise ValueError("not a valid IEEE 2030.5 Notification: xsi:type mismatch")
        if self._http.comm_loss_simulation.active:
            logger.info(
                "Notification for %s dropped: comms-loss simulation active",
                parsed.subscribed_resource or "<unknown>",
            )
            return False
        return await self._handle_notification(parsed, raise_failures=True)

    def acts_for_resource(self, href: str) -> bool:
        """Return whether a notification about ``href`` concerns this process.

        Always True without a device filter. With one, True for the
        EndDeviceList, for the EndDevices this process acts for and their
        FunctionSetAssignmentsLists, for the DERProgramLists of their
        FunctionSetAssignments, for their DERPrograms with their DERControlLists
        and DefaultDERControls, and for the Pricing resources it reads. Also
        True while a rediscovery is running, because the discovered state is
        being rebuilt then and the rediscovery deals with what arrives. A
        notification that reports a resource cancelled, moved, changed or
        deleted is not left to a running rediscovery: the client matches it
        against the EndDevices this process acted for when the rediscovery
        began, and those it has found since. After a rediscovery that failed,
        the hrefs this process acted for before it still count, so a
        notification retried after the failure is not dropped.

        A program-only process (``assignments``) acts for its assignments,
        their DERProgramLists, and the DERPrograms with their DERControlLists
        and DefaultDERControls. A process with a program source never acts for
        the DERProgramLists and DERPrograms it takes from the source.
        """
        if self._program_source is not None and href in self._provided_hrefs():
            return False
        if not self._limits_scope() or self._rediscovery_lock.locked():
            return True
        return href in self._scope()

    @staticmethod
    def _held_uri(mgr: SubscriptionManager, notification: Notification) -> str:
        """Return the URI the client holds the notification's subscription by.

        A server may name the subscription by an absolute URI where the
        client holds it by a path, or the reverse. Falls back to the
        notification's URI when the client holds no matching subscription.
        """
        uri = notification.subscription_uri
        if not uri:
            return uri
        return mgr.held_subscription(uri, notification.subscribed_resource) or uri

    def _provided_hrefs(self) -> set[str]:
        """Return the program resources the source provides, with the earlier set when it applies.

        The earlier set applies while a rediscovery runs and after one that
        failed, because the discovered state is then incomplete.
        """
        provided = self._provided_resource_hrefs()
        if self._rediscovery_lock.locked() or self._rediscovery_error is not None:
            provided |= self._provided_before_rediscovery
        return provided

    def _scope(self) -> set[str]:
        """Return the hrefs this process acts for, with the earlier scope when it applies.

        The earlier scope applies while a rediscovery runs and after one that
        failed, because the discovered state is then incomplete.
        """
        scope = self._scoped_resource_hrefs()
        if self._rediscovery_lock.locked() or self._rediscovery_error is not None:
            scope |= self._scope_before_rediscovery
        return scope

    def _acts_for_notification(self, href: str, status: int) -> bool:
        """Return whether a notification with ``status`` about ``href`` concerns this process."""
        if not self._limits_scope() or status == STATUS_DEFAULT:
            return self.acts_for_resource(href)
        return href in self._scope()

    def _scoped_resource_hrefs(self) -> set[str]:
        """Return the hrefs a notification may name that concern this process."""
        state = self._state
        hrefs: set[str | None] = set()
        if state.dcap is not None and self._assignments is None:
            hrefs.add(_extract_href(state.dcap.end_device_list_link))
        for edev_href, edev_state in state.end_devices.items():
            hrefs.add(edev_href)
            hrefs.add(_extract_href(edev_state.device.function_set_assignments_list_link))
            for fsa in edev_state.fsa_list:
                hrefs.add(fsa.href)
                if self._program_source is None:
                    hrefs.add(_extract_href(fsa.derprogram_list_link))
                hrefs.add(_extract_href(fsa.tariff_profile_list_link))
        for assignment in state.assignments.values():
            hrefs.add(assignment.href)
            hrefs.add(assignment.derp_list_href)
        programs = state.der_programs if self._program_source is None else {}
        for program_href, derp_state in programs.items():
            hrefs.add(program_href)
            hrefs.add(_extract_href(derp_state.program.dercontrol_list_link))
            hrefs.add(_extract_href(derp_state.program.default_dercontrol_link))
        for tp_href, tp_state in state.tariff_profiles.items():
            hrefs.add(tp_href)
            for rc_state in tp_state.rate_components:
                hrefs.add(rc_state.tti_list_href)
        return {href for href in hrefs if href}

    async def _handle_notification(
        self, notification: object, *, raise_failures: bool = False
    ) -> bool:
        """Process a received IEEE 2030.5 notification.

        Returns False when the notification was not acted on.
        ``raise_failures`` raises the error of a rediscovery the notification
        started and that failed, instead of only reporting it.

        Routes STATUS_DEFAULT notifications based on subscribed_resource path:
        - DERControlList changes (/derc): re-poll DERPs (fast path)
        - EndDevice/FSA/DERProgram changes: trigger full rediscovery (structural)

        STATUS_RESOURCE_DELETED with an EndDevice path triggers device removal.
        """
        from py20305.models.sep.sep import Notification

        if not isinstance(notification, Notification):
            logger.warning("Unexpected notification type: %s", type(notification))
            return False

        mgr = self._subscription_manager
        if mgr is None:
            return False

        if not self._acts_for_notification(notification.subscribed_resource, notification.status):
            logger.debug(
                "Ignoring notification for %s: no EndDevice this process acts for",
                notification.subscribed_resource,
            )
            return False

        # Dedup: a notification for a resource processed in the last 5 s is not
        # processed now. It may report a newer change than the one processed, so
        # it schedules one follow-up re-poll for when the window ends; further
        # suppressed notifications join that follow-up. The latest state is
        # therefore always read, at most one window late.
        # Only STATUS_DEFAULT (data-change) notifications are deduped. Lifecycle
        # statuses (cancel/moved/definition-changed/deleted) are distinct one-shot
        # events, never duplicates of a preceding change -- deduping them swallows
        # a cancellation that arrives right after a change for the same resource
        # (conformance test ERR-002: add_fsa_err status=0 then cancel_subscriptions status=1
        # on /edev/2/fsa), so the cancellation is never honoured. Re-processing a
        # lifecycle notification is idempotent, so exempting them is safe.
        # Exception 1: a structural notification arriving while rediscovery is running must
        # not be completely lost — set the pending flag so the running rediscovery loops
        # once more and picks up the change.
        # Exception 2: DERControlList / DefaultDERControl notifications skip dedup entirely.
        # The targeted-fetch handler is a single GET against one URL, so it's cheap to repeat,
        # and burst notifications (e.g. conformance test BASIC-015's 23-call
        # cancel_derc) must each be
        # processed — deduping them means we only see snapshots from the earliest notifications
        # and miss the trailing state where the burst's later cancellations apply.
        # Exception 3: TariffProfileList / TimeTariffIntervalList notifications skip dedup.
        # A second price change within the window would otherwise wait for the next tariff
        # poll (hourly by default). The re-poll relays a price only when the active
        # interval changed, so repeating it sends no duplicate price.
        # Classify by the subscription's topology-derived resource_type (naming-
        # independent); the path heuristics inside _is_control/_is_structural are
        # only the fallback when this subscription isn't tracked.
        resource_type = mgr.resource_type_for(notification.subscription_uri)

        # List/non-list filter: non-list subscriptions should not fire on list
        # changes. Checked before dedup, so an ignored notification neither
        # starts a dedup window nor schedules a follow-up re-poll.
        if not mgr.should_process_notification(
            notification.subscription_uri, notification.subscribed_resource
        ):
            logger.debug(
                "Ignoring notification (list/non-list filter) for %s",
                notification.subscribed_resource,
            )
            return False

        if (
            notification.status == STATUS_DEFAULT
            and not self._is_control(notification.subscribed_resource, resource_type)
            and not self._is_tariff(notification.subscribed_resource, resource_type)
            and mgr.is_duplicate_notification(notification.subscribed_resource)
        ):
            if self._is_structural(notification.subscribed_resource, resource_type) and (
                self._rediscovery_lock.locked()
            ):
                # The running rediscovery loops once more and reads the change.
                self._rediscovery_pending = True
            else:
                self._schedule_notification_followup(
                    notification.subscribed_resource, resource_type
                )
            logger.debug(
                "Deferring duplicate notification for %s", notification.subscribed_resource
            )
            return False

        import time

        if notification.status == STATUS_DEFAULT:
            mgr.record_notification(
                StoredNotification(
                    subscribed_resource=notification.subscribed_resource,
                    status=notification.status,
                    subscription_uri=notification.subscription_uri,
                    created_at=time.time(),
                )
            )
            try:
                await self._route_default_notification(
                    notification.subscribed_resource,
                    resource_type,
                    raise_failures=raise_failures,
                )
            except Exception:
                # Let a redelivery of this notification through the dedup window.
                mgr.forget_notification(notification.subscribed_resource)
                raise
        elif notification.status == STATUS_CANCELLED:
            held = (
                mgr.held_subscription(
                    notification.subscription_uri, notification.subscribed_resource
                )
                if notification.subscription_uri
                else None
            )
            if notification.subscription_uri and held is None:
                # Not a subscription this client holds: one it DELETEd itself (a
                # server that removes a subscription sends status=1 even then),
                # or a URI the client holds for another resource. Nothing of the
                # client's was cancelled, so nothing is suppressed.
                logger.info(
                    "Ignoring status=1 for %s: %s is not a subscription this client holds",
                    notification.subscribed_resource,
                    notification.subscription_uri,
                )
                return False
            # Server cancelled with no further info (rule n, status=1). Honour it:
            # stop treating the sub as active and DON'T auto-re-subscribe -- fall
            # back to polling the resource (permitted once the sub is inactive per
            # rule r). The suppression persists across rediscovery and is cleared
            # only on a genuine reconnect, so an unrelated rediscovery
            # can't undo the honoured cancellation. The record is looked up and
            # marked under the URI the client holds it by, which may differ in
            # form from the notification's.
            held_uri = held or notification.subscription_uri
            resource_type = mgr.resource_type_for(held_uri)
            mgr.mark_cancelled(held_uri)
            mgr.remove_notifications_for(notification.subscribed_resource)
            mgr.suppress_resubscribe(notification.subscribed_resource)
            self._update_poll_suppression()
            # The resource is polled from here on, but its next scheduled poll
            # can be a full interval away. Read it now (§8.9.3.4 g).
            if resource_type is not None:
                await self._repoll_resources(
                    [(notification.subscribed_resource, resource_type)],
                    "a subscription the server cancelled",
                )
        elif notification.status == STATUS_RESOURCE_MOVED:
            # Resource URI changed -> the server terminated the sub (rule h,
            # status=2). Record the new location for visibility, then rediscover
            # so we re-subscribe at the resource's new URI (discovery walks the
            # tree; new_resource_uri alone lacks the resource_type/context).
            mgr.mark_cancelled(self._held_uri(mgr, notification))
            self._update_poll_suppression()
            if notification.new_resource_uri:
                mgr.record_notification(
                    StoredNotification(
                        subscribed_resource=notification.subscribed_resource,
                        status=notification.status,
                        subscription_uri=notification.subscription_uri,
                        created_at=time.time(),
                        new_resource_uri=notification.new_resource_uri,
                    )
                )
            await self._rediscover_for_notification(raise_failures)
        elif notification.status == STATUS_DEFINITION_CHANGED:
            mgr.mark_cancelled(self._held_uri(mgr, notification))
            self._update_poll_suppression()
        elif notification.status == STATUS_RESOURCE_DELETED:
            mgr.mark_cancelled(self._held_uri(mgr, notification))
            self._update_poll_suppression()
            await self._handle_resource_deleted(
                notification.subscribed_resource, raise_failures=raise_failures
            )
        return True

    async def _rediscover_for_notification(self, raise_failures: bool) -> None:
        """Rediscover after a structural notification.

        Calls the structural-change callback instead when one is set. With
        ``raise_failures``, raises the error of a rediscovery pass that failed.
        A call that joins a rediscovery already running returns at once: that
        rediscovery runs again and handles the change.
        """
        if self._on_structural_change:
            await self._on_structural_change()
            return
        joined = self._rediscovery_lock.locked()
        if await self.trigger_rediscovery() or joined or not raise_failures:
            return
        if self._rediscovery_error is not None:
            raise self._rediscovery_error
        raise RuntimeError("rediscovery failed")

    def _schedule_notification_followup(
        self,
        subscribed_resource: str,
        resource_type: str | None,
        *,
        after_dedup_window: bool = True,
    ) -> None:
        """Schedule one re-poll of ``subscribed_resource``.

        With ``after_dedup_window`` the re-poll waits for the resource's dedup
        window to end; without it, it runs as soon as no rediscovery is running.
        Every re-poll waits for a running rediscovery to finish first.

        Does nothing when a follow-up for the resource is already pending, when
        the subscription manager says none is needed, or after shutdown started.
        """
        mgr = self._subscription_manager
        if (
            mgr is None
            or self._shutdown_event.is_set()
            or subscribed_resource in self._notification_followups
        ):
            return
        delay: float | None = None
        if after_dedup_window:
            delay = mgr.followup_delay(subscribed_resource)
            if delay is None:
                return
        task = asyncio.create_task(
            self._run_notification_followup(subscribed_resource, resource_type, delay),
            name=f"notification-followup:{subscribed_resource}",
        )
        self._notification_followups[subscribed_resource] = task
        self._live_followups.add(task)
        task.add_done_callback(self._live_followups.discard)

    async def _run_notification_followup(
        self, subscribed_resource: str, resource_type: str | None, delay: float | None
    ) -> None:
        """Route a data-change notification for the resource once it is due.

        With a ``delay``, wait that many seconds; if a notification for the
        resource was processed meanwhile, the window restarted, so wait for the
        new window to end. Then wait for any running rediscovery to finish.
        """
        mgr = self._subscription_manager
        try:
            while delay is not None:
                await asyncio.sleep(delay)
                if mgr is None or not mgr.is_duplicate_notification(subscribed_resource):
                    break
                delay = mgr.followup_delay(subscribed_resource) or 0.0
            while self._rediscovery_lock.locked():
                await asyncio.sleep(_REDISCOVERY_WAIT_INTERVAL_S)
        finally:
            # Removed before routing, so a notification suppressed during the
            # re-poll schedules a new follow-up rather than being dropped.
            if self._notification_followups.get(subscribed_resource) is asyncio.current_task():
                del self._notification_followups[subscribed_resource]
        logger.info("Re-polling %s after a deferred notification", subscribed_resource)
        try:
            await self._route_default_notification(subscribed_resource, resource_type)
        except Exception:
            if mgr is not None:
                mgr.forget_notification(subscribed_resource)
            logger.warning("Follow-up re-poll for %s failed", subscribed_resource, exc_info=True)

    async def _cancel_notification_followups(self) -> None:
        """Cancel the pending follow-up re-polls and wait for them to stop."""
        tasks = list(self._live_followups)
        self._notification_followups.clear()
        self._live_followups.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def _is_structural(self, resource_path: str, resource_type: str | None = None) -> bool:
        """Classify a notification as structural (EndDevice/FSA -> rediscovery).

        Prefers the subscription's topology-derived ``resource_type`` (naming-
        independent); falls back to the path heuristic only when the type is
        unknown (the notification's subscription isn't tracked locally).
        """
        if resource_type is not None:
            return resource_type in _STRUCTURAL_RESOURCE_TYPES
        return self._is_structural_resource(resource_path)

    def _is_control(self, resource_path: str, resource_type: str | None = None) -> bool:
        """Classify a notification as a control change (DERControl -> targeted fetch).

        Prefers ``resource_type``; falls back to the path heuristic when unknown.
        """
        if resource_type is not None:
            return resource_type in _CONTROL_RESOURCE_TYPES
        return self._is_control_resource(resource_path)

    def _is_structural_resource(self, resource_path: str) -> bool:
        """Return True if the resource path represents a structural change.

        Path-heuristic fallback used when the notification's subscription type
        isn't known. Only EndDevice and FSA changes require full rediscovery (they
        alter the device mapping); DERProgram and DERControl changes are handled
        by a lighter re-poll via ``_do_poll_derp``.
        """
        path = resource_path.rstrip("/")
        parts = path.strip("/").split("/")
        if not parts:
            return True

        has_control = "derc" in parts or "dderc" in parts
        has_program = "derp" in parts

        # EndDeviceList (/edev) or a single EndDevice (/edev/<id>). Match ``edev``
        # as a path segment near the end rather than at position 0, so a server
        # base-path prefix (e.g. /api/v2/edev) still resolves. Deeper paths
        # (.../edev/<id>/fsa, .../der/...) fall through to the fsa branch.
        if "edev" in parts:
            edev_idx = parts.index("edev")
            if len(parts) - edev_idx <= 2:
                return True

        # FSA changes (contains /fsa but not /derp or /derc)
        return "fsa" in parts and not has_program and not has_control

    @staticmethod
    def _is_control_resource(resource_path: str) -> bool:
        """Return True if the path is a DERControlList or DefaultDERControl.

        These are candidates for targeted fetch (single-program refresh)
        rather than a full re-poll of all programs.
        """
        path = resource_path.rstrip("/")
        return path.endswith("/derc") or path.endswith("/dderc")

    def _is_tariff(self, resource_path: str, resource_type: str | None = None) -> bool:
        """Classify a notification as a Pricing change (tariff -> tariff re-poll).

        Prefers ``resource_type``; falls back to the path heuristic when unknown.
        """
        if resource_type is not None:
            return resource_type in _TARIFF_RESOURCE_TYPES
        return self._is_tariff_resource(resource_path)

    @staticmethod
    def _is_tariff_resource(resource_path: str) -> bool:
        """Return True if the path is a TariffProfileList or TimeTariffIntervalList.

        Path-heuristic fallback used when the subscription's type isn't tracked.
        The tariff tree convention is ``/tp/<n>/rc/<n>/tti`` (see the Pricing plan).
        """
        path = resource_path.rstrip("/")
        return path.endswith("/tti") or path.endswith("/tp")

    async def _route_default_notification(
        self,
        subscribed_resource: str,
        resource_type: str | None = None,
        *,
        raise_failures: bool = False,
    ) -> None:
        """Route a STATUS_DEFAULT notification based on resource type.

        ``resource_type`` (the subscription's topology-derived type) drives the
        classification when known; otherwise the path heuristic is the fallback.
        ``raise_failures`` raises the error of a rediscovery that failed.
        """
        if self._is_structural(subscribed_resource, resource_type):
            logger.info(
                "Structural change notification for %s, triggering rediscovery",
                subscribed_resource,
            )
            await self._rediscover_for_notification(raise_failures)
        else:
            # Defer the re-poll while rediscovery is in progress: the device
            # mapping is in flux and process_controls would produce incorrect
            # results. The rediscovery may already have read this resource before
            # the change, so re-poll once it finishes.
            if self._rediscovery_lock.locked():
                logger.debug(
                    "Deferring re-poll for %s until rediscovery finishes",
                    subscribed_resource,
                )
                self._schedule_notification_followup(
                    subscribed_resource, resource_type, after_dedup_window=False
                )
                return

            # Pricing change: refresh the tariff tree and relay any active-interval
            # price change (parallel to the DER path; not a control or structural).
            if self._is_tariff(subscribed_resource, resource_type):
                logger.info(
                    "Tariff change notification for %s, re-polling tariffs",
                    subscribed_resource,
                )
                await self._do_poll_tariff()
                return

            # Targeted fetch for DERControlList / DefaultDERControl notifications
            if self._is_control(subscribed_resource, resource_type):
                logger.info(
                    "Control change notification for %s, targeted fetch",
                    subscribed_resource,
                )
                # Record ancestor paths in the dedup cache BEFORE the targeted
                # fetch's awaits. The server sends a sibling DERProgramList
                # notification alongside the DERControlList one (its
                # DERControlListLink.all count changed); recording ancestry up
                # front suppresses that sibling instead of letting it race ahead
                # into a redundant full re-poll during our await window. Recorded
                # unconditionally: on the rare targeted-fetch failure we fall
                # through to a full re-poll below, which covers the sibling too.
                mgr = self._subscription_manager
                if mgr:
                    mgr.record_notification_ancestry(subscribed_resource)
                targeted = (
                    self._do_poll_derp_targeted(subscribed_resource, strict=True)
                    if raise_failures
                    else self._do_poll_derp_targeted(subscribed_resource)
                )
                if await targeted:
                    return
                logger.info(
                    "Targeted fetch failed for %s, falling back to full re-poll",
                    subscribed_resource,
                )

            logger.info(
                "Control change notification for %s, re-polling DERPs",
                subscribed_resource,
            )
            await self._do_poll_derp()

    async def _handle_resource_deleted(
        self, subscribed_resource: str, *, raise_failures: bool = False
    ) -> None:
        """Handle STATUS_RESOURCE_DELETED notification.

        If the deleted resource is an EndDevice, call the device-removal callback.
        Otherwise trigger rediscovery; ``raise_failures`` raises its error if it fails.
        """
        path = subscribed_resource.rstrip("/")
        parts = path.strip("/").split("/")

        # EndDevice deletion: /edev/X (exactly 2 segments)
        if len(parts) == 2 and parts[0] == "edev":
            logger.info("EndDevice deleted: %s", subscribed_resource)
            if self._on_device_removed:
                await self._on_device_removed(subscribed_resource)
            return

        # Other resource deletions trigger rediscovery
        logger.info("Resource deleted: %s, triggering rediscovery", subscribed_resource)
        await self._rediscover_for_notification(raise_failures)

    def _schedule_rediscovery_retry(self) -> None:
        """Retry a failed rediscovery after a delay that doubles on each failure.

        Runs in its own task: a rediscovery cancels the poll tasks, which may
        include the task whose poll started the failed pass. A retry that is
        already waiting is kept.
        """
        if self._shutdown_event.is_set():
            return
        task = self._rediscovery_retry_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            return
        delay = self._rediscovery_retry_delay
        self._rediscovery_retry_delay = min(delay * 2, _REDISCOVERY_RETRY_MAX_S)
        self._rediscovery_retry_task = asyncio.create_task(
            self._retry_rediscovery(delay), name="rediscovery-retry"
        )

    async def _retry_rediscovery(self, delay: float) -> None:
        """Wait ``delay`` seconds, then run the rediscovery again.

        The task stays tracked until it finishes, so shutdown cancels a retry
        whose rediscovery or rediscovery callback is still running.
        """
        try:
            await asyncio.sleep(delay)
            logger.info("Retrying rediscovery after a failed pass")
            await self.trigger_rediscovery()
        finally:
            if self._rediscovery_retry_task is asyncio.current_task():
                self._rediscovery_retry_task = None

    def _stop_rediscovery_retry(self) -> None:
        """Cancel a waiting retry and reset its delay after a rediscovery completes.

        A retry that is the running task is left tracked: it clears itself when
        it finishes.
        """
        self._rediscovery_retry_delay = _REDISCOVERY_RETRY_INITIAL_S
        task = self._rediscovery_retry_task
        if task is None or task is asyncio.current_task():
            return
        self._rediscovery_retry_task = None
        if not task.done():
            task.cancel()

    async def _cancel_rediscovery_retry(self) -> None:
        """Cancel a waiting rediscovery retry and wait for it to stop."""
        task = self._rediscovery_retry_task
        self._rediscovery_retry_task = None
        if task is None or task.done() or task is asyncio.current_task():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def trigger_rediscovery(self) -> bool:
        """Re-run discovery and restart polling. Safe to call concurrently.

        If called while rediscovery is already running, sets a pending flag so
        the running rediscovery will loop once more after completing. This ensures
        structural change notifications received mid-run are not silently dropped.

        Returns True when a rediscovery pass completed (state rebuilt, polls
        re-armed); False when discovery raised (polls are still re-armed so the
        heartbeat can recover) or when the call coalesced into an already-running
        rediscovery. Most callers ignore the result; the comms-loss recovery path
        uses it to avoid clearing the outage gate on a failed re-poll.
        """
        if self._shutdown_event.is_set():
            return False
        if self._rediscovery_lock.locked():
            self._rediscovery_pending = True
            logger.debug("Rediscovery already in progress, will re-run after completion")
            return False

        # The assignments whose programs the last completed pass read. The host
        # is told after the lock is released: its callback may call
        # set_assignments, which waits for the lock.
        read_assignments: set[str] = set()
        failed = False
        async with self._rediscovery_lock:
            passes = 0
            # A status=1 resubscribe-suppression is deliberately NOT cleared here.
            # Rediscovery is frequent (structural-change notifications trigger it),
            # so clearing on every pass would undo an honoured server cancellation
            # -- a status=1 that lands just before an unrelated rediscovery would be
            # wiped and the resource re-subscribed. The suppression is
            # cleared only on a genuine reconnect (upstream-restart detection in
            # _note_successful_contact), where the server's subscription store is
            # presumed gone. The cancelled resource is still observed via polling
            # (mark_cancelled unsuppresses its poll key), so honouring the
            # cancellation does not lose changes.
            while True:
                self._rediscovery_pending = False
                passes += 1
                self._rediscovery_passes += 1
                this_pass = self._rediscovery_passes
                logger.info("Rediscovery: resetting polls (preserving event processor)")
                await self._scheduler.cancel_all()
                if self._scheduler.detached_caller is not None:
                    self._detached_poll = self._scheduler.detached_caller
                self._scheduler = self._new_scheduler()
                # Cancel renewal task (reconciliation handles subscriptions)
                if self._renewal_task and not self._renewal_task.done():
                    self._renewal_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await self._renewal_task
                    self._renewal_task = None
                # Hold the program lock while the state is cleared and rebuilt,
                # so no DERProgram refresh runs on a partly rebuilt state. It
                # also waits for a refresh already running to finish first.
                async with self._program_state_lock:
                    # Remember active programs before clearing state. Taken only
                    # from state a pass rebuilt: after a failed pass the state is
                    # partial, so the set from before the failure still applies,
                    # or a program removed meanwhile would keep its events.
                    if self._rediscovery_error is None:
                        self._programs_before_rediscovery = set(self._state.der_programs)
                    previous_programs = self._programs_before_rediscovery | set(
                        self._state.der_programs
                    )
                    # Taken only from state a pass rebuilt: after a failed pass the
                    # state is incomplete, and the earlier scope still applies.
                    if self._limits_scope() and self._rediscovery_error is None:
                        self._scope_before_rediscovery = self._scoped_resource_hrefs()
                    if self._program_source is not None and self._rediscovery_error is None:
                        self._provided_before_rediscovery = self._provided_resource_hrefs()
                    # Signal that state is being rebuilt — event timers that fire
                    # during this window will wait until discover() repopulates it.
                    self._state_ready.clear()
                    # A rediscovery is commonly triggered by a *reconnect* (upstream
                    # restart detection). If the server flaps -- recovers just long
                    # enough to trigger this, then drops again -- a GET here (discover
                    # or a refresh) raises. The scheduler was already rebuilt empty
                    # above, so we MUST still re-arm it in that case: otherwise no
                    # poll and no connectivity heartbeat fire, and server_alive is
                    # stuck false forever while telemetry keeps last_contact fresh but
                    # never chain-validates. _start_polls() therefore runs on both the
                    # success and failure paths.
                    try:
                        try:
                            # Clear discovered state but preserve subscriptions for reconciliation.
                            # Registration PIN verification is a one-shot startup check
                            # (done in connect()), so it's intentionally not repeated on
                            # rediscovery -- no registration_pins passed here.
                            # discover() reads the tariff tree with no previous state, so
                            # a read that fails there would drop the schedule and the
                            # boundary timer would relay a false end. Re-read the tree
                            # from the previous one, which keeps what a failed read
                            # misses. This runs before subscriptions are reconciled, so
                            # they use the current interval-list links.
                            previous_tariffs = dict(self._state.tariff_profiles)
                            self._state.clear()
                            await discover(
                                self._http,
                                self._state,
                                dcap_path=self._dcap_path,
                                device_filter=self._device_filter,
                                assignments=self._assignments,
                                program_source=self._program_source,
                            )
                            if previous_tariffs:
                                self._state.tariff_profiles = previous_tariffs
                                previous_tariffs = {}
                                async with self._tariff_lock:
                                    await refresh_tariffs(self._http, self._state)
                        finally:
                            if previous_tariffs:
                                # discover() raised: keep the previous tree.
                                self._state.tariff_profiles = previous_tariffs
                            # Always unblock timer callbacks — if discover() failed they will
                            # see empty state (harmless no-ops) rather than hanging forever.
                            self._state_ready.set()
                        if self._subscription_manager:
                            desired = self._compute_desired_subscriptions()
                            agg_sub_href = self._find_agg_sub_href()
                            if agg_sub_href and desired:
                                # renew_kept=False: rediscovery must not re-POST kept
                                # subscriptions. Re-POSTing makes some servers echo a
                                # current-state notification, which we classify as a
                                # structural change and rediscover again -- an infinite
                                # loop. The periodic renewal task owns subscription
                                # lifetime; rediscovery only reconciles membership.
                                # A process acting for some of the EndDevices sees only
                                # the resources it needs, so a subscription it does not
                                # want may be another process's. Only the process with
                                # own-EndDevice work, acting for every EndDevice,
                                # cancels what it does not want.
                                result = await self._subscription_manager.reconcile(
                                    agg_sub_href,
                                    desired,
                                    renew_kept=False,
                                    cancel_unwanted=self._maintains_whole_set(),
                                )
                                logger.info(
                                    "Subscription reconciliation: kept=%d cancelled=%d"
                                    " created=%d renewed=%d",
                                    result.kept,
                                    result.cancelled,
                                    result.created,
                                    result.renewed,
                                )
                                # renew_kept=False keeps subs without verifying them, so a
                                # subscription whose server-side URI has drifted would still
                                # be reported under its stale local URI. Adopt the server's
                                # current URIs so post-rediscovery state matches the server
                                # (a stale URI otherwise 404s on a later cancel/renew).
                                # reestablish_missing=False: adopt-only, no re-POST -- a
                                # re-POST here risks the rediscovery<->echo loop.
                                # Only records for resources this process wants are
                                # dropped: it cannot subscribe to the others again.
                                await self._subscription_manager.reconcile_with_server(
                                    agg_sub_href,
                                    reestablish_missing=False,
                                    resources={resource for resource, _ in desired},
                                )
                            elif self._maintains_whole_set():
                                # No subscription list or no desired subs; cancel remaining
                                await self._subscription_manager.cancel_all()
                            self._update_poll_suppression()
                            self._start_renewal_task()
                        # Re-fetch FSA and program hierarchy to catch resources added between
                        # discover() and subscription creation (same race as DERControl refresh).
                        await refresh_function_set_assignments(self._http, self._state)
                        withdrawn_pairs: list[tuple[str, str]] = []
                        pruned_programs = await self._refresh_programs(withdrawn_pairs)
                        if self._subscription_manager:
                            await self._auto_subscribe()
                            self._update_poll_suppression()
                        # Cancel events from programs that no longer exist after rediscovery
                        current_programs = set(self._state.der_programs.keys())
                        all_removed = (previous_programs - current_programs) | set(pruned_programs)
                        for removed in all_removed:
                            self._event_processor.cancel_program(removed)
                            await self._event_processor.release_cancelled_program(removed)
                            # clear() keeps the last read defaults for programs still
                            # served, so a program that is gone drops its own here.
                            self._state.forget_program(removed)
                        await self._event_processor.release_withdrawn_devices(withdrawn_pairs)
                        # Re-fetch DER controls before processing: data from discover() may be
                        # stale if controls were written during subscription reconciliation.
                        await self._refresh_controls()
                        # Process controls discovered during rediscovery immediately
                        await self._process_programs(list(self._state.der_programs))
                        self._start_polls()
                        self._rediscovery_error = None
                        self._stop_rediscovery_retry()
                        self._last_completed_pass = this_pass
                        read_assignments = self._read_assignment_hrefs()
                        logger.info("Rediscovery complete")
                    except Exception as exc:
                        # Re-arm the scheduler so the connectivity heartbeat (and polls)
                        # keep running: the heartbeat's validating GET recovers
                        # server_alive, and a later successful poll re-triggers
                        # rediscovery to rebuild state. Return rather than re-raise --
                        # the caller is often a poll loop or the reconnect path, and the
                        # empty-scheduler condition is now healed.
                        from py20305.diagnostics import report

                        report(
                            "warnings",
                            f"Rediscovery failed ({exc}); re-armed polls so the "
                            "connectivity heartbeat can recover server_alive",
                            source="client",
                            dedup_key="rediscovery:failed",
                            details={"error": str(exc)},
                            exc_info=True,
                        )
                        self._rediscovery_error = exc
                        self._start_polls()
                        self._schedule_rediscovery_retry()
                        failed = True
                        break
                if not self._rediscovery_pending:
                    break
                if passes >= _MAX_REDISCOVERY_PASSES:
                    self._rediscovery_pending = False
                    from py20305.diagnostics import report

                    report(
                        "warnings",
                        f"Rediscovery still pending after {passes} passes; stopping to "
                        "avoid an unbounded rediscovery/notification loop. A server that "
                        "echoes a structural notification on every subscription write can "
                        "cause this.",
                        source="client",
                        dedup_key="rediscovery:max_passes",
                        details={"passes": passes},
                    )
                    logger.warning(
                        "Rediscovery still pending after %d passes; stopping to avoid an "
                        "unbounded rediscovery<->notification loop",
                        passes,
                    )
                    break
                logger.info(
                    "Re-running rediscovery (structural change received during previous run)"
                )
        await self._programs_read(read_assignments)
        if failed:
            return False
        if self._on_rediscovered:
            # Outside the pass loop: a re-run means the state is still moving,
            # and a listener that rescheduled work per pass would do it twice.
            await self._on_rediscovered()
        return True

    def _maintains_whole_set(self) -> bool:
        """Return whether this process may cancel subscriptions it does not want.

        True only with own-EndDevice work, no device filter, no assignments and
        no program source: a process that acts for some EndDevices, or reads
        or takes only the programs, does not know what the others need.
        """
        return (
            self._own_end_device
            and self._device_filter is None
            and self._assignments is None
            and self._program_source is None
        )

    async def take_over_devices(self, device_hrefs: Iterable[str]) -> bool:
        """Start acting for EndDevices another process stopped acting for.

        The host first makes this client's device filter accept the devices,
        and the other process releases them (:meth:`release_devices`). This
        loads their event state from the shared event state store, rediscovers
        so the devices' programs and controls are read from the server again,
        and then applies any running event a device never received. Events the
        previous process handled are carried on, not started again: no
        Response already posted is posted again, and no control already applied
        is applied again. A change the server made while no process acted for
        the devices is found by the rediscovery, as is one a notification
        reports while it runs.

        Returns False when no rediscovery pass that started after this call
        completed, when the last pass failed, or when the rediscovery did not
        find every device; nothing is
        resumed then, and the call can be made again to complete the take-over.
        Without an event state store the devices are rediscovered and treated
        as new, as a fresh client would treat them.
        """
        hrefs = list(device_hrefs)
        started_before = self._rediscovery_passes
        self._event_processor.load_devices(hrefs)
        await self.trigger_rediscovery()
        # A rediscovery already running coalesces this one into a further pass;
        # wait for that pass, so the devices are mapped before they are resumed.
        async with self._rediscovery_lock:
            pass
        if self._last_completed_pass <= started_before or self._rediscovery_error is not None:
            logger.warning(
                "Take-over incomplete: the rediscovery failed; running events are not "
                "applied to the EndDevices taken over yet"
            )
            return False
        if not all(href in self._state.end_devices for href in hrefs):
            logger.warning(
                "Take-over incomplete: not every EndDevice taken over was discovered; "
                "running events are not applied to them yet"
            )
            return False
        await self._event_processor.resume_devices(hrefs)
        return True

    async def release_devices(self, device_hrefs: Iterable[str]) -> bool:
        """Stop acting for EndDevices another process will take over.

        The host first makes this client's device filter reject the devices.
        This stops new event work for them, waits for work already running for
        them to finish, saves their event state to the shared event state
        store, forgets the events that concern only them without a Response or
        a write to a device, and rediscovers without them. Subscriptions stay
        as they are. Returns what :meth:`trigger_rediscovery` returns.

        Raises the store's error when their event state cannot be saved. The
        devices then stay with this process; the host puts them back in its
        device filter, or calls this again.
        """
        await self._event_processor.release_devices(device_hrefs)
        return await self.trigger_rediscovery()

    async def shutdown(
        self,
        timeout: float = 10.0,
        *,
        subscription_cancel_timeout: float | None = 2.0,
        unsubscribe: bool | None = None,
    ) -> None:
        """Gracefully stop polling, event timers, and close the HTTP session.

        ``timeout`` bounds the wait for the poll tasks. ``subscription_cancel_timeout``
        bounds the DELETEs that cancel this client's subscriptions; ``None`` waits
        for every one. See :meth:`SubscriptionManager.cancel_all`.

        ``unsubscribe`` decides whether those DELETEs are sent; ``None`` uses the
        subscription manager's ``unsubscribe_on_close``. Pass False when another
        instance with the same identity takes over and adopts the subscriptions.
        A process without own-EndDevice work sends none even when asked: other
        processes share its subscriptions.
        """
        self._shutdown_event.set()
        await self._cancel_detached_poll(timeout)
        # Before anything is torn down. An expiry firing later would call
        # clear_comm_loss_simulation() against a stopped notification server and
        # scheduler, and its recovery would reopen the HTTP session this method
        # is about to close.
        await self._stop_comm_loss_simulation_expiry()
        await self._cancel_notification_followups()
        await self._cancel_tariff_timer()
        await self._cancel_rediscovery_retry()
        if self._renewal_task and not self._renewal_task.done():
            self._renewal_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._renewal_task
        if self._subscription_manager:
            if unsubscribe is None:
                unsubscribe = (
                    self._own_end_device and self._subscription_manager.unsubscribe_on_close
                )
            if unsubscribe:
                await self._subscription_manager.cancel_all(timeout=subscription_cancel_timeout)
            else:
                logger.info(
                    "Leaving %d subscription(s) on the server at shutdown",
                    len(self._subscription_manager.active_subscriptions),
                )
        if self._notification_server:
            await self._notification_server.stop()
        await self._event_processor.shutdown()
        await self._tariff_processor.shutdown()
        await self._scheduler.cancel_all(timeout=timeout)
        await self._http.close()

    async def _cancel_detached_poll(self, timeout: float) -> None:
        """Cancel a poll task still running the rediscovery it started, waiting
        at most ``timeout``. A rediscovery in a task of the host's is left to it."""
        task = self._detached_poll
        if task is None or task.done() or task is asyncio.current_task():
            return
        task.cancel()
        _done, pending = await asyncio.wait({task}, timeout=timeout)
        if pending:
            logger.warning("Rediscovery started by a poll did not stop within %.1fs", timeout)

    async def __aenter__(self) -> CsipClient:
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc_val: BaseException | None,
        _exc_tb: TracebackType | None,
    ) -> None:
        await self.shutdown()
