"""Hierarchical IEEE 2030.5 resource discovery."""

from __future__ import annotations

import itertools
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from io import BytesIO
from typing import Any

from lxml import etree

from py20305._log import get_logger
from py20305.client.aggregation import aggregation_poll_rate, read_aggregation
from py20305.client.errors import Sep2ListNotFoundError, Sep2PayloadError, Sep2ProtocolError
from py20305.client.http import Sep2Client
from py20305.client.poll_rate import DEFAULT_POLL_RATE, normalize_poll_rate
from py20305.client.programs import ProgramSource, provided_copy
from py20305.client.scope import DeviceFilter
from py20305.client.state import (
    AssignmentState,
    DerProgramState,
    DeviceMapping,
    DiscoveredState,
    EndDeviceState,
    SelfDeviceState,
    TariffProfileState,
    TariffRateComponentState,
)
from py20305.client.timebase import observe_time_resource
from py20305.models.csipaus.tariff import CsipausTimeTariffIntervalList
from py20305.models.sep.sep import (
    DefaultDercontrol,
    Der1,
    DercontrolList,
    DercurveList,
    Derlist,
    DerprogramList,
    DeviceCapability,
    EndDeviceList,
    FunctionSetAssignments,
    FunctionSetAssignmentsList,
    RateComponentList,
    Registration,
    SelfDevice,
    SubscriptionList,
    TariffProfileList,
    Time,
)
from py20305.server_profile import EXTENSIONS
from py20305.xml.serialization import NS_CSIPAUS

logger = get_logger(__name__)

# A CSIP-AUS namespace URI. Only these characters are accepted, because the
# client writes the URI back into its own request bodies.
_CSIPAUS_NS_RE = re.compile(r"https://csipaus\.org/ns(/[A-Za-z0-9._~-]+)*")


def _declared_csipaus_namespace(raw_dcap: bytes) -> str:
    """The CSIP-AUS namespace a DeviceCapability declares, for writing extensions.

    CSIP-AUS 1.3 moved its extensions from ``https://csipaus.org/ns`` to
    ``https://csipaus.org/ns/v1.3`` (csipaus-ext-v1.3.xsd), and a server reads
    only its own. The declarations are read with the XML parser, so text in a
    comment is not one. A declaration on the ``csipaus`` prefix wins, then one
    on another prefix, then a default namespace. The pre-1.3 namespace when the
    server declares none.
    """
    prefixed: dict[str, str] = {}
    default: str | None = None
    try:
        for _event, (prefix, uri) in etree.iterparse(
            BytesIO(raw_dcap), events=("start-ns",), resolve_entities=False, no_network=True
        ):
            if not _CSIPAUS_NS_RE.fullmatch(uri):
                continue
            if prefix:
                prefixed.setdefault(prefix, uri)
            elif default is None:
                default = uri
    except etree.XMLSyntaxError:
        return NS_CSIPAUS
    if "csipaus" in prefixed:
        return prefixed["csipaus"]
    return next(iter(prefixed.values()), default or NS_CSIPAUS)


#: Source of read tickets, numbered in the order reads start.
_read_tickets = itertools.count(1)


def _start_read() -> int:
    """Return a ticket for a read that is about to start."""
    return next(_read_tickets)


def _read_lands(derp_state: DerProgramState, resource: str, ticket: int) -> bool:
    """Return True when the read with ``ticket`` may set ``resource`` on the program.

    A scheduled poll and a notification's targeted fetch can read the same
    resource at once, and the older read can finish last. It is dropped when a
    read that started later has already set the resource, so stale data cannot
    replace newer data. A DERControl list put back to an older version would
    have IEEE 2030.5-2023 §10.2.2.3 rule p) cancel the newer controls for good.
    """
    if derp_state.read_tickets.get(resource, 0) > ticket:
        logger.debug(
            "Dropping a %s read for program %s: a newer read finished first",
            resource,
            derp_state.href,
        )
        return False
    derp_state.read_tickets[resource] = ticket
    return True


def _store_der_controls(derp_state: DerProgramState, derc_pages: list[Any], ticket: int) -> None:
    """Replace the program's DERControls with a complete list read.

    Skipped when a newer read of the list has already set it.
    """
    if not _read_lands(derp_state, "der_controls", ticket):
        return
    # Assigned as a new list, not cleared and refilled, so a pass that is
    # iterating over the previous list is not disturbed.
    derp_state.der_controls = [derc for page in derc_pages for derc in page.dercontrol]
    derp_state.der_controls_complete = True
    derp_state.der_controls_pages = len(derc_pages)


async def read_der_control_mrids(
    client: Sep2Client, derp_state: DerProgramState
) -> set[bytes] | None:
    """Read the program's DERControl list again and return the mRIDs it serves.

    Returns None when the list cannot be read completely. Does not change the
    program state.
    """
    derc_list_href = _extract_href(derp_state.program.dercontrol_list_link)
    if not derc_list_href:
        return None
    try:
        derc_pages = await client.get_list(derc_list_href, DercontrolList, absent_as_empty=False)
    except Exception as exc:
        logger.warning("Could not read the DERControl list at %s again: %s", derc_list_href, exc)
        return None
    return {derc.m_rid.value for page in derc_pages for derc in page.dercontrol}


def _paging_fault(exc: Sep2ProtocolError) -> bool:
    """Return True when get_list raised a 404 or 204 after reading a page.

    get_list returns no pages for a 404 or 204 on the first page, so a 404 or
    204 it raises came between pages: the server stopped serving a list it had
    begun to serve. That is a fault to report, not an absent list.
    """
    return exc.status_code in (404, 204)


def _absent_reason(status_code: int) -> str:
    """Log phrase for a benign no-representation status on an optional GET:
    404 (resource absent) vs 204 (present but No Content)."""
    return "returned no content (HTTP 204)" if status_code == 204 else "not found (HTTP 404)"


def _extract_href(link: Any) -> str | None:
    """Null-safe href extraction from a Link object."""
    if link is None:
        return None
    href: str | None = getattr(link, "href", None)
    return href or None


@dataclass(frozen=True)
class _DerChildHrefs:
    """The DER child resource hrefs a DERList walk yields."""

    settings: str | None = None
    capability: str | None = None
    status: str | None = None
    availability: str | None = None
    current_controls: str | None = None


def _first_href(hrefs: Iterable[str | None]) -> str | None:
    """First non-empty href in *hrefs*, or None."""
    return next((href for href in hrefs if href), None)


def _der_child_hrefs(ders: list[Der1], list_href: str, *, legacy_multi_der: bool) -> _DerChildHrefs:
    """Child hrefs for the DER a DERList represents.

    IEEE 2030.5-2023 permits exactly one entry: "More than one DER object
    SHALL NOT be included ... This single DER object represents the entire
    DER for the EndDevice" (Annex B, DERList, p. 250), and Section
    10.10.4.4.1 (p. 134) gives that entry a one-to-one relationship with
    SelfDevice and EndDevice. Sub-components belong in DERComponentList, not
    in extra DERList entries. So by default every href comes from the first
    entry, because composing them across entries would describe a DER that
    does not exist -- one instance's operating limit against another's
    nameplate.

    The exception is ``legacy_multi_der`` (a 2018 base): previous
    revisions of the standard did allow several DER objects, and a 2018
    server may legitimately spread child links across them. There, fall back
    to later entries for links the first one omits, so upgrading this client
    does not silently drop a DERSettings or DERAvailability href that such a
    server does publish.
    """
    if not ders:
        return _DerChildHrefs()
    if len(ders) > 1:
        logger.warning(
            "DERList at %s holds %d DER entries; IEEE 2030.5-2023 permits one "
            "(sub-components belong in DERComponentList). %s",
            list_href,
            len(ders),
            (
                "the server is on the 2018 edition, so filling gaps from later entries"
                if legacy_multi_der
                else f"Using the first ({ders[0].href or 'unnamed'}) only"
            ),
        )
    candidates = ders if legacy_multi_der else ders[:1]
    return _DerChildHrefs(
        settings=_first_href(_extract_href(d.dersettings_link) for d in candidates),
        capability=_first_href(_extract_href(d.dercapability_link) for d in candidates),
        status=_first_href(_extract_href(d.derstatus_link) for d in candidates),
        availability=_first_href(_extract_href(d.deravailability_link) for d in candidates),
        current_controls=_first_href(_extract_href(d.current_dercontrols_link) for d in candidates),
    )


async def _discover_self_device(
    client: Sep2Client, dcap: DeviceCapability
) -> SelfDeviceState | None:
    """Discover the server's own SelfDevice and its DER child resources.

    Returns None when the server advertises no SelfDeviceLink, or when the
    link is advertised but the resource cannot be read -- SelfDevice is
    optional in IEEE 2030.5, nothing downstream of discovery depends on it,
    and no failure to read it may cost the caller its control path. Absence
    logs at warning; a real server fault logs at error. Both continue.
    """
    sdev_href = _extract_href(dcap.self_device_link)
    if not sdev_href:
        logger.debug("DeviceCapability has no SelfDeviceLink")
        return None

    try:
        sdev = await client.get(sdev_href, SelfDevice)
    except Sep2ProtocolError as exc:
        if exc.status_code in (404, 204):
            logger.warning(
                "SelfDevice at %s %s, skipping", sdev_href, _absent_reason(exc.status_code)
            )
        else:
            logger.error("SelfDevice at %s failed to read, skipping: %s", sdev_href, exc)
        return None
    except Sep2PayloadError as exc:
        logger.error("SelfDevice at %s did not parse, skipping: %s", sdev_href, exc)
        return None

    sdev_state = SelfDeviceState(device=sdev, href=sdev_href, subscribable=bool(sdev.subscribable))

    der_href = _extract_href(sdev.derlist_link)
    if not der_href:
        logger.info("Discovered SelfDevice at %s (no DERListLink)", sdev_href)
        return sdev_state

    # Read every page: a list GET without "l" returns one entry (IEEE 2030.5
    # GEN.019), and a 2018 server can list more than one DER.
    try:
        der_pages = await client.get_list(der_href, Derlist)
    except Sep2ProtocolError as exc:
        logger.error("SelfDevice DER list at %s failed to read, skipping: %s", der_href, exc)
        return sdev_state
    except Sep2PayloadError as exc:
        logger.error("SelfDevice DER list at %s did not parse, skipping: %s", der_href, exc)
        return sdev_state
    if not der_pages:
        logger.warning("SelfDevice DER list at %s is absent (404 or 204), skipping", der_href)
        return sdev_state

    sdev_state.ders = [der for page in der_pages for der in page.der]
    if sdev_state.ders:
        sdev_state.der_subscribable = bool(sdev_state.ders[0].subscribable)
    hrefs = _der_child_hrefs(
        sdev_state.ders, der_href, legacy_multi_der=client.profile.allows_multi_der
    )
    sdev_state.der_settings_href = hrefs.settings
    sdev_state.der_capability_href = hrefs.capability
    sdev_state.der_status_href = hrefs.status
    sdev_state.der_availability_href = hrefs.availability

    logger.info(
        "Discovered SelfDevice at %s with %d DER(s), settings=%s",
        sdev_href,
        len(sdev_state.ders),
        sdev_state.der_settings_href or "none",
    )
    return sdev_state


async def _verify_registration(
    client: Sep2Client,
    reg_href: str,
    lfdi_hex: str,
    expected_pins: dict[str, int],
) -> None:
    """Fetch Registration resource and verify PIN against expected value.

    Args:
        client: The Sep2Client for HTTP operations.
        reg_href: The href of the Registration resource.
        lfdi_hex: The hex LFDI string for this device.
        expected_pins: Mapping from LFDI hex -> expected PIN.
    """
    try:
        reg = await client.get(reg_href, Registration)
    except Sep2ProtocolError as exc:
        if exc.status_code in (404, 204):
            logger.debug("Registration at %s %s", reg_href, _absent_reason(exc.status_code))
            return
        raise

    server_pin = reg.p_in.value
    expected = expected_pins.get(lfdi_hex)
    if expected is None:
        logger.debug("No expected PIN configured for LFDI %s", lfdi_hex[:16])
        return
    if server_pin != expected:
        logger.warning(
            "Registration PIN mismatch for LFDI %s: server=%d expected=%d",
            lfdi_hex[:16],
            server_pin,
            expected,
        )
    else:
        logger.info("Registration PIN verified for LFDI %s", lfdi_hex[:16])


async def _discover_program(client: Sep2Client, derp: Any, derp_href: str) -> DerProgramState:
    """Discover a single DERProgram's sub-resources (DDERC, DERC list, curves)."""
    primacy = derp.primacy.value if derp.primacy is not None else 0
    derp_state = DerProgramState(program=derp, href=derp_href, primacy=primacy)

    # Default DER control
    dderc_href = _extract_href(derp.default_dercontrol_link)
    if dderc_href:
        try:
            dderc = await client.get(dderc_href, DefaultDercontrol)
            derp_state.default_dercontrol = dderc
            derp_state.default_dercontrol_unread = False
            if hasattr(dderc, "subscribable") and dderc.subscribable:
                derp_state.dderc_subscribable = True
        except Sep2ProtocolError as exc:
            # 204 No Content (some servers return it for an optional resource that
            # has a link but no content -- e.g. a DERProgram with a
            # DefaultDERControlLink but no default control set) is treated like a
            # 404: the optional resource is simply absent, not a fatal error.
            # get() raises on any non-200, so an unforgiven 204 here would
            # propagate out of discovery and crash-loop the client.
            if exc.status_code in (404, 204):
                logger.debug(
                    "DefaultDERControl at %s %s", dderc_href, _absent_reason(exc.status_code)
                )
            else:
                raise
        except Sep2PayloadError as exc:
            logger.warning("Skipping DDERC for program %s: %s", derp_href, exc)
            derp_state.default_dercontrol_unread = True

    # DER control list
    derc_list_href = _extract_href(derp.dercontrol_list_link)
    if derc_list_href:
        try:
            ticket = _start_read()
            derc_pages = await client.get_list(
                derc_list_href, DercontrolList, absent_as_empty=False
            )
            for derc_page in derc_pages:
                if hasattr(derc_page, "subscribable") and derc_page.subscribable:
                    derp_state.derc_list_subscribable = True
            _store_der_controls(derp_state, derc_pages, ticket)
        except Sep2ListNotFoundError:
            # Not served is not the same as served empty: the list stays
            # incomplete, so no event is cancelled for being absent from it.
            logger.debug("DERControl list at %s not found (HTTP 404)", derc_list_href)
        except Sep2PayloadError as exc:
            logger.warning("Skipping DERControl list for program %s: %s", derp_href, exc)
        except Exception:
            logger.warning(
                "Failed to parse DERControl list at %s, skipping controls for program %s",
                derc_list_href,
                derp_href,
                exc_info=True,
            )

    # DER curve list
    curve_list_href = _extract_href(derp.dercurve_list_link)
    if curve_list_href:
        try:
            curve_pages = await client.get_list(curve_list_href, DercurveList)
            for curve_page in curve_pages:
                derp_state.der_curves.extend(curve_page.dercurve)
        except Sep2PayloadError as exc:
            logger.warning("Skipping DERCurve list for program %s: %s", derp_href, exc)
        except Exception:
            logger.warning(
                "Failed to parse DERCurve list at %s, skipping curves for program %s",
                curve_list_href,
                derp_href,
                exc_info=True,
            )

    return derp_state


async def _discover_rate_component(
    client: Sep2Client, rc: Any, previous: TariffRateComponentState | None = None
) -> TariffRateComponentState:
    """Discover a RateComponent's TimeTariffInterval schedule.

    The caller guarantees ``rc.href`` is set. When the interval list read
    fails, the schedule from *previous* (the last read of this RateComponent)
    is kept: a failed read does not show that the intervals were removed.
    """
    rc_state = TariffRateComponentState(rate_component=rc, href=rc.href)
    tti_list_href = _extract_href(rc.time_tariff_interval_list_link)
    if tti_list_href:
        rc_state.tti_list_href = tti_list_href
        try:
            tti_pages = await client.get_list(tti_list_href, CsipausTimeTariffIntervalList)
            for tti_page in tti_pages:
                rc_state.time_tariff_intervals.extend(tti_page.time_tariff_interval)
                if getattr(tti_page, "subscribable", None):
                    rc_state.tti_list_subscribable = True
        except Sep2PayloadError as exc:
            logger.warning("Skipping TimeTariffInterval list at %s: %s", tti_list_href, exc)
            _keep_previous_schedule(rc_state, previous)
        except Exception:
            logger.warning(
                "Failed to parse TimeTariffInterval list at %s", tti_list_href, exc_info=True
            )
            _keep_previous_schedule(rc_state, previous)
    return rc_state


def _keep_previous_schedule(
    rc_state: TariffRateComponentState, previous: TariffRateComponentState | None
) -> None:
    """Replace *rc_state*'s schedule with the one from *previous*, or empty it."""
    if previous is None:
        rc_state.time_tariff_intervals = []
        return
    rc_state.time_tariff_intervals = list(previous.time_tariff_intervals)
    rc_state.tti_list_subscribable = previous.tti_list_subscribable


async def _discover_tariff_profile(
    client: Sep2Client,
    tp: Any,
    tp_href: str,
    fsa_href: str | None,
    previous: TariffProfileState | None = None,
) -> TariffProfileState:
    """Discover a single TariffProfile's RateComponents and interval schedule.

    Prices (ConsumptionTariffInterval) are not fetched here -- they are pulled
    on demand when an interval is processed, via each interval's
    ``consumption_tariff_interval_list_link``.

    *previous* is the last read of this profile. When the RateComponent list
    read fails, its RateComponents are kept, and each RateComponent whose
    interval list read fails keeps its previous schedule.
    """
    primacy = tp.primacy.value if tp.primacy is not None else 0
    tp_state = TariffProfileState(
        profile=tp, href=tp_href, primacy=primacy, discovered_from_fsa_href=fsa_href
    )
    previous_rcs = {rc.href: rc for rc in previous.rate_components} if previous else {}
    rc_list_href = _extract_href(tp.rate_component_list_link)
    if rc_list_href:
        try:
            rc_pages = await client.get_list(rc_list_href, RateComponentList)
            rate_components: list[TariffRateComponentState] = []
            for rc_page in rc_pages:
                for rc in rc_page.rate_component:
                    if not rc.href:
                        continue
                    rate_components.append(
                        await _discover_rate_component(client, rc, previous_rcs.get(rc.href))
                    )
            tp_state.rate_components = rate_components
        except Sep2PayloadError as exc:
            logger.warning("Skipping RateComponent list for tariff %s: %s", tp_href, exc)
            tp_state.rate_components = list(previous_rcs.values())
        except Exception:
            logger.warning("Failed to parse RateComponent list at %s", rc_list_href, exc_info=True)
            tp_state.rate_components = list(previous_rcs.values())
    return tp_state


async def _discover_tariffs_for_fsa(
    client: Sep2Client,
    fsa: Any,
    state: DiscoveredState,
    profiles: dict[str, TariffProfileState] | None = None,
    previous: Mapping[str, TariffProfileState] | None = None,
) -> bool:
    """Follow an FSA's ``TariffProfileListLink`` and add its profiles to *profiles*.

    *profiles* defaults to ``state.tariff_profiles``. *previous* holds the
    last read of each profile, which a failed read of one of its lists keeps
    (see :func:`_discover_tariff_profile`). Opt-in: the caller only invokes
    this when ``state.pricing_enabled`` is set. A missing link is a no-op (the
    FSA doesn't advertise pricing).

    Return False when the TariffProfileList read failed, so the caller cannot
    tell which profiles the server still serves.
    """
    if profiles is None:
        profiles = state.tariff_profiles
    tp_list_href = _extract_href(fsa.tariff_profile_list_link)
    if not tp_list_href:
        return True
    try:
        tp_pages = await client.get_list(tp_list_href, TariffProfileList)
    except Sep2ProtocolError as exc:
        if _paging_fault(exc):
            logger.error(
                "TariffProfileList at %s stopped answering between pages (%s), skipping",
                tp_list_href,
                exc.status_code,
            )
            return False
        raise
    except Sep2PayloadError as exc:
        logger.warning("Skipping TariffProfileList at %s: %s", tp_list_href, exc)
        return False

    for tp_page in tp_pages:
        if "tariff" not in state.poll_rates and tp_page.poll_rate is not None:
            state.poll_rates["tariff"] = normalize_poll_rate(
                tp_page.poll_rate, resource_key="tariff"
            )
        for tp in tp_page.tariff_profile:
            # The tariff tree is global (every FSA's TariffProfileListLink points
            # at the same /tp), so skip profiles already discovered from an
            # earlier FSA: avoids re-fetching the RateComponent/interval subtree
            # and keeps discovered_from_fsa_href deterministic (first FSA wins).
            if not tp.href or tp.href in profiles:
                continue
            tp_state = await _discover_tariff_profile(
                client, tp, tp.href, fsa.href, previous.get(tp.href) if previous else None
            )
            tp_state.tp_list_href = tp_list_href
            profiles[tp.href] = tp_state
    return True


async def _discover_programs_from_pages(
    client: Sep2Client,
    state: DiscoveredState,
    device_mapping: DeviceMapping,
    derp_pages: list[Any],
    edev_href: str,
    fsa_href: str | None,
) -> None:
    """Discover DER programs from paginated program list results."""
    for derp_page in derp_pages:
        # Capture poll rate from first page if not already set
        if "derp" not in state.poll_rates and derp_page.poll_rate is not None:
            state.poll_rates["derp"] = normalize_poll_rate(derp_page.poll_rate, resource_key="derp")

        for derp in derp_page.derprogram:
            derp_href = derp.href
            if not derp_href:
                continue

            device_mapping.add(derp_href, edev_href)

            if derp_href in state.der_programs:
                continue

            derp_state = await _discover_program(client, derp, derp_href)
            derp_state.discovered_from_fsa_href = fsa_href
            state.der_programs[derp_href] = derp_state
            if not derp_state.default_dercontrol_unread:
                state.last_read_defaults[derp_href] = derp_state.default_dercontrol
            logger.debug(
                "Discovered program %s (primacy=%d)",
                derp_href,
                derp_state.primacy,
            )


async def _take_provided_programs(
    source: ProgramSource,
    state: DiscoveredState,
    device_mapping: DeviceMapping,
    assignment_href: str | None,
    edev_href: str,
    fsa_href: str | None,
) -> bool:
    """Map an EndDevice to the DERPrograms the source gives for one assignment.

    Takes the place of reading the assignment's DERProgramList and programs
    from the server. A program already held is not replaced: discovery keeps
    the first copy, as it keeps the first read. Returns False when the source
    does not know the assignment's programs.
    """
    if not assignment_href:
        return False
    provided = await source.programs_for(assignment_href)
    if provided is None:
        logger.debug("No programs provided yet for %s", assignment_href)
        return False
    for program in provided:
        device_mapping.add(program.href, edev_href)
        if program.href not in state.der_programs:
            state.der_programs[program.href] = provided_copy(program, fsa_href)
    return True


def _no_end_device(_href: str, _lfdi: str) -> bool:
    """Reject every EndDevice: the device filter of a program-only client."""
    return False


async def _read_assignment(
    client: Sep2Client, state: DiscoveredState, assignment: AssignmentState
) -> None:
    """Read the FunctionSetAssignments of an assignment and record its DERProgramList href.

    The DeviceCapability's DERProgramListLink is an assignment with no
    FunctionSetAssignments. A FunctionSetAssignments the server does not
    serve (404, 204) or that does not parse is left unread, so the next
    program poll reads it again.
    """
    dcap_derp_href = _extract_href(state.dcap.derprogram_list_link) if state.dcap else None
    if assignment.href == dcap_derp_href:
        assignment.fsa = None
        assignment.derp_list_href = dcap_derp_href
        assignment.read = True
        return
    try:
        fsa = await client.get(assignment.href, FunctionSetAssignments)
    except Sep2ProtocolError as exc:
        if exc.status_code in (404, 204):
            logger.warning(
                "FunctionSetAssignments at %s %s; reading it again at the next program poll",
                assignment.href,
                _absent_reason(exc.status_code),
            )
            return
        raise
    except Sep2PayloadError as exc:
        logger.warning("FunctionSetAssignments at %s did not parse: %s", assignment.href, exc)
        return
    assignment.fsa = fsa
    assignment.derp_list_href = _extract_href(fsa.derprogram_list_link)
    assignment.read = True


async def _read_assignment_programs(
    client: Sep2Client, state: DiscoveredState, assignment: AssignmentState
) -> bool:
    """Read an assignment's DERProgramList, and each program on it that is not held yet.

    A program already held gets the DERProgram as listed and its primacy; its
    DERControlList, DefaultDERControl and DERCurveList are not read again
    here. Returns False when the list could not be read: the assignment then
    keeps the programs it named before.
    """
    derp_list_href = assignment.derp_list_href
    if derp_list_href is None:
        assignment.program_hrefs = []
        assignment.programs_read = True
        return True
    try:
        derp_pages = await client.get_list(derp_list_href, DerprogramList)
    except Sep2ProtocolError as exc:
        if _paging_fault(exc):
            logger.error(
                "DERP list at %s stopped answering between pages (%s), skipping",
                derp_list_href,
                exc.status_code,
            )
            return False
        raise
    if not derp_pages:
        # get_list returns no page for a 404 or 204 on the first one: a list
        # the server did not serve, which shows no program was withdrawn.
        logger.debug("DERP list at %s is absent (404 or 204)", derp_list_href)
        return False
    fsa_href = assignment.href if assignment.fsa is not None else None
    program_hrefs: list[str] = []
    subscribable = False
    for derp_page in derp_pages:
        if "derp" not in state.poll_rates and derp_page.poll_rate is not None:
            state.poll_rates["derp"] = normalize_poll_rate(derp_page.poll_rate, resource_key="derp")
        subscribable = subscribable or bool(derp_page.subscribable)
        for derp in derp_page.derprogram:
            derp_href = derp.href
            if not derp_href or derp_href in program_hrefs:
                continue
            program_hrefs.append(derp_href)
            held = state.der_programs.get(derp_href)
            if held is not None:
                held.program = derp
                held.primacy = derp.primacy.value if derp.primacy is not None else 0
                continue
            derp_state = await _discover_program(client, derp, derp_href)
            derp_state.discovered_from_fsa_href = fsa_href
            state.der_programs[derp_href] = derp_state
            logger.debug("Discovered program %s (primacy=%d)", derp_href, derp_state.primacy)
    assignment.program_hrefs = program_hrefs
    assignment.derp_list_subscribable = subscribable
    assignment.programs_read = True
    return True


async def refresh_assignments(
    client: Sep2Client,
    state: DiscoveredState,
    assignment_hrefs: Iterable[str],
    *,
    reread: bool = True,
) -> tuple[list[str], set[str]]:
    """Bring a program-only client's assignments up to ``assignment_hrefs``.

    Drops the assignments not in ``assignment_hrefs`` and reads the new ones:
    the FunctionSetAssignments, its DERProgramList, and each program on it
    that is not held yet, with its DERControlList, DefaultDERControl and
    DERCurveList. With ``reread``, the DERProgramList of every other
    assignment is read again as well; without it, only an assignment that has
    not been read through yet is. A program no assignment names any more is
    dropped. An assignment whose list could not be read keeps the programs it
    named, because the unread list may still name them.

    Returns the hrefs of the programs dropped, and the hrefs of the
    assignments whose DERProgramList was read.
    """
    wanted = set(assignment_hrefs)
    for href in list(state.assignments):
        if href not in wanted:
            del state.assignments[href]
    read: set[str] = set()
    for href in sorted(wanted):
        assignment = state.assignments.get(href)
        if assignment is None:
            assignment = AssignmentState(href=href)
            state.assignments[href] = assignment
        elif not reread and assignment.programs_read:
            continue
        if not assignment.read:
            await _read_assignment(client, state, assignment)
            if not assignment.read:
                continue
        if await _read_assignment_programs(client, state, assignment):
            read.add(href)
    named = {href for assignment in state.assignments.values() for href in assignment.program_hrefs}
    removed: list[str] = []
    for href in list(state.der_programs):
        if href not in named:
            logger.info("Removing program %s (no assignment names it)", href)
            state.forget_program(href)
            removed.append(href)
    return removed, read


def register_device_prefixes(client: Sep2Client, state: DiscoveredState) -> None:
    """Tell ``client`` each discovered EndDevice's LFDI, keyed by its href.

    Exchange records then name the device a request concerns. A request for
    anything under an EndDevice href is attributed to that EndDevice.
    """
    client.update_discovered_devices(
        {href: edev.lfdi.hex() for href, edev in state.end_devices.items() if edev.lfdi}
    )


async def discover(
    client: Sep2Client,
    state: DiscoveredState,
    *,
    registration_pins: dict[str, int] | None = None,
    dcap_path: str = "/dcap",
    device_filter: DeviceFilter | None = None,
    assignments: Iterable[str] | None = None,
    program_source: ProgramSource | None = None,
) -> None:
    """Run full hierarchical discovery: dcap -> sdev -> edev -> der -> fsa -> derp.

    Populates ``state`` with all discovered resources and poll rates.
    Clears any existing state before starting.

    Args:
        client: The Sep2Client for HTTP operations.
        state: DiscoveredState to populate.
        registration_pins: Optional mapping from LFDI hex -> expected PIN
            for registration verification.
        dcap_path: Path to DeviceCapability resource (default: /dcap).
        device_filter: Walk only the EndDevices this accepts (see
            :mod:`py20305.client.scope`). An EndDevice it rejects is left out
            of ``state.end_devices`` and nothing below it is fetched; its
            SubscriptionListLink is still recorded. None walks every EndDevice.
        assignments: Walk no EndDevice, and read these FunctionSetAssignments
            (by href) and the DERPrograms they name instead (see
            :func:`refresh_assignments`). The DeviceCapability's
            DERProgramListLink may be given as one. None, the default, reads
            the DERPrograms through the EndDevices.
        program_source: Take the DERPrograms each FunctionSetAssignments
            names from this source instead of reading the DERProgramList and
            the programs from the server (see :mod:`py20305.client.programs`).
    """
    # Kept for an EndDevice whose FSA list fails to read: the FSAs it named
    # before are still the best knowledge of what it is assigned.
    previous_fsa_hrefs = {href: set(fsas) for href, fsas in state.previous_fsa_hrefs.items()}
    state.clear()
    if assignments is not None:
        # The EndDeviceList is still read, for the SubscriptionListLink.
        device_filter = _no_end_device

    # 1. Device Capability (with raw body for CSIP-AUS detection)
    dcap, raw_dcap = await client.get_with_body(dcap_path, DeviceCapability)
    state.dcap = dcap
    # The server's edition comes from the DeviceCapability when it is not configured.
    client.observe_device_capability(raw_dcap)
    state.poll_rates["dcap"] = normalize_poll_rate(dcap.poll_rate, resource_key="dcap")

    # Auto-detect CSIP-AUS mode from namespace declaration in dcap response
    if b"csipaus" in raw_dcap:
        state.csip_aus_mode = True
        logger.info("CSIP-AUS mode detected from server dcap response")
    # The HTTP client writes the extensions on what discovery saw, unless the
    # caller forced the flag.
    client.observe_csip_aus_detection(state.csip_aus_mode)
    client.csipaus_namespace = _declared_csipaus_namespace(raw_dcap)
    # Extensions named in the configuration replace what the server declares.
    # The HTTP client's flag is forced too: the serializer and the DER resource
    # manager read it to decide whether to send the CSIP-AUS elements.
    configured = client.profile.extensions
    if configured is not None:
        state.csip_aus_mode = bool(configured)
        client.csip_aus_mode = bool(configured)
        if "csip-aus-1.3" in configured:
            client.csipaus_namespace = EXTENSIONS["csip-aus-1.3"]
        elif "csip-aus-1.2" in configured:
            client.csipaus_namespace = EXTENSIONS["csip-aus-1.2"]

    # 2. Time
    time_href = _extract_href(dcap.time_link)
    if time_href:
        state.time_href = time_href
        state.time = await client.get(time_href, Time)
        observe_time_resource(client.timebase, state.time, href=time_href)

    # 3. SelfDevice (optional): the server's own device description. Used by
    #    clients that need the server's electrical context -- e.g. a site
    #    limit published on SelfDevice:DER:DERSettings that connected devices
    #    operate within.
    state.self_device = await _discover_self_device(client, dcap)
    if state.self_device is not None:
        state.poll_rates["sdev"] = normalize_poll_rate(
            state.self_device.device.poll_rate, resource_key="sdev"
        )

    # 4. MUP list href, for telemetry
    mup_href = _extract_href(dcap.mirror_usage_point_list_link)
    if mup_href:
        state.mup_list_href = mup_href
        logger.info("Discovered MirrorUsagePointListLink: %s", mup_href)
    else:
        logger.warning("DeviceCapability has no MirrorUsagePointListLink")

    # 5. EndDevice list
    edev_list_href = _extract_href(dcap.end_device_list_link)
    if not edev_list_href:
        logger.warning("No EndDeviceListLink in DeviceCapability")
        if assignments is not None:
            await refresh_assignments(client, state, assignments)
            _set_derp_poll_rate(state)
        _set_time_poll_rate(state)
        register_device_prefixes(client, state)
        return

    edev_pages = await client.get_list(edev_list_href, EndDeviceList)
    device_mapping = DeviceMapping()

    for page in edev_pages:
        # Capture edev poll rate from first page
        if "edev" not in state.poll_rates and page.poll_rate is not None:
            state.poll_rates["edev"] = normalize_poll_rate(page.poll_rate, resource_key="edev")

        for edev in page.end_device:
            edev_href = edev.href
            if not edev_href:
                continue

            lfdi = edev.l_fdi or b""
            edev_state = EndDeviceState(device=edev, href=edev_href, lfdi=lfdi)

            # Log event list link (for alarm posting)
            log_event_href = _extract_href(edev.log_event_list_link)
            if log_event_href:
                edev_state.log_event_list_href = log_event_href

            # Subscription list link (for subscription management)
            sub_list_href = _extract_href(edev.subscription_list_link)
            if sub_list_href:
                edev_state.subscription_list_href = sub_list_href
                # Capture the SubscriptionList's server-advertised pollRate (once,
                # for the client's own SubscriptionList) so the reconcile
                # poll runs at the rate the server prefers. normalize_poll_rate
                # falls back to the IEEE 900s default when the server omits it.
                if "sub" not in state.poll_rates:
                    try:
                        # Only pollRate is read, so one entry is enough.
                        sep = "&" if "?" in sub_list_href else "?"
                        sub_list = await client.get(
                            f"{sub_list_href}{sep}s=0&l=1", SubscriptionList
                        )
                        state.poll_rates["sub"] = normalize_poll_rate(
                            sub_list.poll_rate, resource_key="sub"
                        )
                    except Exception as exc:
                        # Best-effort: the pollRate is an optimization. Any failure
                        # (protocol, malformed body, transport) just leaves
                        # poll_rates["sub"] unset so the reconcile poll falls back
                        # to the IEEE 2030.5 default cadence.
                        logger.debug(
                            "Could not read SubscriptionList pollRate, using default: %s", exc
                        )
                if state.subscription_list_href is None:
                    state.subscription_list_href = sub_list_href
                    state.subscription_list_owner = (edev_href, lfdi)

            if device_filter is not None and not device_filter(edev_href, lfdi.hex()):
                logger.debug("EndDevice %s is outside this client's device filter", edev_href)
                continue

            # Registration link (for PIN verification)
            reg_href = _extract_href(edev.registration_link)
            if reg_href:
                edev_state.registration_href = reg_href

            # An EndDevice that represents an aggregation: its AggregatedDeviceList
            # and, for a Priority distribution, its AggregationPriority (Annex C.3).
            edev_state.aggregation = await read_aggregation(client, edev)

            # 5a. DER list (optional; server may advertise link without resource).
            # Contained per device: one EndDevice's unreadable DER list must not
            # abort the walk for every other device, and at startup a raise here
            # never completes connect() at all (entry_point._connect_with_retry
            # retries every Sep2Error), which costs the control path as well.
            # The cost of continuing is that this device's DER resource PUTs stay
            # unscheduled (der_resource_manager skips None hrefs), so a real
            # fault logs at error rather than warning.
            der_href = _extract_href(edev.derlist_link)
            if der_href:
                try:
                    # Every page: a list GET without "l" returns one entry.
                    der_pages = await client.get_list(der_href, Derlist)
                    if not der_pages:
                        logger.warning("DER list at %s is absent (404 or 204), no DERs", der_href)
                    edev_state.ders = [der for page in der_pages for der in page.der]
                    hrefs = _der_child_hrefs(
                        edev_state.ders, der_href, legacy_multi_der=client.profile.allows_multi_der
                    )
                    edev_state.der_status_href = hrefs.status
                    edev_state.der_capability_href = hrefs.capability
                    edev_state.der_settings_href = hrefs.settings
                    edev_state.der_availability_href = hrefs.availability
                    edev_state.current_der_controls_href = hrefs.current_controls
                except Sep2ProtocolError as exc:
                    logger.error(
                        "DER list at %s failed to read, no DER resource PUTs for this device: %s",
                        der_href,
                        exc,
                    )
                except Sep2PayloadError as exc:
                    logger.error(
                        "DER list at %s did not parse, no DER resource PUTs for this device: %s",
                        der_href,
                        exc,
                    )

            # 5b. FSA list (optional; server may advertise link without resource)
            fsa_href = _extract_href(edev.function_set_assignments_list_link)
            fsa_list_read = True
            if fsa_href:
                try:
                    fsa_pages = await client.get_list(fsa_href, FunctionSetAssignmentsList)
                except Sep2ProtocolError as exc:
                    if _paging_fault(exc):
                        logger.error(
                            "FSA list at %s stopped answering between pages (%s), skipping",
                            fsa_href,
                            exc.status_code,
                        )
                        fsa_pages = []
                        fsa_list_read = False
                    else:
                        raise
                for fsa_page in fsa_pages:
                    # Capture FSA poll rate from first page
                    if "fsa" not in state.poll_rates and fsa_page.poll_rate is not None:
                        state.poll_rates["fsa"] = normalize_poll_rate(
                            fsa_page.poll_rate, resource_key="fsa"
                        )
                    if hasattr(fsa_page, "subscribable") and fsa_page.subscribable:
                        edev_state.fsa_list_subscribable = True

                    for fsa in fsa_page.function_set_assignments:
                        edev_state.fsa_list.append(fsa)
                        logger.debug("Found FSA %s for device %s", fsa.href, edev_href)

                        # Pricing function set (opt-in): tariff tree per FSA. Done
                        # before the DERProgram branch so an FSA that advertises a
                        # tariff link but no DERProgram list is still discovered.
                        if state.pricing_enabled:
                            await _discover_tariffs_for_fsa(client, fsa, state)

                        # 6. DERProgram list per FSA
                        derp_list_href = _extract_href(fsa.derprogram_list_link)
                        if not derp_list_href:
                            continue

                        if program_source is not None:
                            await _take_provided_programs(
                                program_source, state, device_mapping, fsa.href, edev_href, fsa.href
                            )
                        else:
                            try:
                                derp_pages = await client.get_list(derp_list_href, DerprogramList)
                            except Sep2ProtocolError as exc:
                                if _paging_fault(exc):
                                    logger.error(
                                        "DERP list at %s stopped answering between pages (%s), "
                                        "skipping",
                                        derp_list_href,
                                        exc.status_code,
                                    )
                                    continue
                                raise
                            for derp_page in derp_pages:
                                if hasattr(derp_page, "subscribable") and derp_page.subscribable:
                                    edev_state.derp_list_subscribable = True
                            await _discover_programs_from_pages(
                                client, state, device_mapping, derp_pages, edev_href, fsa.href
                            )

                        # Gap 9: fetch per-FSA Time resource if available
                        fsa_time_href = _extract_href(fsa.time_link)
                        if fsa_time_href and fsa.href:
                            # Recorded from the advertisement, before the fetch
                            # that may fail. The Time poll drives off this map,
                            # so an endpoint that is down right now is retried on
                            # the next poll instead of being forgotten until the
                            # next rediscovery.
                            state.fsa_time_hrefs[fsa.href] = fsa_time_href
                        if fsa_time_href and fsa.href and fsa.href not in state.fsa_time:
                            try:
                                fsa_time = await client.get(fsa_time_href, Time)
                                state.fsa_time[fsa.href] = (fsa_time_href, fsa_time)
                                # IEEE 9.2.3: events from this FSA's programs
                                # follow this Time resource.
                                observe_time_resource(
                                    client.timebase,
                                    fsa_time,
                                    fsa_href=fsa.href,
                                    href=fsa_time_href,
                                )
                            except Sep2ProtocolError as exc:
                                if exc.status_code in (404, 204):
                                    logger.debug(
                                        "FSA Time at %s %s",
                                        fsa_time_href,
                                        _absent_reason(exc.status_code),
                                    )
                                else:
                                    raise

            # Gap 1: dcap fallback -- when no FSA or no programs from FSAs,
            # try discovering DERPrograms directly from DeviceCapability.
            if not edev_state.fsa_list:
                dcap_derp_href = _extract_href(dcap.derprogram_list_link)
                if dcap_derp_href:
                    logger.info("No FSA for %s, falling back to dcap DERProgramListLink", edev_href)
                    if program_source is not None:
                        await _take_provided_programs(
                            program_source, state, device_mapping, dcap_derp_href, edev_href, None
                        )
                    else:
                        try:
                            dcap_derp_pages = await client.get_list(dcap_derp_href, DerprogramList)
                            await _discover_programs_from_pages(
                                client, state, device_mapping, dcap_derp_pages, edev_href, None
                            )
                        except Sep2ProtocolError as exc:
                            if _paging_fault(exc):
                                logger.error(
                                    "dcap DERProgramList at %s stopped answering between "
                                    "pages (%s)",
                                    dcap_derp_href,
                                    exc.status_code,
                                )
                            else:
                                raise

            # Snapshot the FSA hrefs for removal detection on the next poll. When
            # the list did not read through, keep the previous snapshot: the
            # unread list may be the one that names those FSAs.
            if fsa_list_read:
                state.previous_fsa_hrefs[edev_href] = {
                    fsa.href for fsa in edev_state.fsa_list if fsa.href
                }
            elif edev_href in previous_fsa_hrefs:
                state.previous_fsa_hrefs[edev_href] = previous_fsa_hrefs[edev_href]

            # Verify registration PIN if configured. Gate the fetch on map
            # membership so EndDevices without a configured PIN don't incur an
            # extra GET on every (re)discovery in mixed-config deployments.
            if registration_pins and edev_state.registration_href:
                lfdi_hex = edev_state.lfdi.hex() if edev_state.lfdi else ""
                if lfdi_hex in registration_pins:
                    await _verify_registration(
                        client, edev_state.registration_href, lfdi_hex, registration_pins
                    )

            state.end_devices[edev_href] = edev_state

    state.device_mapping = device_mapping

    if assignments is not None:
        await refresh_assignments(client, state, assignments)

    # Set poll rate for DER program control refresh if not already set from the list.
    # A client that reads assigned programs or takes them from a source polls even
    # before it holds any, so programs that arrive later are picked up.
    if state.der_programs or assignments is not None or program_source is not None:
        _set_derp_poll_rate(state)

    _set_time_poll_rate(state)

    # Observations of FSAs the server stopped advertising are of no further use.
    # The snapshot holds each device's FSAs as read now, or its previous FSAs
    # when its list did not read through, so a failed read prunes nothing.
    client.timebase.retain_fsas(
        {href for hrefs in state.previous_fsa_hrefs.values() for href in hrefs}
    )

    register_device_prefixes(client, state)

    logger.info(
        "Discovery complete: %d devices, %d programs",
        len(state.end_devices),
        len(state.der_programs),
    )


async def _refresh_curves_for_program(client: Sep2Client, derp_state: DerProgramState) -> None:
    """Re-fetch the DERCurveList for *derp_state* and replace the cached curves.

    Curves are referenced by the DERControl's curve-link fields
    (opModVoltVar.href, opModVoltWatt.href, etc.). When a server creates a
    new DERControl that references a freshly-created DERCurve, the client
    must re-fetch curves alongside controls. Otherwise the cached curve list
    is stale, the control names a curve the client does not hold, and the
    element is withdrawn (``{"enabled": False}``) instead of applied.

    Failures are logged but not raised; the caller continues with whatever
    cached curves are available.
    """
    curve_list_href = _extract_href(derp_state.program.dercurve_list_link)
    ticket = _start_read()
    if not curve_list_href:
        # Server removed the curve list link or never had one; clear cache.
        if _read_lands(derp_state, "der_curves", ticket):
            derp_state.der_curves = []
        return
    try:
        curve_pages = await client.get_list(curve_list_href, DercurveList)
    except Sep2ProtocolError as exc:
        if _paging_fault(exc):
            # The curves read before the fault are incomplete; keep the ones held.
            logger.error(
                "DERCurve list at %s stopped answering between pages (%s) during refresh",
                curve_list_href,
                exc.status_code,
            )
            return
        raise
    except Sep2PayloadError as exc:
        logger.warning("Skipping DERCurve refresh: %s", exc)
        return
    except Exception:
        logger.warning(
            "Failed to parse DERCurve list at %s during refresh, skipping",
            curve_list_href,
            exc_info=True,
        )
        return

    if _read_lands(derp_state, "der_curves", ticket):
        derp_state.der_curves = [curve for page in curve_pages for curve in page.dercurve]


async def refresh_der_controls(client: Sep2Client, state: DiscoveredState) -> None:
    """Re-fetch DER control lists, DefaultDERControl, and DERCurves for all
    known programs.

    Unlike ``discover()``, this does not clear state or re-run the full
    hierarchy walk. It refreshes the DERControl list, DefaultDERControl, and
    DERCurve list for each already-discovered DERProgram, so new controls,
    DDERC changes, and freshly-created curves are picked up without a
    disruptive state clear.
    """
    for _, derp_state in list(state.der_programs.items()):
        # Refresh DefaultDERControl
        dderc_href = _extract_href(derp_state.program.default_dercontrol_link)
        ticket = _start_read()
        if dderc_href:
            try:
                dderc = await client.get(dderc_href, DefaultDercontrol)
                if _read_lands(derp_state, "default_dercontrol", ticket):
                    derp_state.default_dercontrol = dderc
                    derp_state.default_dercontrol_unread = False
                    state.last_read_defaults[derp_state.href] = derp_state.default_dercontrol
            except Sep2ProtocolError as exc:
                if exc.status_code in (404, 204):
                    logger.debug(
                        "DDERC at %s %s on refresh", dderc_href, _absent_reason(exc.status_code)
                    )
                    if _read_lands(derp_state, "default_dercontrol", ticket):
                        derp_state.default_dercontrol = None
                        derp_state.default_dercontrol_unread = False
                        state.last_read_defaults[derp_state.href] = derp_state.default_dercontrol
                else:
                    raise
            except Sep2PayloadError as exc:
                logger.warning("Skipping DDERC refresh at %s: %s", dderc_href, exc)
                if _read_lands(derp_state, "default_dercontrol", ticket):
                    derp_state.default_dercontrol_unread = True
            except Exception:
                logger.warning(
                    "Failed to parse DDERC at %s during refresh, skipping",
                    dderc_href,
                    exc_info=True,
                )
                if _read_lands(derp_state, "default_dercontrol", ticket):
                    derp_state.default_dercontrol_unread = True
        elif _read_lands(derp_state, "default_dercontrol", ticket):
            # Server removed the DefaultDERControl link — clear cached value
            derp_state.default_dercontrol = None
            derp_state.default_dercontrol_unread = False
            state.last_read_defaults[derp_state.href] = derp_state.default_dercontrol

        # Refresh DERCurve list before controls, so any new curves a fresh
        # control might reference are already cached when the translation
        # layer resolves the curve link.
        await _refresh_curves_for_program(client, derp_state)

        # Refresh DERControl list
        derc_list_href = _extract_href(derp_state.program.dercontrol_list_link)
        if not derc_list_href:
            continue

        ticket = _start_read()
        try:
            derc_pages = await client.get_list(
                derc_list_href, DercontrolList, absent_as_empty=False
            )
        except Sep2ListNotFoundError:
            # Not a list served empty: a server restarting can answer 404 for a
            # moment. Keep the controls held. A program the server removed is
            # dropped by the DERProgram list refresh.
            logger.debug("DERC list at %s not found (HTTP 404) during refresh", derc_list_href)
            continue
        except Sep2ProtocolError as exc:
            if _paging_fault(exc):
                logger.error(
                    "DERC list at %s stopped answering between pages (%s) during refresh",
                    derc_list_href,
                    exc.status_code,
                )
                continue
            raise
        except Sep2PayloadError as exc:
            logger.warning("Skipping DERControl refresh: %s", exc)
            continue
        except Exception:
            logger.warning(
                "Failed to parse DERControl list at %s during refresh, skipping",
                derc_list_href,
                exc_info=True,
            )
            continue

        _store_der_controls(derp_state, derc_pages, ticket)

    logger.debug("Refreshed DER controls for %d programs", len(state.der_programs))


async def refresh_der_controls_for_program(
    client: Sep2Client, state: DiscoveredState, program_href: str, *, strict: bool = False
) -> bool:
    """Re-fetch DERControl list and DefaultDERControl for a single program.

    Returns True if the program was found and refreshed, False if
    *program_href* is not in state (e.g. removed between notification
    and fetch).

    A failed fetch is logged and skipped, and the call still returns True, so
    a poll carries on. ``strict`` raises it instead, for a caller that hands
    the failure back to whoever asked, so the request can be retried. A
    DefaultDERControl the server reports absent (404, 204) is not a failure.
    A DERControl list that answers 404 keeps the controls held; ``strict``
    raises that too, since the notified update was not read.
    """
    derp_state = state.der_programs.get(program_href)
    if derp_state is None:
        logger.warning("Program %s not found in state during targeted refresh", program_href)
        return False

    # Refresh DefaultDERControl
    dderc_href = _extract_href(derp_state.program.default_dercontrol_link)
    ticket = _start_read()
    if dderc_href:
        try:
            dderc = await client.get(dderc_href, DefaultDercontrol)
            if _read_lands(derp_state, "default_dercontrol", ticket):
                derp_state.default_dercontrol = dderc
                derp_state.default_dercontrol_unread = False
                state.last_read_defaults[derp_state.href] = derp_state.default_dercontrol
        except Sep2ProtocolError as exc:
            if exc.status_code in (404, 204):
                logger.debug(
                    "DDERC at %s %s on targeted refresh",
                    dderc_href,
                    _absent_reason(exc.status_code),
                )
                if _read_lands(derp_state, "default_dercontrol", ticket):
                    derp_state.default_dercontrol = None
                    derp_state.default_dercontrol_unread = False
                    state.last_read_defaults[derp_state.href] = derp_state.default_dercontrol
            else:
                raise
        except Sep2PayloadError as exc:
            if strict:
                raise
            logger.warning("Skipping DDERC targeted refresh at %s: %s", dderc_href, exc)
            if _read_lands(derp_state, "default_dercontrol", ticket):
                derp_state.default_dercontrol_unread = True
        except Exception:
            if strict:
                raise
            logger.warning(
                "Failed to parse DDERC at %s during targeted refresh, skipping",
                dderc_href,
                exc_info=True,
            )
            if _read_lands(derp_state, "default_dercontrol", ticket):
                derp_state.default_dercontrol_unread = True
    elif _read_lands(derp_state, "default_dercontrol", ticket):
        derp_state.default_dercontrol = None
        derp_state.default_dercontrol_unread = False
        state.last_read_defaults[derp_state.href] = derp_state.default_dercontrol

    # Refresh DERCurve list before controls so any newly-referenced curves
    # are cached when the translation layer resolves curve links.
    await _refresh_curves_for_program(client, derp_state)

    # Refresh DERControl list
    derc_list_href = _extract_href(derp_state.program.dercontrol_list_link)
    if derc_list_href:
        ticket = _start_read()
        try:
            derc_pages = await client.get_list(
                derc_list_href, DercontrolList, absent_as_empty=False
            )
        except Sep2ListNotFoundError:
            # Not a list served empty: a server restarting can answer 404 for a
            # moment. Keep the controls held. A program the server removed is
            # dropped by the DERProgram list refresh. Under ``strict`` the list
            # was not read, so the caller is told and can retry the request.
            if strict:
                raise
            logger.debug(
                "DERC list at %s not found (HTTP 404) during targeted refresh", derc_list_href
            )
            return True
        except Sep2ProtocolError as exc:
            if _paging_fault(exc) and not strict:
                logger.error(
                    "DERC list at %s stopped answering between pages (%s) during targeted refresh",
                    derc_list_href,
                    exc.status_code,
                )
                return True
            raise
        except Sep2PayloadError as exc:
            if strict:
                raise
            logger.warning("Skipping DERControl targeted refresh: %s", exc)
            return True
        except Exception:
            if strict:
                raise
            logger.warning(
                "Failed to parse DERControl list at %s during targeted refresh, skipping",
                derc_list_href,
                exc_info=True,
            )
            return True

        _store_der_controls(derp_state, derc_pages, ticket)

    logger.debug("Targeted refresh complete for program %s", program_href)
    return True


async def refresh_end_device_lists(client: Sep2Client, state: DiscoveredState) -> None:
    """Re-fetch the EndDeviceList from the DeviceCapability link.

    This updates EndDevice data (like changedTime) but does NOT re-discover
    FSA or DERProgram hierarchies. Useful for catching device-level changes
    without full rediscovery.
    """
    # Get the EndDeviceList href from dcap
    if not state.dcap:
        logger.warning("No DeviceCapability in state, skipping EndDevice list refresh")
        return

    edev_list_href = _extract_href(state.dcap.end_device_list_link)
    if not edev_list_href:
        logger.warning("No EndDeviceListLink in DeviceCapability")
        return

    try:
        edev_pages = await client.get_list(edev_list_href, EndDeviceList)
    except Sep2ProtocolError as exc:
        logger.warning("Failed to refresh EndDeviceList at %s: %s", edev_list_href, exc)
        return

    # Update existing devices with refreshed data
    for page in edev_pages:
        for edev in page.end_device:
            edev_href = edev.href
            if not edev_href:
                continue

            if edev_href in state.end_devices:
                # Update the device object and LFDI
                state.end_devices[edev_href].device = edev
                state.end_devices[edev_href].lfdi = edev.l_fdi or b""
                # The distribution, members and priority may change (§8.7.3.1:
                # a member is disabled before it is removed).
                edev_state = state.end_devices[edev_href]
                edev_state.aggregation = await read_aggregation(
                    client, edev, edev_state.aggregation
                )

    register_device_prefixes(client, state)
    logger.debug("Refreshed EndDevice list with %d devices", len(state.end_devices))


def aggregations_poll_interval(state: DiscoveredState) -> int | None:
    """Return the shortest poll interval of the discovered aggregations, or None."""
    fallback = state.poll_rates.get("edev") or DEFAULT_POLL_RATE
    rates = [
        rate
        for edev_state in state.end_devices.values()
        if edev_state.aggregation is not None
        and (rate := aggregation_poll_rate(edev_state.aggregation, fallback)) is not None
    ]
    return min(rates) if rates else None


async def refresh_aggregations(
    client: Sep2Client, state: DiscoveredState, last_read: dict[str, float], now: float
) -> None:
    """Read again each aggregation whose poll interval has elapsed.

    This runs on its own schedule, so an aggregation stays current while a
    subscription suppresses the EndDeviceList poll. ``last_read`` maps an
    EndDevice href to the monotonic time of its last read here; an EndDevice
    with no entry is due. A read that fails keeps the previous members and
    priority. A read that an EndDeviceList refresh overtook is dropped.
    """
    fallback = state.poll_rates.get("edev") or DEFAULT_POLL_RATE
    for edev_href, edev_state in list(state.end_devices.items()):
        info = edev_state.aggregation
        if info is None:
            continue
        rate = aggregation_poll_rate(info, fallback)
        if rate is None:
            continue
        previous = last_read.get(edev_href)
        # One second of slack, so a tick that wakes just early still reads.
        if previous is not None and now - previous < rate - 1:
            continue
        device = edev_state.device
        fresh = await read_aggregation(client, device, info)
        last_read[edev_href] = now
        # An EndDeviceList refresh or a rediscovery may have replaced the
        # EndDevice or its aggregation while this read was in flight. Its data
        # is newer, so this read is dropped.
        if (
            state.end_devices.get(edev_href) is edev_state
            and edev_state.device is device
            and edev_state.aggregation is info
        ):
            edev_state.aggregation = fresh


async def refresh_function_set_assignments(
    client: Sep2Client, state: DiscoveredState, *, skip_hrefs: set[str] | None = None
) -> list[str]:
    """Re-fetch FSA lists for all known end devices.

    Returns a list of program hrefs from removed FSAs (Gap 3: IEEE 8.8.3).
    Callers should cancel active events from these programs.

    ``skip_hrefs`` names FSA list hrefs that have an active subscription: the poll
    path passes these so it doesn't re-fetch a resource we're already subscribed to
    (IEEE 2030.5 §8.9.3.4 rule (r)). A single cancelled FSA can then be polled while
    its siblings stay subscription-only. Discovery/rediscovery pass nothing (a full
    re-sync refreshes every FSA).
    """
    removed_program_hrefs: list[str] = []

    if not state.end_devices:
        return removed_program_hrefs

    for edev_href, edev_state in list(state.end_devices.items()):
        # Refresh FSA list
        fsa_href = _extract_href(edev_state.device.function_set_assignments_list_link)
        if not fsa_href:
            continue
        if skip_hrefs and fsa_href in skip_hrefs:
            continue  # active subscription -> rule (r): don't poll it

        try:
            fsa_pages = await client.get_list(fsa_href, FunctionSetAssignmentsList)
        except Sep2ProtocolError as exc:
            if _paging_fault(exc):
                logger.error(
                    "FSA list at %s stopped answering between pages (%s) during refresh",
                    fsa_href,
                    exc.status_code,
                )
                continue
            raise

        edev_state.fsa_list.clear()
        for fsa_page in fsa_pages:
            edev_state.fsa_list.extend(fsa_page.function_set_assignments)

        # Gap 3: detect removed FSAs by comparing to previous snapshot
        current_fsa_hrefs = {fsa.href for fsa in edev_state.fsa_list if fsa.href}
        previous = state.previous_fsa_hrefs.get(edev_href, set())
        removed_fsas = previous - current_fsa_hrefs

        if removed_fsas:
            logger.info(
                "Detected %d removed FSA(s) for %s: %s",
                len(removed_fsas),
                edev_href,
                removed_fsas,
            )
            for removed_fsa_href in removed_fsas:
                removed_program_hrefs.extend(state.programs_from_fsa(removed_fsa_href))
                # Stop polling the departed FSA's Time resource. Left in place
                # these entries are fetched forever: a 404 on a removed FSA is
                # benign to the Time poll (its siblings still refresh), so
                # nothing ever escalates and nothing ever removes them.
                state.fsa_time.pop(removed_fsa_href, None)
                state.fsa_time_hrefs.pop(removed_fsa_href, None)
                client.timebase.forget_fsa(removed_fsa_href)

        # Update snapshot for next poll
        state.previous_fsa_hrefs[edev_href] = current_fsa_hrefs

    logger.debug("Refreshed FSA lists for %d end devices", len(state.end_devices))
    return removed_program_hrefs


async def refresh_tariffs(client: Sep2Client, state: DiscoveredState) -> None:
    """Re-walk the tariff tree from all known FSAs (Pricing poll refresh).

    Rebuilds ``state.tariff_profiles`` so newly-added TimeTariffIntervals are
    picked up and expired ones drop out. No-op unless pricing is enabled. The
    walk dedupes within this refresh (the global tariff tree is reachable from
    every FSA), so each profile is fetched once.

    The new tree is built in a separate dict and assigned when the walk
    completes. Readers never see a partly built tree, and a walk that raises
    leaves the previous tree in place.

    Only a successful read removes anything. A list read that fails keeps
    what the previous tree held below it, so a transient failure does not end
    a live price. Each TariffProfileList is read once per refresh, however
    many FSAs link to it, so a failed second read cannot undo a removal the
    first read confirmed.
    """
    if not state.pricing_enabled:
        return
    previous = state.tariff_profiles
    profiles: dict[str, TariffProfileState] = {}
    # TariffProfileList href -> whether this refresh read it successfully.
    list_reads: dict[str, bool] = {}
    for edev_state in list(state.end_devices.values()):
        for fsa in list(edev_state.fsa_list):
            tp_list_href = _extract_href(fsa.tariff_profile_list_link)
            if tp_list_href is None or tp_list_href in list_reads:
                continue
            list_reads[tp_list_href] = await _discover_tariffs_for_fsa(
                client, fsa, state, profiles, previous
            )
    for href, tp_state in previous.items():
        # A profile missing from this walk may still be served when the list
        # it came from could not be read.
        if href not in profiles and list_reads.get(tp_state.tp_list_href or "") is False:
            profiles[href] = tp_state
    state.tariff_profiles = profiles


async def refresh_der_programs(
    client: Sep2Client,
    state: DiscoveredState,
    withdrawn: list[tuple[str, str]] | None = None,
    program_source: ProgramSource | None = None,
) -> list[str]:
    """Re-fetch DER program lists from all known FSAs.

    Updates existing programs (primacy, program object) and discovers new
    programs that have appeared since the last full discovery. New programs
    are fully discovered (DDERC, DERC list, curves) and added to the device
    mapping.

    Prunes programs that are no longer present in any FSA's DER program
    list. Programs from FSAs whose DERP list returned 404 are preserved
    (we can't verify their status).

    Also drops each (program, device) pair the device's current function set
    assignments no longer name, so a device withdrawn from a program stops
    receiving that program's controls while other devices keep it. This gives
    the mapping a full discovery would build: a DER client discovers its
    DERPrograms through its function set assignments (IEEE 2030.5-2023
    §10.10.4.1). A device with no assignments is mapped from the
    DeviceCapability program list when there is one, as full discovery does. A
    device with a program list that could not be read, or that the server
    answered with no list at all (404 or 204), keeps all of its pairs, because
    the unread list may be the one that names them.

    ``withdrawn``, when given, receives each ``(program_href, device_href)``
    pair dropped from the mapping, so a caller can end the control a running
    event still holds on that device.

    ``program_source``, when given, supplies each assignment's programs in
    place of the server: each program held is replaced by the source's copy,
    DERControls, DefaultDERControl and DERCurves included, and an assignment
    the source does not know is treated as a list that could not be read.

    Returns a list of removed program hrefs so callers can cancel events.
    """
    if not state.end_devices:
        return []

    # Track which programs are confirmed alive and which FSAs we couldn't verify.
    seen_programs: set[str] = set()
    unreachable_fsas: set[str | None] = set()
    # The (program, device) pairs the walk found, and the devices whose pairs
    # cannot be judged because one of their DERP lists was not read.
    seen_pairs: set[tuple[str, str]] = set()
    unverified_devices: set[str] = set()

    async def walk(derp_pages: list[Any], edev_href: str, fsa_href: str | None) -> None:
        """Record the programs and pairs one program list names for a device."""
        for derp_page in derp_pages:
            for derp in derp_page.derprogram:
                derp_href = derp.href
                if not derp_href:
                    continue

                seen_programs.add(derp_href)
                seen_pairs.add((derp_href, edev_href))
                # Outside the branches below: those ask whether the
                # *program* is new, while the entry that needs creating is
                # the *(program, device)* pair. A device whose new function
                # set assignment names a program already known took the
                # update branch and was never mapped onto it, so it received
                # none of that program's controls until a full discovery
                # rebuilt the mapping. Unconditional here matches what full
                # discovery does, and is safe because `add` admits a pair
                # once -- appending on every refresh poll would grow the
                # dispatch target list without bound.
                state.device_mapping.add(derp_href, edev_href)

                if derp_href in state.der_programs:
                    # Update the program object and primacy
                    state.der_programs[derp_href].program = derp
                    state.der_programs[derp_href].primacy = (
                        derp.primacy.value if derp.primacy is not None else 0
                    )
                else:
                    # New program discovered during refresh
                    derp_state = await _discover_program(client, derp, derp_href)
                    derp_state.discovered_from_fsa_href = fsa_href
                    state.der_programs[derp_href] = derp_state
                    if not derp_state.default_dercontrol_unread:
                        state.last_read_defaults[derp_href] = derp_state.default_dercontrol
                    logger.info(
                        "Discovered new program %s (primacy=%d) during refresh",
                        derp_href,
                        derp_state.primacy,
                    )

    # Programs replaced from the source in this refresh, so a program reached
    # through several assignments is copied once.
    taken: set[str] = set()

    async def take(assignment_href: str | None, edev_href: str, fsa_href: str | None) -> bool:
        """Record the programs the source gives for one assignment of a device."""
        provided = (
            await program_source.programs_for(assignment_href)
            if program_source is not None and assignment_href
            else None
        )
        if provided is None:
            return False
        for program in provided:
            seen_programs.add(program.href)
            seen_pairs.add((program.href, edev_href))
            state.device_mapping.add(program.href, edev_href)
            if program.href in taken:
                continue
            taken.add(program.href)
            held = state.der_programs.get(program.href)
            origin = held.discovered_from_fsa_href if held is not None else fsa_href
            state.der_programs[program.href] = provided_copy(program, origin)
        return True

    # The DeviceCapability program list serves a device with no assignments.
    # Read once however many devices need it; None when it could not be read.
    dcap_derp_href = _extract_href(state.dcap.derprogram_list_link) if state.dcap else None
    dcap_pages: list[Any] | None = None
    dcap_read = False

    for edev_href, edev_state in list(state.end_devices.items()):
        for fsa in edev_state.fsa_list:
            derp_list_href = _extract_href(fsa.derprogram_list_link)
            if not derp_list_href:
                continue

            if program_source is not None:
                if not await take(fsa.href, edev_href, fsa.href):
                    unreachable_fsas.add(fsa.href)
                    unverified_devices.add(edev_href)
                continue

            try:
                derp_pages = await client.get_list(derp_list_href, DerprogramList)
            except Sep2ProtocolError as exc:
                if _paging_fault(exc):
                    logger.error(
                        "DERP list at %s stopped answering between pages (%s) during refresh",
                        derp_list_href,
                        exc.status_code,
                    )
                    unreachable_fsas.add(fsa.href)
                    unverified_devices.add(edev_href)
                    continue
                raise

            if not derp_pages:
                # ``get_list`` returns no page for a 404 or 204 on the first
                # one, which is a list the server did not serve, not a list
                # served empty. Only a served list can show a withdrawal.
                unverified_devices.add(edev_href)
            await walk(derp_pages, edev_href, fsa.href)

        if not edev_state.fsa_list and dcap_derp_href:
            if program_source is not None:
                if not await take(dcap_derp_href, edev_href, None):
                    # Programs from this list carry no FSA href.
                    unreachable_fsas.add(None)
                    unverified_devices.add(edev_href)
                continue
            if not dcap_read:
                dcap_read = True
                try:
                    dcap_pages = await client.get_list(dcap_derp_href, DerprogramList)
                except Sep2ProtocolError as exc:
                    if not _paging_fault(exc):
                        raise
                    logger.error(
                        "dcap DERProgramList at %s stopped answering between pages (%s) "
                        "during refresh",
                        dcap_derp_href,
                        exc.status_code,
                    )
            if dcap_pages:
                await walk(dcap_pages, edev_href, None)
            else:
                unverified_devices.add(edev_href)

    # Drop the pairs no current assignment names. Reconciled against what the
    # walk saw rather than driven by which FSA disappeared: a device can reach
    # one program through two FSAs, and withdrawing one of them leaves the pair.
    # Only devices this walk covered are judged.
    mapping = state.device_mapping
    for edev_href in state.end_devices:
        if edev_href in unverified_devices:
            continue
        for program_href in list(mapping.device_to_programs.get(edev_href, [])):
            if (program_href, edev_href) not in seen_pairs:
                logger.info(
                    "Removing %s from program %s (no longer in its function set assignments)",
                    edev_href,
                    program_href,
                )
                mapping.remove_pair(program_href, edev_href)
                if withdrawn is not None:
                    withdrawn.append((program_href, edev_href))

    # Prune programs no longer in any FSA's DERP list. Preserve programs
    # from FSAs we couldn't reach (404) since we can't confirm removal, and
    # programs still mapped to a device whose list was not read: that list may
    # name them, whichever FSA first named them. This keeps the program for
    # the pair kept above.
    removed: list[str] = []
    for href, ps in list(state.der_programs.items()):
        if href in seen_programs:
            continue
        if ps.discovered_from_fsa_href in unreachable_fsas:
            continue
        if unverified_devices.intersection(mapping.program_to_devices.get(href, ())):
            continue
        logger.info("Removing stale program %s (no longer in any DERP list)", href)
        state.forget_program(href)
        removed.append(href)

    logger.debug(
        "Refreshed DER programs for %d end devices (%d pruned)",
        len(state.end_devices),
        len(removed),
    )
    return removed


def _set_derp_poll_rate(state: DiscoveredState) -> None:
    """Default the DERProgram poll rate to the DeviceCapability's when no list gave one.

    Per IEEE 2030.5, the DeviceCapability pollRate is the default for the
    entire hierarchy unless a more specific rate is provided on a sub-resource.
    """
    if "derp" in state.poll_rates:
        return
    dcap_rate = state.poll_rates.get("dcap")
    state.poll_rates["derp"] = normalize_poll_rate(
        None, resource_key="derp", default=dcap_rate or DEFAULT_POLL_RATE
    )


def _set_time_poll_rate(state: DiscoveredState) -> None:
    """Schedule the Time poll at the shortest rate any Time resource asked for.

    One poll refreshes the global Time and every per-FSA Time, so it runs as
    often as the most demanding of them. A Time resource advertising 0 asks for
    no polling of itself; it does not switch off the poll the others need, so it
    is left out. With no usable rate -- or no Time resource read -- the dcap rate
    applies.

    Either scope is reason enough to schedule it: a server may publish no
    DeviceCapability TimeLink while its FSAs each publish one, and gating on the
    global href alone left that deployment with a per-FSA observation frozen at
    discovery -- the offset event classification actually reads. The advertised
    hrefs are what gate it, not the resources successfully read: an FSA Time
    endpoint that was down during discovery still needs the poll that retries
    it.
    """
    if not (state.time_href or state.fsa_time_hrefs):
        return
    asked = [t.poll_rate for _, t in state.fsa_time.values()]
    if state.time is not None:
        asked.append(state.time.poll_rate)
    rates = [rate for rate in asked if rate is not None and rate > 0]
    dcap_rate = state.poll_rates.get("dcap")
    state.poll_rates["time"] = normalize_poll_rate(
        min(rates, default=None),
        resource_key="time",
        default=dcap_rate or DEFAULT_POLL_RATE,
    )
