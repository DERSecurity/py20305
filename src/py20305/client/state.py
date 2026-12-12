"""Discovered resource state containers for CSIP client."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from py20305.models.sep.sep import (
    DefaultDercontrol,
    Der1,
    Dercontrol1,
    Dercurve1,
    Derprogram1,
    DeviceCapability,
    EndDevice1,
    FunctionSetAssignments1,
    RateComponent1,
    SelfDevice,
    TariffProfile1,
    Time,
    TimeTariffInterval1,
)

if TYPE_CHECKING:
    from py20305.client.aggregation import AggregationInfo


@dataclass
class SelfDeviceState:
    """State for the server's own SelfDevice resource and its DER children.

    SelfDevice describes the *server* as a device, as distinct from the
    EndDevices it hosts on a client's behalf. Its DER child resources
    describe the server's own electrical context rather than any client's
    DER -- for example a site-level active-power or voltage limit that
    connected devices are expected to operate within.

    Discovery records structure only (the resource and its child hrefs);
    callers fetch DERSettings / DERCapability content themselves, matching
    how :class:`EndDeviceState` is populated.

    ``ders`` holds whatever the server served, but the child hrefs come from
    the single DER that IEEE 2030.5-2023 permits a DERList to hold (Annex B,
    DERList, p. 250), so they always describe one DER rather than a
    composite. The ``subscribable`` flags record whether a refresh can ride
    the notification path instead of a poll.
    """

    device: SelfDevice
    href: str
    ders: list[Der1] = field(default_factory=list)
    der_settings_href: str | None = None
    der_capability_href: str | None = None
    der_status_href: str | None = None
    der_availability_href: str | None = None
    subscribable: bool = False
    der_subscribable: bool = False


@dataclass
class EndDeviceState:
    """State for a discovered EndDevice and its child resources."""

    device: EndDevice1
    href: str
    lfdi: bytes
    ders: list[Der1] = field(default_factory=list)
    fsa_list: list[FunctionSetAssignments1] = field(default_factory=list)
    log_event_list_href: str | None = None
    der_status_href: str | None = None
    der_capability_href: str | None = None
    der_settings_href: str | None = None
    der_availability_href: str | None = None
    current_der_controls_href: str | None = None
    registration_href: str | None = None
    subscription_list_href: str | None = None
    fsa_list_subscribable: bool = False
    derp_list_subscribable: bool = False
    #: The aggregation the EndDevice represents (IEEE 2030.5-2023 §8.7), or None.
    aggregation: AggregationInfo | None = None


@dataclass
class DerProgramState:
    """State for a discovered DERProgram and its child resources."""

    program: Derprogram1
    href: str
    primacy: int
    default_dercontrol: DefaultDercontrol | None = None
    der_controls: list[Dercontrol1] = field(default_factory=list)
    der_curves: list[Dercurve1] = field(default_factory=list)
    discovered_from_fsa_href: str | None = None
    derc_list_subscribable: bool = False
    dderc_subscribable: bool = False
    #: True once ``der_controls`` holds a complete list as served. A failed or
    #: unparseable DERControl fetch leaves the list empty (or, after a
    #: ``state.clear()`` rediscovery, newly empty), which is indistinguishable
    #: from a server that removed every control. IEEE 2030.5-2023 §10.2.2.3
    #: rule p) turns removal into cancellation, so the event processor
    #: reconciles against this list only when the flag says it is trustworthy.
    der_controls_complete: bool = False
    #: Number of pages ``der_controls`` was read in. A server that removes or
    #: adds a control between two page reads shifts the later pages, so a list
    #: read in more than one page can miss a control it still serves.
    der_controls_pages: int = 0
    #: True when the last read of the DefaultDERControl failed or did not parse,
    #: so ``default_dercontrol`` is not what the server serves. ``None`` there
    #: then means "unknown", not "removed", and the event processor does not
    #: release the default's values on the strength of it.
    default_dercontrol_unread: bool = False
    #: Read ticket of the read that last set each child resource, by resource
    #: name. Discovery drops a read that finishes after a newer read of the same
    #: resource has already set it, so older data cannot overwrite newer data.
    read_tickets: dict[str, int] = field(default_factory=dict)


@dataclass
class AssignmentState:
    """One FunctionSetAssignments a program-only client reads the DERPrograms of.

    A client built with ``assignments`` (see
    :class:`~py20305.client.csip_client.CsipClient`) walks no EndDevice. It
    reads each FunctionSetAssignments it is given by href, the DERProgramList
    that names, and every DERProgram on it. ``href`` may also be the
    DeviceCapability's DERProgramListLink, which serves an EndDevice that has
    no FunctionSetAssignments; ``fsa`` is then None.
    """

    href: str
    #: The FunctionSetAssignments as last read; None before a successful read,
    #: and for the DeviceCapability's DERProgramList.
    fsa: FunctionSetAssignments1 | None = None
    #: The DERProgramList the assignment names, or None when it names none.
    derp_list_href: str | None = None
    #: Whether the FunctionSetAssignments has been read. False after a failed
    #: read, so the next program poll reads it again.
    read: bool = False
    #: Whether the DERProgramList has been read through at least once.
    programs_read: bool = False
    #: The DERPrograms the DERProgramList named when it was last read, in list order.
    program_hrefs: list[str] = field(default_factory=list)
    derp_list_subscribable: bool = False


@dataclass
class TariffRateComponentState:
    """State for a discovered RateComponent and its TimeTariffIntervals.

    The interval schedule is discovered here; each interval's price
    (ConsumptionTariffInterval) is fetched on demand when the interval is
    processed, via ``interval.consumption_tariff_interval_list_link``.
    """

    rate_component: RateComponent1
    href: str
    time_tariff_intervals: list[TimeTariffInterval1] = field(default_factory=list)
    tti_list_subscribable: bool = False
    #: TimeTariffIntervalList href -- the subscribe target when the server marks
    #: the list subscribable.
    tti_list_href: str | None = None


@dataclass
class TariffProfileState:
    """State for a discovered TariffProfile and its child resources (Pricing)."""

    profile: TariffProfile1
    href: str
    primacy: int
    rate_components: list[TariffRateComponentState] = field(default_factory=list)
    discovered_from_fsa_href: str | None = None
    #: The TariffProfileList href the profile was read from.
    tp_list_href: str | None = None


@dataclass
class DeviceMapping:
    """Bidirectional mapping between DERPrograms and EndDevices."""

    program_to_devices: dict[str, list[str]] = field(default_factory=dict)
    device_to_programs: dict[str, list[str]] = field(default_factory=dict)

    def add(self, program_href: str, device_href: str) -> None:
        """Add a program <-> device relationship. Adding it twice adds it once.

        Discovery reaches the same pair more than once -- a device carrying two
        function set assignments that name one program, or a program repeated
        across pages -- and a repeated entry is not harmless: the dispatch
        fan-out treats the list as its target list, so the control is applied
        to that device twice and answered for twice.

        Lists rather than sets because order is discovery order, which the
        response fan-out reports in.
        """
        # Membership is tested on the device's program list, not the program's
        # device list: a program in a large deployment holds hundreds of
        # devices, while a device holds a handful of programs, so this scans the
        # short side. The alternative -- caching pair membership in a set --
        # would desync the moment a caller appended to either list directly,
        # and reintroduce the duplicate this guard exists to prevent.
        programs = self.device_to_programs.setdefault(device_href, [])
        if program_href in programs:
            return
        programs.append(program_href)
        self.program_to_devices.setdefault(program_href, []).append(device_href)

    def remove_pair(self, program_href: str, device_href: str) -> None:
        """Drop one program <-> device relationship, leaving both entities in place.

        Both indexes change together. :meth:`add` tests membership on
        ``device_to_programs``, so removing the pair from ``program_to_devices``
        alone would make a later ``add`` believe the pair still exists and never
        restore it. Removing a pair that is not there does nothing.
        """
        programs = self.device_to_programs.get(device_href)
        if programs is not None:
            with contextlib.suppress(ValueError):
                programs.remove(program_href)
        devices = self.program_to_devices.get(program_href)
        if devices is not None:
            with contextlib.suppress(ValueError):
                devices.remove(device_href)

    def remove_program(self, program_href: str) -> None:
        """Remove a program and its device associations."""
        devices = self.program_to_devices.pop(program_href, [])
        for dev_href in devices:
            progs = self.device_to_programs.get(dev_href)
            if progs is not None:
                with contextlib.suppress(ValueError):
                    progs.remove(program_href)


@dataclass
class ResourceVersionCache:
    """Cache of (mRID, version) tuples for resource change detection (Gap 10)."""

    versions: dict[str, tuple[bytes, int]] = field(default_factory=dict)

    def is_unchanged(self, path: str, m_rid: bytes, version: int) -> bool:
        """Return True if the resource at path has not changed."""
        cached = self.versions.get(path)
        if cached is not None and cached == (m_rid, version):
            return True
        self.versions[path] = (m_rid, version)
        return False


@dataclass
class DiscoveredState:
    """All state discovered from the IEEE 2030.5 server."""

    dcap: DeviceCapability | None = None
    time: Time | None = None
    time_href: str | None = None
    mup_list_href: str | None = None
    #: The server's own SelfDevice, when it advertises a SelfDeviceLink.
    #: Optional in IEEE 2030.5, so this stays None against servers that
    #: don't publish one.
    self_device: SelfDeviceState | None = None
    end_devices: dict[str, EndDeviceState] = field(default_factory=dict)
    der_programs: dict[str, DerProgramState] = field(default_factory=dict)
    #: The latest DefaultDERControl each program's reads returned, by program
    #: href, None for one confirmed absent. Kept across :meth:`clear`, so a
    #: default whose read fails during a rediscovery falls back to the last
    #: one the server served, not to one the event processor saw earlier.
    last_read_defaults: dict[str, DefaultDercontrol | None] = field(default_factory=dict)
    device_mapping: DeviceMapping = field(default_factory=DeviceMapping)
    poll_rates: dict[str, int | None] = field(default_factory=dict)
    csip_aus_mode: bool = False
    #: The SubscriptionListLink of the first EndDevice listed that has one,
    #: whether or not a device filter left that EndDevice out of
    #: ``end_devices``. The client subscribes there.
    subscription_list_href: str | None = None
    #: The href and lFDI of the EndDevice that linked ``subscription_list_href``.
    subscription_list_owner: tuple[str, bytes] | None = None

    #: Pricing function set (opt-in). When False, the tariff tree is not
    #: discovered or polled. Populated from the client configuration at init.
    pricing_enabled: bool = False

    #: Discovered TariffProfiles keyed by href (Pricing function set).
    tariff_profiles: dict[str, TariffProfileState] = field(default_factory=dict)

    #: Per-FSA Time resource (Gap 9): maps FSA href to (time_href, Time)
    fsa_time: dict[str, tuple[str, Time]] = field(default_factory=dict)

    #: Per-FSA Time href as *advertised* by the FSA, whether or not the
    #: resource has ever been fetched successfully. ``fsa_time`` records only
    #: what was read, so an endpoint that was down during discovery leaves no
    #: trace there -- and the Time poll, which is both scheduled from and
    #: driven by these hrefs, would never retry it once it recovered. Keeping
    #: the advertisement separate from the last good read is what makes that
    #: retry possible.
    fsa_time_hrefs: dict[str, str] = field(default_factory=dict)

    #: Previous FSA hrefs per edev (Gap 3): tracks removals between polls
    previous_fsa_hrefs: dict[str, set[str]] = field(default_factory=dict)

    #: The FunctionSetAssignments a program-only client reads, keyed by href.
    #: Empty in any other client. See :class:`AssignmentState`.
    assignments: dict[str, AssignmentState] = field(default_factory=dict)

    def clear(self) -> None:
        """Reset all discovered state for rediscovery."""
        self.dcap = None
        self.time = None
        self.time_href = None
        self.mup_list_href = None
        self.self_device = None
        self.end_devices.clear()
        self.der_programs.clear()
        self.tariff_profiles.clear()
        self.device_mapping = DeviceMapping()
        self.poll_rates.clear()
        self.csip_aus_mode = False
        self.subscription_list_href = None
        self.subscription_list_owner = None
        # pricing_enabled is a config flag (set at client init), not discovered
        # state -- preserve it across rediscovery.
        self.fsa_time.clear()
        self.fsa_time_hrefs.clear()
        self.previous_fsa_hrefs.clear()
        self.assignments.clear()

    def forget_program(self, program_href: str) -> None:
        """Drop a program the server no longer serves.

        Removes its state, its device mapping and its last read default. The
        last read default outlives :meth:`clear` for programs that are still
        served, so it is dropped here, where a program is known to be gone.
        """
        self.der_programs.pop(program_href, None)
        self.device_mapping.remove_program(program_href)
        self.last_read_defaults.pop(program_href, None)

    def programs_from_fsa(self, fsa_href: str) -> list[str]:
        """Return program hrefs discovered from a given FSA."""
        return [
            href
            for href, ps in self.der_programs.items()
            if ps.discovered_from_fsa_href == fsa_href
        ]

    def get_fsa_time_for_program(self, program_href: str) -> Time | None:
        """Get the FSA-specific Time resource for a given program (Gap 9)."""
        ps = self.der_programs.get(program_href)
        if ps is None or ps.discovered_from_fsa_href is None:
            return None
        entry = self.fsa_time.get(ps.discovered_from_fsa_href)
        return entry[1] if entry is not None else None

    def find_program_for_resource(self, resource_href: str) -> str | None:
        """Find the program href that owns a DERControlList or DefaultDERControl.

        Returns None if *resource_href* does not match any known program's
        ``dercontrol_list_link`` or ``default_dercontrol_link``.
        """
        for program_href, derp_state in self.der_programs.items():
            prog = derp_state.program
            derc_link = getattr(prog.dercontrol_list_link, "href", None)
            if derc_link and derc_link == resource_href:
                return program_href
            dderc_link = getattr(prog.default_dercontrol_link, "href", None)
            if dderc_link and dderc_link == resource_href:
                return program_href
        return None
