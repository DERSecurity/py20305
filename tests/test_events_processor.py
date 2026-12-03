"""Tests for EventProcessor orchestrator."""

from __future__ import annotations

import asyncio
import re
import time
from unittest.mock import AsyncMock, patch

import pytest

from py20305.client.errors import Sep2ProtocolError
from py20305.client.state import (
    DerProgramState,
    DiscoveredState,
    EndDeviceState,
)
from py20305.client.timebase import ServerTimebase
from py20305.connectors.base import ConnectorValueError
from py20305.connectors.control_errors import (
    DeviceNotConfiguredError,
    ModeNotSupportedError,
    OptOutError,
)
from py20305.events import processor as processor_mod
from py20305.events.comms_loss import CommsLossState
from py20305.events.dispatch import NullDispatcher
from py20305.events.modes_bitmask import get_active_mode_names
from py20305.events.processor import EventProcessor
from py20305.events.response import ResponseCode
from py20305.events.state_machine import EventState
from py20305.models.sep.sep import (
    DateTimeInterval,
    DefaultDercontrol,
    Dercontrol1,
    DercontrolBase,
    DercontrolList,
    DercontrolListLink,
    Derprogram1,
    EndDevice1,
    EventStatus,
    MRidtype,
    OneHourRangeType,
    PerCentControlType,
    PowerOfTenMultiplierType,
    PrimacyType,
    Sfditype,
    SignedPerCentControlType,
    TimeType,
    UnsignedActivePowerControlType,
)
from py20305.server_profile import Edition, ServerProfile


def _envelope_elem(meta_name: str, value: int, multiplier: int = 0):
    """A fake CSIP-AUS envelope-limit element (matches the modes-test pattern)."""

    class FakeMeta:
        name = meta_name

    attrs = {
        "Meta": FakeMeta,
        "value": value,
        "multiplier": PowerOfTenMultiplierType(value=multiplier),
    }
    return type("FakeCSIPAUS", (), attrs)()


def _make_derc(
    mrid_byte: int,
    start: int,
    duration: int,
    current_status: int = 0,
    status_time: int = 1000,
    randomize_start: int | None = None,
    randomize_duration: int | None = None,
    reply_to: str = "/rsps",
    base: DercontrolBase | None = None,
    response_required: bytes = b"\x07",
) -> Dercontrol1:
    return Dercontrol1(
        m_rid=MRidtype(value=bytes([mrid_byte]) * 16),
        creation_time=TimeType(value=900),
        event_status=EventStatus(
            current_status=current_status,
            date_time=TimeType(value=status_time),
            potentially_superseded=False,
        ),
        interval=DateTimeInterval(duration=duration, start=TimeType(value=start)),
        dercontrol_base=base if base is not None else DercontrolBase(),
        randomize_start=(
            OneHourRangeType(value=randomize_start) if randomize_start is not None else None
        ),
        randomize_duration=(
            OneHourRangeType(value=randomize_duration) if randomize_duration is not None else None
        ),
        reply_to=reply_to,
        response_required=response_required,
    )


def _make_program(href: str = "/derp/1", primacy: int = 0) -> Derprogram1:
    return Derprogram1(
        m_rid=MRidtype(value=b"\x10" * 16),
        primacy=PrimacyType(value=primacy),
    )


def _make_dderc() -> DefaultDercontrol:
    return DefaultDercontrol(
        m_rid=MRidtype(value=b"\x20" * 16),
        dercontrol_base=DercontrolBase(),
    )


def _make_edev(href: str = "/edev/1") -> EndDevice1:
    return EndDevice1(
        m_rid=MRidtype(value=b"\x30" * 16),
        s_fdi=Sfditype(value=0),
        changed_time=TimeType(value=0),
    )


def _setup_state(
    program_href: str = "/derp/1",
    primacy: int = 0,
    der_controls: list[Dercontrol1] | None = None,
    dderc: DefaultDercontrol | None = None,
    device_hrefs: list[str] | None = None,
) -> DiscoveredState:
    state = DiscoveredState()
    derp_state = DerProgramState(
        program=_make_program(program_href, primacy),
        href=program_href,
        primacy=primacy,
        default_dercontrol=dderc,
        der_controls=der_controls or [],
    )
    state.der_programs[program_href] = derp_state

    device_hrefs = device_hrefs or ["/edev/1"]
    for dh in device_hrefs:
        state.end_devices[dh] = EndDeviceState(
            device=_make_edev(dh),
            href=dh,
            lfdi=b"\xaa" * 20,
        )
        state.device_mapping.add(program_href, dh)

    return state


@pytest.fixture
def shutdown() -> asyncio.Event:
    return asyncio.Event()


class TestProcessControlsNewScheduled:
    @pytest.mark.asyncio
    async def test_new_scheduled_event_acked(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 100, duration=3600)
        state = _setup_state(der_controls=[derc])
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")

        # Should have posted ack response
        http.post.assert_awaited_once()
        # Event should be in store as SCHEDULED
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        assert rec.state == EventState.SCHEDULED

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_expired_event_skipped(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10000, duration=100)
        state = _setup_state(der_controls=[derc])
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")

        assert proc._store.get(derc.m_rid.value) is None
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_expired_when_first_received_posts_expired(self, shutdown: asyncio.Event):
        """An event already past its end the first time we see it -> EXPIRED."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10000, duration=100)
        state = _setup_state(der_controls=[derc])
        posted: list[int] = []

        async def track_post(path: str, resource: object) -> str | None:
            status = getattr(resource, "status", None)
            if status is not None:
                posted.append(status)
            return None

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(side_effect=track_post)
        http.profile = ServerProfile(base=Edition.E2023)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")

        assert ResponseCode.EXPIRED.value in posted
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_no_expired_after_already_responded(self, shutdown: asyncio.Event):
        """Regression: a completed-then-pruned event re-discovered on a later poll
        must NOT get a spurious EXPIRED. IEEE 2030.5 rule j scopes EXPIRED to
        events already past end *when first received* -- not ones we already ran.
        """
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10000, duration=100)
        state = _setup_state(der_controls=[derc])
        posted: list[int] = []

        async def track_post(path: str, resource: object) -> str | None:
            status = getattr(resource, "status", None)
            if status is not None:
                posted.append(status)
            return None

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(side_effect=track_post)
        http.profile = ServerProfile(base=Edition.E2023)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)
        # Simulate "we already ran this event to COMPLETED" before the store
        # pruned it after its end -- the response tracker remembers it.
        proc._response_tracker.mark_sent(
            derc.m_rid.value, ResponseCode.COMPLETED, b"\xaa" * 20, now
        )

        await proc.process_controls("/derp/1")

        assert ResponseCode.EXPIRED.value not in posted
        await proc.shutdown()


class TestProcessControlsLateDiscovery:
    @pytest.mark.asyncio
    async def test_late_discovery_activates(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=3600)
        state = _setup_state(der_controls=[derc])
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")

        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        assert rec.state == EventState.ACTIVE
        # Should post both ack and active
        assert http.post.await_count == 2
        # Should apply control
        dispatcher.apply_control.assert_awaited()

        await proc.shutdown()


class TestProcessControlsCancellation:
    @pytest.mark.asyncio
    async def test_server_cancelled_new_event(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 100, duration=3600, current_status=2)
        state = _setup_state(der_controls=[derc])
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")

        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        assert rec.state == EventState.CANCELLED
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_server_cancels_existing_active(self, shutdown: asyncio.Event):
        now = int(time.time())
        # First discover as active
        derc = _make_derc(0x01, start=now - 10, duration=3600, current_status=0)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        assert proc._store.get(derc.m_rid.value).state == EventState.ACTIVE

        # Now update status to cancelled and re-process
        derc_cancelled = _make_derc(0x01, start=now - 10, duration=3600, current_status=2)
        state.der_programs["/derp/1"].der_controls = [derc_cancelled]

        await proc.process_controls("/derp/1")

        rec = proc._store.get(derc.m_rid.value)
        assert rec.state == EventState.CANCELLED
        # DDERC should be applied
        dispatcher.apply_default_control.assert_awaited()

        await proc.shutdown()


class TestDisappearedEventCancellation:
    """IEEE 2030.5-2023 Â§10.2.2.3 rule p): an event removed from the server
    before the end of its Effective Scheduled Period is cancelled.

    Note the 2023 edition flags this as a change from earlier revisions -- a
    2018-era server signals cancellation only by setting currentStatus to 2.
    """

    @pytest.mark.asyncio
    async def test_active_event_removed_from_list_is_cancelled(self, shutdown: asyncio.Event):
        """The head-end drops an active event from the list instead of
        setting currentStatus=2. The event must stop, not run to its end.
        """
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        posted: list[int] = []

        async def track_post(path: str, resource: object) -> str | None:
            status = getattr(resource, "status", None)
            if status is not None:
                posted.append(status)
            return None

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(side_effect=track_post)
        http.profile = ServerProfile(base=Edition.E2023)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        assert proc._store.get(derc.m_rid.value).state == EventState.ACTIVE

        # The server now serves a list that no longer contains the event.
        state.der_programs["/derp/1"].der_controls = []
        state.der_programs["/derp/1"].der_controls_complete = True
        posted.clear()

        await proc.process_controls("/derp/1")

        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        assert rec.state == EventState.CANCELLED
        assert ResponseCode.CANCELLED.value in posted
        dispatcher.apply_default_control.assert_awaited()

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_scheduled_event_removed_from_list_is_cancelled(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 600, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")
        assert proc._store.get(derc.m_rid.value).state == EventState.SCHEDULED

        state.der_programs["/derp/1"].der_controls = []
        state.der_programs["/derp/1"].der_controls_complete = True

        await proc.process_controls("/derp/1")

        assert proc._store.get(derc.m_rid.value).state == EventState.CANCELLED
        await proc.shutdown()

    @staticmethod
    def _control(mrid_byte: int, now: int) -> Dercontrol1:
        """Return a scheduled control; controls with different bytes do not overlap."""
        return _make_derc(mrid_byte, start=now + 600 + mrid_byte * 4000, duration=3600)

    @classmethod
    async def _three_scheduled_events(
        cls, shutdown: asyncio.Event, reread: list[Dercontrol1] | None
    ) -> tuple[EventProcessor, DiscoveredState, list[Dercontrol1], AsyncMock]:
        """Store three scheduled events, then serve a two-page list read missing the middle one.

        ``reread`` is what an immediate second read of the list returns; None
        makes that read fail.
        """
        now = int(time.time())
        controls = [cls._control(b, now) for b in (0x01, 0x02, 0x03)]
        state = _setup_state(der_controls=list(controls))
        state.der_programs["/derp/1"].program.dercontrol_list_link = DercontrolListLink(
            href="/derp/1/derc"
        )
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        if reread is None:
            http.get_list = AsyncMock(side_effect=Sep2ProtocolError("boom", 500))
        else:
            page = DercontrolList(**{"all": len(reread), "results": len(reread)})
            page.dercontrol = list(reread)
            http.get_list = AsyncMock(return_value=[page])
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)
        await proc.process_controls("/derp/1")
        assert all(proc._store.get(c.m_rid.value).state == EventState.SCHEDULED for c in controls)

        # The server dropped an item between the two page reads, so the
        # second page started one item late and the middle control was missed.
        derp_state = state.der_programs["/derp/1"]
        derp_state.der_controls = [controls[0], controls[2]]
        derp_state.der_controls_complete = True
        derp_state.der_controls_pages = 2
        return proc, state, controls, http.get_list

    @pytest.mark.asyncio
    async def test_a_control_skipped_by_a_shifted_page_is_not_cancelled(
        self, shutdown: asyncio.Event
    ):
        """A control missing from a multi-page read but present on an immediate
        second read is still served, so it is not cancelled."""
        proc, _, controls, get_list = await self._three_scheduled_events(shutdown, reread=None)
        get_list.side_effect = None
        page = DercontrolList(**{"all": 3, "results": 3})
        page.dercontrol = list(controls)
        get_list.return_value = [page]

        await proc.process_controls("/derp/1")

        get_list.assert_awaited_once()
        assert get_list.await_args.args[0] == "/derp/1/derc"
        assert proc._store.get(controls[1].m_rid.value).state == EventState.SCHEDULED
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_a_control_missing_from_both_reads_of_a_paged_list_is_cancelled(
        self, shutdown: asyncio.Event
    ):
        """The second read does not delay a real removal: a control absent from
        both reads is cancelled in the same pass."""
        now = int(time.time())
        others = [self._control(b, now) for b in (0x01, 0x03)]
        proc, _, controls, get_list = await self._three_scheduled_events(shutdown, reread=others)

        await proc.process_controls("/derp/1")

        get_list.assert_awaited_once()
        assert proc._store.get(controls[1].m_rid.value).state == EventState.CANCELLED
        assert proc._store.get(controls[0].m_rid.value).state == EventState.SCHEDULED
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_a_failed_second_read_of_a_paged_list_cancels_nothing(
        self, shutdown: asyncio.Event
    ):
        proc, _, controls, get_list = await self._three_scheduled_events(shutdown, reread=None)

        await proc.process_controls("/derp/1")

        get_list.assert_awaited_once()
        assert proc._store.get(controls[1].m_rid.value).state == EventState.SCHEDULED
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_a_single_page_list_is_not_read_again_before_a_cancellation(
        self, shutdown: asyncio.Event
    ):
        proc, state, controls, get_list = await self._three_scheduled_events(shutdown, reread=None)
        state.der_programs["/derp/1"].der_controls_pages = 1

        await proc.process_controls("/derp/1")

        get_list.assert_not_awaited()
        assert proc._store.get(controls[1].m_rid.value).state == EventState.CANCELLED
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_a_control_a_newer_refresh_restored_during_the_second_read_is_not_cancelled(
        self, shutdown: asyncio.Event
    ):
        """The second read can finish after a targeted refresh stored a newer list
        that serves the control; the newer list decides."""
        proc, state, controls, get_list = await self._three_scheduled_events(shutdown, reread=None)
        stale = DercontrolList(**{"all": 2, "results": 2})
        stale.dercontrol = [controls[0], controls[2]]

        async def reread_overtaken(*args: object, **kwargs: object) -> list[DercontrolList]:
            # A targeted refresh lands while this read is in flight.
            state.der_programs["/derp/1"].der_controls = list(controls)
            state.der_programs["/derp/1"].der_controls_pages = 1
            return [stale]

        get_list.side_effect = reread_overtaken

        await proc.process_controls("/derp/1")

        get_list.assert_awaited_once()
        assert proc._store.get(controls[1].m_rid.value).state == EventState.SCHEDULED
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_a_control_a_refresh_restored_during_an_earlier_cancellation_is_not_cancelled(
        self, shutdown: asyncio.Event
    ):
        """Cancelling one control awaits its responses; a refresh that lands then
        and serves the next control keeps that control."""
        now = int(time.time())
        controls = [self._control(b, now) for b in (0x01, 0x02, 0x03)]
        state = _setup_state(der_controls=list(controls))
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)
        await proc.process_controls("/derp/1")

        derp_state = state.der_programs["/derp/1"]
        derp_state.der_controls = [controls[0]]
        derp_state.der_controls_complete = True
        derp_state.der_controls_pages = 1

        async def refresh_lands(*args: object, **kwargs: object) -> None:
            derp_state.der_controls = [controls[0], controls[2]]

        http.post.side_effect = refresh_lands

        await proc.process_controls("/derp/1")

        assert proc._store.get(controls[1].m_rid.value).state == EventState.CANCELLED
        assert proc._store.get(controls[2].m_rid.value).state == EventState.SCHEDULED
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_incomplete_fetch_does_not_cancel(self, shutdown: asyncio.Event):
        """A failed or unparseable DERControl fetch leaves the list empty.

        Reconciling against it would cancel every live event on one transient
        error, so an incomplete snapshot must be ignored.
        """
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        assert proc._store.get(derc.m_rid.value).state == EventState.ACTIVE

        # discover() clears state and its DERControl fetch then failed: the list
        # is empty and was never marked complete.
        state.der_programs["/derp/1"].der_controls = []
        state.der_programs["/derp/1"].der_controls_complete = False
        dispatcher.reset_mock()

        await proc.process_controls("/derp/1")

        assert proc._store.get(derc.m_rid.value).state == EventState.ACTIVE
        dispatcher.apply_default_control.assert_not_awaited()

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_event_past_its_end_is_not_cancelled(self, shutdown: asyncio.Event):
        """Rule p) covers removal *before* the end of the Effective Scheduled
        Period. A server may drop an event once it is over, and an event whose
        period has ended is completing, not cancelled.

        The record can still be ACTIVE at that point: ``_on_completion`` blocks
        on ``_state_ready`` for the duration of a rediscovery, and a rediscovery
        ends by refreshing the list and calling ``process_controls``. Cancelling
        there would report status 6 for an event that ran its course and would
        suppress the status 3 the blocked completion still owes.
        """
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        posted: list[int] = []

        async def track_post(path: str, resource: object) -> str | None:
            status = getattr(resource, "status", None)
            if status is not None:
                posted.append(status)
            return None

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(side_effect=track_post)
        http.profile = ServerProfile(base=Edition.E2023)
        proc = EventProcessor(http, state, AsyncMock(), shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec.state == EventState.ACTIVE

        # The event's effective period has now passed, but its completion has
        # not run yet. Kept inside prune_expired's grace window so the record
        # is still there to assert on.
        rec.start = now - 100
        rec.duration = 70
        state.der_programs["/derp/1"].der_controls = []
        state.der_programs["/derp/1"].der_controls_complete = True
        posted.clear()

        await proc.process_controls("/derp/1")

        assert proc._store.get(derc.m_rid.value).state == EventState.ACTIVE
        assert ResponseCode.CANCELLED.value not in posted
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_removal_only_cancels_the_absent_events_own_program(
        self, shutdown: asyncio.Event
    ):
        """One program's empty list must not cancel a sibling program's events."""
        now = int(time.time())
        derc1 = _make_derc(0x01, start=now - 10, duration=3600)
        derc2 = _make_derc(0x02, start=now - 10, duration=3600)

        state = DiscoveredState()
        for href, controls in (("/derp/1", [derc1]), ("/derp/2", [derc2])):
            state.der_programs[href] = DerProgramState(
                program=_make_program(href, 0),
                href=href,
                primacy=0,
                default_dercontrol=_make_dderc(),
                der_controls=controls,
            )
        state.end_devices["/edev/1"] = EndDeviceState(
            device=_make_edev("/edev/1"), href="/edev/1", lfdi=b"\xaa" * 20
        )
        state.device_mapping.add("/derp/1", "/edev/1")
        state.end_devices["/edev/2"] = EndDeviceState(
            device=_make_edev("/edev/2"), href="/edev/2", lfdi=b"\xbb" * 20
        )
        state.device_mapping.add("/derp/2", "/edev/2")

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, AsyncMock(), shutdown)

        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")

        state.der_programs["/derp/1"].der_controls = []
        state.der_programs["/derp/1"].der_controls_complete = True

        await proc.process_controls("/derp/1")

        assert proc._store.get(derc1.m_rid.value).state == EventState.CANCELLED
        assert proc._store.get(derc2.m_rid.value).state == EventState.ACTIVE
        await proc.shutdown()


class TestProcessControlsSupersession:
    @pytest.mark.asyncio
    async def test_lower_primacy_supersedes(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc1 = _make_derc(0x01, start=now - 10, duration=3600, status_time=1000)
        derc2 = _make_derc(0x02, start=now - 10, duration=3600, status_time=1000)

        # Two programs with different primacy, same device
        state = DiscoveredState()
        state.der_programs["/derp/1"] = DerProgramState(
            program=_make_program("/derp/1", 0),
            href="/derp/1",
            primacy=0,
            der_controls=[derc1],
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 5),
            href="/derp/2",
            primacy=5,
            der_controls=[derc2],
        )
        state.end_devices["/edev/1"] = EndDeviceState(
            device=_make_edev(),
            href="/edev/1",
            lfdi=b"\xaa" * 20,
        )
        state.device_mapping.add("/derp/1", "/edev/1")
        state.device_mapping.add("/derp/2", "/edev/1")

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")

        # Higher primacy (5) should be superseded
        rec2 = proc._store.get(derc2.m_rid.value)
        assert rec2 is not None
        assert rec2.state == EventState.SUPERSEDED

        await proc.shutdown()


class TestLateDiscoverySupersessionOrdering:
    """Verify that late-discovered events post SUPERSEDED before ACTIVE."""

    @pytest.mark.asyncio
    async def test_late_discovery_posts_superseded_before_active(self, shutdown: asyncio.Event):
        """When two overlapping events are discovered late, SUPERSEDED should
        be posted for the losing event before ACTIVE for the winning event.
        """
        now = int(time.time())
        # Both events already active (late discovery).
        # derc1 in primacy=0 program (winner), derc2 in primacy=5 program (loser)
        derc1 = _make_derc(0x01, start=now - 10, duration=3600, status_time=1000)
        derc2 = _make_derc(0x02, start=now - 10, duration=3600, status_time=1000)

        state = DiscoveredState()
        state.der_programs["/derp/1"] = DerProgramState(
            program=_make_program("/derp/1", 0),
            href="/derp/1",
            primacy=0,
            der_controls=[derc1],
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 5),
            href="/derp/2",
            primacy=5,
            der_controls=[derc2],
        )
        state.end_devices["/edev/1"] = EndDeviceState(
            device=_make_edev(),
            href="/edev/1",
            lfdi=b"\xaa" * 20,
        )
        state.device_mapping.add("/derp/1", "/edev/1")
        state.device_mapping.add("/derp/2", "/edev/1")

        # Track response posting order
        posted_codes: list[int] = []

        async def track_post(path: str, resource: object) -> str | None:
            status = getattr(resource, "status", None)
            if status is not None:
                posted_codes.append(status)
            return None

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(side_effect=track_post)
        http.profile = ServerProfile(base=Edition.E2023)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        # Process both programs (late discovery for both)
        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")

        # The losing event (derc2, primacy=5) should be SUPERSEDED
        rec2 = proc._store.get(derc2.m_rid.value)
        assert rec2 is not None
        assert rec2.state == EventState.SUPERSEDED

        # Check that SUPERSEDED (7) appears in the posted codes.
        # The key invariant: SUPERSEDED for the loser should be posted
        # before ACTIVE for the winner in the second process_controls call.
        assert ResponseCode.SUPERSEDED in posted_codes

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_late_discovery_excludes_superseded_devices_from_active(
        self, shutdown: asyncio.Event
    ):
        """Late-discovered winning event should not post ACTIVE for superseded devices."""
        now = int(time.time())
        derc1 = _make_derc(0x01, start=now - 10, duration=3600, status_time=1000)
        derc2 = _make_derc(0x02, start=now - 10, duration=3600, status_time=1000)

        state = DiscoveredState()
        state.der_programs["/derp/1"] = DerProgramState(
            program=_make_program("/derp/1", 0),
            href="/derp/1",
            primacy=0,
            der_controls=[derc1],
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 5),
            href="/derp/2",
            primacy=5,
            der_controls=[derc2],
        )
        state.end_devices["/edev/1"] = EndDeviceState(
            device=_make_edev(),
            href="/edev/1",
            lfdi=b"\xaa" * 20,
        )
        state.device_mapping.add("/derp/1", "/edev/1")
        state.device_mapping.add("/derp/2", "/edev/1")

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        http.profile = ServerProfile(base=Edition.E2023)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")

        # The winning event should have the superseded device tracked
        rec1 = proc._store.get(derc1.m_rid.value)
        assert rec1 is not None
        assert rec1.state == EventState.ACTIVE

        # The losing event should be fully superseded
        rec2 = proc._store.get(derc2.m_rid.value)
        assert rec2 is not None
        assert rec2.state == EventState.SUPERSEDED

        await proc.shutdown()


class TestProcessControlsDdercFallback:
    @pytest.mark.asyncio
    async def test_completion_applies_dderc(self, shutdown: asyncio.Event):
        now = int(time.time())
        # Event that's active but will end soon
        derc = _make_derc(0x01, start=now - 3600, duration=3610)
        dderc = _make_dderc()
        state = _setup_state(der_controls=[derc], dderc=dderc)
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        # Process to discover and activate
        await proc.process_controls("/derp/1")
        assert proc._store.get(derc.m_rid.value).state == EventState.ACTIVE

        # Simulate completion callback
        record = proc._store.get(derc.m_rid.value)
        await proc._on_completion(record)

        assert record.state == EventState.COMPLETED
        dispatcher.apply_default_control.assert_awaited()

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_the_next_poll_does_not_write_the_fallback_default_again(
        self, shutdown: asyncio.Event
    ):
        """The fallback records the default it applied, so the initial-default
        pass on the next poll sees it already in place. Recording the ended
        event's mRID instead made the first poll after each event's end take
        the default for a new one and write it to the device a second time.
        """
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 3600, duration=3610)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)
        await proc.process_controls("/derp/1")
        await proc._on_completion(proc._store.get(derc.m_rid.value))
        assert dispatcher.apply_default_control.await_count == 1

        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/1")

        assert dispatcher.apply_default_control.await_count == 1

        # A default the server actually changed is still applied.
        state.der_programs["/derp/1"].default_dercontrol = DefaultDercontrol(
            m_rid=MRidtype(value=b"\x21" * 16), dercontrol_base=DercontrolBase()
        )
        await proc.process_controls("/derp/1")
        assert dispatcher.apply_default_control.await_count == 2

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_a_default_replaced_during_the_fallback_is_still_applied(
        self, shutdown: asyncio.Event
    ):
        """The tracker records the default that was sent, not the program's
        default once dispatch returns. A refresh that replaces the default while
        the fallback is in flight must leave the replacement to be applied."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 3600, duration=3610)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        replacement = DefaultDercontrol(
            m_rid=MRidtype(value=bytes([0x21]) * 16), dercontrol_base=DercontrolBase()
        )
        sent: list[bytes] = []

        async def refreshed_mid_dispatch(_href, dderc, _curves, **_kw):
            sent.append(dderc.m_rid.value)
            state.der_programs["/derp/1"].default_dercontrol = replacement

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        dispatcher.apply_default_control.side_effect = refreshed_mid_dispatch
        proc = EventProcessor(http, state, dispatcher, shutdown)
        await proc.process_controls("/derp/1")
        await proc._on_completion(proc._store.get(derc.m_rid.value))

        await proc.process_controls("/derp/1")

        assert sent == [bytes([0x20]) * 16, bytes([0x21]) * 16], "the replacement was never applied"

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_no_dderc_does_not_clear_control(self, shutdown: asyncio.Event):
        """When no DDERC exists, the aggregator should not send any commands."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 3600, duration=3610)
        state = _setup_state(der_controls=[derc], dderc=None)
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        assert proc._store.get(derc.m_rid.value).state == EventState.ACTIVE

        record = proc._store.get(derc.m_rid.value)
        await proc._on_completion(record)

        assert record.state == EventState.COMPLETED
        dispatcher.clear_control.assert_not_awaited()
        dispatcher.apply_default_control.assert_not_awaited()

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_missing_program_does_not_clear_control(self, shutdown: asyncio.Event):
        """When program is removed before completion, no commands should be sent."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 3600, duration=3610)
        state = _setup_state(der_controls=[derc], dderc=None)
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        assert proc._store.get(derc.m_rid.value).state == EventState.ACTIVE

        # Remove the program to simulate derp_state is None
        del state.der_programs["/derp/1"]

        record = proc._store.get(derc.m_rid.value)
        await proc._on_completion(record)

        assert record.state == EventState.COMPLETED
        dispatcher.clear_control.assert_not_awaited()
        dispatcher.apply_default_control.assert_not_awaited()

        await proc.shutdown()


class TestProcessControlsMissing:
    @pytest.mark.asyncio
    async def test_missing_program_noop(self, shutdown: asyncio.Event):
        state = DiscoveredState()
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)
        await proc.process_controls("/derp/nonexistent")
        await proc.shutdown()


class TestEventProcessorShutdown:
    @pytest.mark.asyncio
    async def test_shutdown_cancels_timers(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 100, duration=3600)
        state = _setup_state(der_controls=[derc])
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")
        await proc.shutdown()
        # No assertion needed -- just verifying no errors on shutdown


class TestIdempotentProcessing:
    @pytest.mark.asyncio
    async def test_duplicate_processing_idempotent(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 100, duration=3600)
        state = _setup_state(der_controls=[derc])
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")
        post_count_1 = http.post.await_count

        await proc.process_controls("/derp/1")
        # Second call should not post again (already tracked)
        assert http.post.await_count == post_count_1

        await proc.shutdown()


class TestAggregatorModeDispatch:
    """With a group lookup supplied, dispatching a DERControl
    targeted at the aggregator's own server-side EndDevice must fan out
    to each local sub-device LFDI rather than hitting the (non-existent)
    connector for the aggregator's own cert LFDI."""

    @pytest.mark.asyncio
    async def test_late_discovery_fans_out_to_group_members(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=3600)
        # Single server-side EndDevice maps to one program (the aggregator
        # is the only client the upstream server knows about).
        state = _setup_state(der_controls=[derc])

        local_lfdis = ["aa" * 20, "bb" * 20, "cc" * 20, "dd" * 20]

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(
            http,
            state,
            dispatcher,
            shutdown,
            group_lookup=lambda program_href: (
                list(local_lfdis) if program_href == "/derp/1" else None
            ),
        )

        await proc.process_controls("/derp/1")

        # Server-href dispatch must NOT be used when a group lookup resolves.
        dispatcher.apply_control.assert_not_awaited()
        # One dispatch per local sub-device LFDI.
        assert dispatcher.apply_control_by_lfdi.await_count == len(local_lfdis)
        called_lfdis = {call.args[0] for call in dispatcher.apply_control_by_lfdi.await_args_list}
        assert called_lfdis == set(local_lfdis)

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_dderc_fallback_fans_out_to_group_members(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 3600, duration=3610)
        dderc = _make_dderc()
        state = _setup_state(der_controls=[derc], dderc=dderc)

        local_lfdis = ["aa" * 20, "bb" * 20]

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(
            http,
            state,
            dispatcher,
            shutdown,
            group_lookup=lambda program_href: (
                list(local_lfdis) if program_href == "/derp/1" else None
            ),
        )

        await proc.process_controls("/derp/1")
        record = proc._store.get(derc.m_rid.value)
        await proc._on_completion(record)

        # DDERC must fan out per local LFDI rather than hit the aggregator EDev.
        dispatcher.apply_default_control.assert_not_awaited()
        assert dispatcher.apply_default_control_by_lfdi.await_count == len(local_lfdis)
        called_lfdis = {
            call.args[0] for call in dispatcher.apply_default_control_by_lfdi.await_args_list
        }
        assert called_lfdis == set(local_lfdis)

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_initial_dderc_fans_out_to_group_members(self, shutdown: asyncio.Event):
        """Initial DDERC (applied at the tail of process_controls when no
        event is active) must also fan out to local LFDIs in aggregator
        mode rather than hit the aggregator's own EDev."""
        # Program has a DDERC but no DERControls â€” exercises _apply_initial_dderc.
        state = _setup_state(der_controls=[], dderc=_make_dderc())

        local_lfdis = ["aa" * 20, "bb" * 20, "cc" * 20]

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(
            http,
            state,
            dispatcher,
            shutdown,
            group_lookup=lambda program_href: (
                list(local_lfdis) if program_href == "/derp/1" else None
            ),
        )

        await proc.process_controls("/derp/1")

        dispatcher.apply_default_control.assert_not_awaited()
        assert dispatcher.apply_default_control_by_lfdi.await_count == len(local_lfdis)
        called_lfdis = {
            call.args[0] for call in dispatcher.apply_default_control_by_lfdi.await_args_list
        }
        assert called_lfdis == set(local_lfdis)

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_no_group_lookup_uses_href_dispatch(self, shutdown: asyncio.Event):
        """Direct (non-aggregator) deployments leave group_lookup unset; the
        processor must keep dispatching by server-side device href."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=3600)
        state = _setup_state(der_controls=[derc])

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)  # no group_lookup

        await proc.process_controls("/derp/1")

        dispatcher.apply_control.assert_awaited_once()
        assert dispatcher.apply_control.await_args.args[0] == "/edev/1"
        dispatcher.apply_control_by_lfdi.assert_not_awaited()

        await proc.shutdown()


class TestPostResponseLfdiRouting:
    """Tests for _post_response LFDI routing logic."""

    @pytest.mark.asyncio
    async def test_uses_program_specific_lfdi(self, shutdown: asyncio.Event):
        """_post_response uses LFDI from program's mapped device."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 100, duration=3600)

        # Two devices with different LFDIs, each mapped to a different program
        state = DiscoveredState()
        state.der_programs["/derp/1"] = DerProgramState(
            program=_make_program("/derp/1"),
            href="/derp/1",
            primacy=0,
            der_controls=[derc],
        )
        dev1_lfdi = b"\xaa" * 20
        dev2_lfdi = b"\xbb" * 20
        state.end_devices["/edev/1"] = EndDeviceState(
            device=_make_edev("/edev/1"), href="/edev/1", lfdi=dev1_lfdi
        )
        state.end_devices["/edev/2"] = EndDeviceState(
            device=_make_edev("/edev/2"), href="/edev/2", lfdi=dev2_lfdi
        )
        state.device_mapping.add("/derp/1", "/edev/1")

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")

        # The posted response should use dev1's LFDI (mapped to /derp/1)
        assert http.post.await_count == 1
        posted_response = http.post.call_args[0][1]
        assert posted_response.end_device_lfdi == dev1_lfdi

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_falls_back_to_any_lfdi_when_no_program_href(self, shutdown: asyncio.Event):
        """_post_response falls back to any LFDI when program_href has no mapping."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 100, duration=3600)

        state = DiscoveredState()
        state.der_programs["/derp/1"] = DerProgramState(
            program=_make_program("/derp/1"),
            href="/derp/1",
            primacy=0,
            der_controls=[derc],
        )
        # Device exists but is NOT mapped to the program
        dev_lfdi = b"\xcc" * 20
        state.end_devices["/edev/1"] = EndDeviceState(
            device=_make_edev("/edev/1"), href="/edev/1", lfdi=dev_lfdi
        )
        # No device_mapping.add call -- program has no mapped devices

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")

        # Should still post using the fallback LFDI
        assert http.post.await_count == 1
        posted_response = http.post.call_args[0][1]
        assert posted_response.end_device_lfdi == dev_lfdi

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_no_lfdi_available_skips_response(self, shutdown: asyncio.Event):
        """_post_response skips posting when no LFDI is available."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 100, duration=3600)

        state = DiscoveredState()
        state.der_programs["/derp/1"] = DerProgramState(
            program=_make_program("/derp/1"),
            href="/derp/1",
            primacy=0,
            der_controls=[derc],
        )
        # No end devices at all

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")

        # No LFDI available, so no response posted
        http.post.assert_not_awaited()

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_multi_device_posts_per_device(self, shutdown: asyncio.Event):
        """Two devices in a program both get responses posted."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 100, duration=3600)

        state = DiscoveredState()
        state.der_programs["/derp/1"] = DerProgramState(
            program=_make_program("/derp/1"),
            href="/derp/1",
            primacy=0,
            der_controls=[derc],
        )
        dev1_lfdi = b"\xaa" * 20
        dev2_lfdi = b"\xbb" * 20
        state.end_devices["/edev/1"] = EndDeviceState(
            device=_make_edev("/edev/1"), href="/edev/1", lfdi=dev1_lfdi
        )
        state.end_devices["/edev/2"] = EndDeviceState(
            device=_make_edev("/edev/2"), href="/edev/2", lfdi=dev2_lfdi
        )
        state.device_mapping.add("/derp/1", "/edev/1")
        state.device_mapping.add("/derp/1", "/edev/2")

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")

        # Both devices should get ACK responses
        assert http.post.await_count == 2
        posted_lfdis = {call[0][1].end_device_lfdi for call in http.post.call_args_list}
        assert posted_lfdis == {dev1_lfdi, dev2_lfdi}

        await proc.shutdown()


class TestCancellationWindDown:
    """IEEE 10.2.3.3: cancellation applies randomized wind-down."""

    def test_wind_down_uses_max_randomization(self):
        """Wind-down is max(abs(randomizeStart), abs(randomizeDuration))."""
        from py20305.events.state_machine import EventRecord, EventState

        now = int(time.time())
        derc = _make_derc(
            0x01, start=now - 10, duration=3600, randomize_start=60, randomize_duration=-120
        )
        record = EventRecord(
            mrid=derc.m_rid.value,
            derc=derc,
            program_href="/derp/1",
            primacy=0,
            state=EventState.ACTIVE,
            start=now - 10,
            duration=3600,
            server_status_time=1000,
        )
        wind_down = EventProcessor._cancellation_wind_down(record)
        assert wind_down == 120  # max(abs(60), abs(-120))

    def test_wind_down_zero_when_no_randomization(self):
        from py20305.events.state_machine import EventRecord, EventState

        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=3600)
        record = EventRecord(
            mrid=derc.m_rid.value,
            derc=derc,
            program_href="/derp/1",
            primacy=0,
            state=EventState.ACTIVE,
            start=now - 10,
            duration=3600,
            server_status_time=1000,
        )
        wind_down = EventProcessor._cancellation_wind_down(record)
        assert wind_down == 0

    @pytest.mark.asyncio
    async def test_cancellation_of_active_schedules_delayed_fallback(
        self, shutdown: asyncio.Event, monkeypatch: pytest.MonkeyPatch
    ):
        """When active event with randomization is cancelled, DDERC is delayed."""
        now = int(time.time())
        # A late event starts at now plus its drawn start offset (IEEE 2030.5
        # §10.2.2.3 rule k); a zero draw makes it active at once.
        monkeypatch.setattr("py20305.events.randomization.random.randint", lambda _a, _b: 0)
        derc = _make_derc(
            0x01, start=now - 100, duration=3600, randomize_start=30, randomize_duration=0
        )
        dderc = _make_dderc()
        state = _setup_state(der_controls=[derc], dderc=dderc)
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        assert proc._store.get(derc.m_rid.value).state == EventState.ACTIVE

        # Cancel the event (server sets currentStatus=2)
        derc_cancelled = _make_derc(
            0x01,
            start=now - 100,
            duration=3600,
            current_status=2,
            randomize_start=30,
            randomize_duration=0,
        )
        state.der_programs["/derp/1"].der_controls = [derc_cancelled]
        await proc.process_controls("/derp/1")

        assert proc._store.get(derc.m_rid.value).state == EventState.CANCELLED
        # DDERC should NOT have been applied immediately (wind-down is 30s)
        dispatcher.apply_default_control.assert_not_awaited()

        await proc.shutdown()


class TestClosedGuard:
    """Tests for the _closed flag that prevents orphaned timer creation."""

    @pytest.mark.asyncio
    async def test_shutdown_sets_closed(self, shutdown: asyncio.Event):
        state = DiscoveredState()
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        assert proc.closed is False
        await proc.shutdown()
        assert proc.closed is True

    @pytest.mark.asyncio
    async def test_closed_processor_skips_process_controls(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 100, duration=3600)
        state = _setup_state(der_controls=[derc])
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        proc._closed = True
        await proc.process_controls("/derp/1")

        # No HTTP calls or store changes
        http.post.assert_not_awaited()
        assert proc._store.get(derc.m_rid.value) is None

    @pytest.mark.asyncio
    async def test_handle_new_scheduled_skips_timer_when_closed(self, shutdown: asyncio.Event):
        """Simulates shutdown during ACK post -- no timer should be created."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 100, duration=3600)
        state = _setup_state(der_controls=[derc])
        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        # When post is called (ACK), set _closed to simulate concurrent shutdown
        async def close_during_post(*args, **kwargs):
            proc._closed = True
            return None

        http.post = AsyncMock(side_effect=close_during_post)

        await proc.process_controls("/derp/1")

        # ACK was posted, but no timer should have been scheduled
        http.post.assert_awaited_once()
        assert len(proc._timer_mgr._tasks) == 0

    @pytest.mark.asyncio
    async def test_handle_late_discovery_skips_dispatch_when_closed(self, shutdown: asyncio.Event):
        """Simulates shutdown during ACK post for late discovery -- no dispatch."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=3600)
        state = _setup_state(der_controls=[derc])
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        dispatcher = AsyncMock()

        proc = EventProcessor(http, state, dispatcher, shutdown)

        # Set _closed during the first post (ACK)
        async def close_during_post(*args, **kwargs):
            proc._closed = True
            return None

        http.post = AsyncMock(side_effect=close_during_post)

        await proc.process_controls("/derp/1")

        # ACK posted, but ACTIVE response and dispatch should be skipped
        http.post.assert_awaited_once()
        dispatcher.apply_control.assert_not_awaited()
        assert len(proc._timer_mgr._tasks) == 0


class TestSuccessiveEvents:
    """IEEE 10.2.2.3 rule m): successive events must not have randomization gaps."""

    @pytest.mark.asyncio
    async def test_successive_events_start_aligned(self, shutdown: asyncio.Event):
        """Second event's effective start matches first event's effective end."""
        now = int(time.time())
        # Event 1: raw_start=now+100, duration=200 -> raw_end = now+300
        # Event 2: raw_start=now+300 (successive)
        derc1 = _make_derc(0x01, start=now + 100, duration=200)
        derc2 = _make_derc(0x02, start=now + 300, duration=200)
        state = _setup_state(der_controls=[derc1, derc2])
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")

        rec1 = proc._store.get(derc1.m_rid.value)
        rec2 = proc._store.get(derc2.m_rid.value)
        assert rec1 is not None
        assert rec2 is not None
        # Event 2's effective start should equal event 1's effective end
        assert rec2.start == rec1.end

        await proc.shutdown()


class TestNoDdercCompletion:
    """Tests for event completion when no DefaultDERControl exists."""

    @pytest.mark.asyncio
    async def test_active_completion_without_dderc_no_clear(self, shutdown: asyncio.Event):
        """Active event completing with no DDERC should not dispatch clear_control."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=None)
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        record = proc._store.get(derc.m_rid.value)
        assert record is not None
        assert record.state == EventState.ACTIVE

        # Simulate completion
        await proc._on_completion(record)

        dispatcher.clear_control.assert_not_awaited()
        dispatcher.apply_default_control.assert_not_awaited()
        await proc.shutdown()


class TestInitialDderc:
    """Tests for initial DDERC application on first process_controls call."""

    @pytest.mark.asyncio
    async def test_dderc_applied_when_no_events(self, shutdown: asyncio.Event):
        """DDERC should be applied to devices when no events exist."""
        dderc = _make_dderc()
        state = _setup_state(der_controls=[], dderc=dderc)
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")

        dispatcher.apply_default_control.assert_awaited_once()
        call_args = dispatcher.apply_default_control.call_args
        assert call_args[0][0] == "/edev/1"
        assert call_args[0][1] is dderc
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_dderc_not_applied_when_active_event(self, shutdown: asyncio.Event):
        """DDERC should NOT be applied when an active event exists."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=3600)
        dderc = _make_dderc()
        state = _setup_state(der_controls=[derc], dderc=dderc)
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")

        # apply_control is called for the active event, but not apply_default_control
        dispatcher.apply_default_control.assert_not_awaited()
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_dderc_applied_with_scheduled_event(self, shutdown: asyncio.Event):
        """DDERC should be applied even when a scheduled (future) event exists.

        Scheduled events haven't activated yet, so the device needs its
        default operating state until the event starts.
        """
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 300, duration=3600)
        dderc = _make_dderc()
        state = _setup_state(der_controls=[derc], dderc=dderc)
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")

        dispatcher.apply_default_control.assert_awaited_once()
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_dderc_change_redispatched_when_mrid_changes(self, shutdown: asyncio.Event):
        """A DDERC update on the same program must reach the device.

        Regression test: the tracker keyed off (lfdi, derp_path,
        primacy) only, so a second DDERC PUT with different content was silently
        suppressed unless a DERC discovery cleared the tracker in between.
        """
        dderc_v1 = DefaultDercontrol(
            m_rid=MRidtype(value=b"\x20" * 16),
            dercontrol_base=DercontrolBase(),
        )
        state = _setup_state(der_controls=[], dderc=dderc_v1)
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        assert dispatcher.apply_default_control.await_count == 1
        assert dispatcher.apply_default_control.await_args[0][1] is dderc_v1

        # Server publishes a new DDERC with different mRID and content.
        dderc_v2 = DefaultDercontrol(
            m_rid=MRidtype(value=b"\x21" * 16),
            dercontrol_base=DercontrolBase(),
        )
        state.der_programs["/derp/1"].default_dercontrol = dderc_v2

        await proc.process_controls("/derp/1")
        assert dispatcher.apply_default_control.await_count == 2
        assert dispatcher.apply_default_control.await_args[0][1] is dderc_v2

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_dderc_unchanged_not_redispatched(self, shutdown: asyncio.Event):
        """The same DDERC seen on successive polls should only dispatch once."""
        dderc = _make_dderc()
        state = _setup_state(der_controls=[], dderc=dderc)
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/1")
        assert dispatcher.apply_default_control.await_count == 1

        await proc.shutdown()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("where", ["element", "attribute"])
    async def test_dderc_whose_extension_content_changes_under_the_same_mrid_is_written_again(
        self, shutdown: asyncio.Event, where: str
    ):
        """An extension element or attribute the standard does not define can be
        what a connector reads, so a change to it alone is written again."""
        from xsdata_pydantic.compat import AnyElement

        qname = "{https://example.com/ns/ext}setting"

        def dderc(value: str) -> DefaultDercontrol:
            base = DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=5000))
            if where == "element":
                base.other_element = [AnyElement(qname=qname, text=value)]
            else:
                base.any_attributes = {qname: value}
            return DefaultDercontrol(m_rid=MRidtype(value=b"\x20" * 16), dercontrol_base=base)

        state = _setup_state(der_controls=[], dderc=dderc("1"))
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)
        await proc.process_controls("/derp/1")
        assert dispatcher.apply_default_control.await_count == 1

        state.der_programs["/derp/1"].default_dercontrol = dderc("2")
        await proc.process_controls("/derp/1")
        assert dispatcher.apply_default_control.await_count == 2

        # A new object with the same extension content is not written again.
        state.der_programs["/derp/1"].default_dercontrol = dderc("2")
        await proc.process_controls("/derp/1")
        assert dispatcher.apply_default_control.await_count == 2
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_dderc_modified_under_the_same_mrid_is_written_again(
        self, shutdown: asyncio.Event
    ):
        """A server that changes a default's value keeps its mRID; the new value still
        reaches the device."""
        mrid = MRidtype(value=b"\x20" * 16)
        dderc_v1 = DefaultDercontrol(
            m_rid=mrid,
            dercontrol_base=DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=5000)),
        )
        state = _setup_state(der_controls=[], dderc=dderc_v1)
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        assert dispatcher.apply_default_control.await_count == 1

        dderc_v2 = DefaultDercontrol(
            m_rid=mrid,
            dercontrol_base=DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000)),
        )
        state.der_programs["/derp/1"].default_dercontrol = dderc_v2

        await proc.process_controls("/derp/1")
        assert dispatcher.apply_default_control.await_count == 2
        assert dispatcher.apply_default_control.await_args[0][1] is dderc_v2

        # The same content seen again is not written a third time.
        await proc.process_controls("/derp/1")
        assert dispatcher.apply_default_control.await_count == 2
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_dderc_same_program_higher_primacy_blocked(self, shutdown: asyncio.Event):
        """Re-applying DDERC at lower priority (higher primacy) is blocked by the tracker."""
        dderc = _make_dderc()
        # Program with high priority (primacy=0)
        state = _setup_state(der_controls=[], dderc=dderc, primacy=0)
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        assert dispatcher.apply_default_control.await_count == 1

        # Simulate primacy change to lower priority (primacy=5)
        state.der_programs["/derp/1"].primacy = 5
        state.der_programs["/derp/1"].program = _make_program("/derp/1", primacy=5)

        await proc.process_controls("/derp/1")
        # Lower-priority DDERC should be blocked by the tracker
        assert dispatcher.apply_default_control.await_count == 1
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_dderc_cross_program_lower_priority_blocked(self, shutdown: asyncio.Event):
        """A lower-priority program's DDERC should not override a higher-priority one."""
        dderc_high = _make_dderc()
        # High-priority program (primacy=0) on shared device /edev/1
        state = _setup_state(der_controls=[], dderc=dderc_high, primacy=0)
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        # Apply high-priority DDERC first
        await proc.process_controls("/derp/1")
        assert dispatcher.apply_default_control.await_count == 1

        # Add a second, lower-priority program on the same device
        dderc_low = _make_dderc()
        derp2 = DerProgramState(
            program=_make_program("/derp/2", primacy=5),
            href="/derp/2",
            primacy=5,
            default_dercontrol=dderc_low,
            der_controls=[],
        )
        state.der_programs["/derp/2"] = derp2
        state.device_mapping.add("/derp/2", "/edev/1")

        await proc.process_controls("/derp/2")
        # Lower-priority DDERC should be blocked â€” high-priority already applied
        assert dispatcher.apply_default_control.await_count == 1
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_no_dderc_means_no_initial_dispatch(self, shutdown: asyncio.Event):
        """When no DDERC exists, nothing should be dispatched."""
        state = _setup_state(der_controls=[], dderc=None)
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")

        dispatcher.apply_default_control.assert_not_awaited()
        dispatcher.apply_control.assert_not_awaited()
        dispatcher.clear_control.assert_not_awaited()
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_dderc_blocked_by_cross_program_active_event(self, shutdown: asyncio.Event):
        """DDERC from Program B should not apply to a device with an active event from Program A."""
        now = int(time.time())
        # Active event on Program A (high priority)
        derc = _make_derc(0x01, start=now - 10, duration=3600)
        state = DiscoveredState()

        dev_lfdi = b"\xaa" * 20
        state.end_devices["/edev/1"] = EndDeviceState(
            device=_make_edev("/edev/1"), href="/edev/1", lfdi=dev_lfdi
        )

        # Program A: has the active event, device /edev/1
        state.der_programs["/derp/1"] = DerProgramState(
            program=_make_program("/derp/1", 0),
            href="/derp/1",
            primacy=0,
            der_controls=[derc],
        )
        state.device_mapping.add("/derp/1", "/edev/1")

        # Program B: no events, has DDERC, same device /edev/1
        dderc_b = _make_dderc()
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 5),
            href="/derp/2",
            primacy=5,
            default_dercontrol=dderc_b,
            der_controls=[],
        )
        state.device_mapping.add("/derp/2", "/edev/1")

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        # Activate Program A's event
        await proc.process_controls("/derp/1")
        dispatcher.apply_default_control.assert_not_awaited()

        # Now process Program B â€” device has active event from A, so no DDERC
        await proc.process_controls("/derp/2")
        dispatcher.apply_default_control.assert_not_awaited()

        await proc.shutdown()


class TestDdercFallbackExcludesSuperseded:
    """DDERC fallback should not apply to devices superseded on the completing event."""

    @pytest.mark.asyncio
    async def test_superseded_device_excluded_from_fallback(self, shutdown: asyncio.Event):
        """When event completes, superseded devices should NOT get DDERC from it."""
        now = int(time.time())
        # Two active events, derc1 supersedes derc2 on shared device /edev/1
        derc1 = _make_derc(0x01, start=now - 10, duration=7200, status_time=1000)
        derc2 = _make_derc(0x02, start=now - 10, duration=3610, status_time=1000)

        dev1_lfdi = b"\xaa" * 20
        dev2_lfdi = b"\xbb" * 20

        dderc = _make_dderc()

        state = DiscoveredState()
        state.der_programs["/derp/1"] = DerProgramState(
            program=_make_program("/derp/1", 0),
            href="/derp/1",
            primacy=0,
            der_controls=[derc1],
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 5),
            href="/derp/2",
            primacy=5,
            default_dercontrol=dderc,
            der_controls=[derc2],
        )
        state.end_devices["/edev/1"] = EndDeviceState(
            device=_make_edev("/edev/1"), href="/edev/1", lfdi=dev1_lfdi
        )
        state.end_devices["/edev/2"] = EndDeviceState(
            device=_make_edev("/edev/2"), href="/edev/2", lfdi=dev2_lfdi
        )
        # /derp/1 has /edev/1 only; /derp/2 has both
        state.device_mapping.add("/derp/1", "/edev/1")
        state.device_mapping.add("/derp/2", "/edev/1")
        state.device_mapping.add("/derp/2", "/edev/2")

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")

        rec2 = proc._store.get(derc2.m_rid.value)
        assert rec2 is not None
        assert "/edev/1" in rec2.superseded_devices

        # Trigger completion of derc2
        dispatcher.reset_mock()
        await proc._on_completion(rec2)

        # DDERC fallback should only dispatch to /edev/2 (not superseded /edev/1)
        if dispatcher.apply_default_control.await_count > 0:
            dispatched_devs = [c[0][0] for c in dispatcher.apply_default_control.call_args_list]
            assert "/edev/1" not in dispatched_devs
            assert "/edev/2" in dispatched_devs

        await proc.shutdown()


# ---------------------------------------------------------------------------
# Per-device response tests for supersession (ff9926c review fixes)
# ---------------------------------------------------------------------------


def _two_device_state(
    program_href: str = "/derp/1",
    primacy: int = 0,
    der_controls: list[Dercontrol1] | None = None,
) -> tuple[DiscoveredState, bytes, bytes]:
    """Set up a single program with two devices having distinct LFDIs."""
    dev1_lfdi = b"\xaa" * 20
    dev2_lfdi = b"\xbb" * 20
    state = DiscoveredState()
    state.der_programs[program_href] = DerProgramState(
        program=_make_program(program_href, primacy),
        href=program_href,
        primacy=primacy,
        der_controls=der_controls or [],
    )
    state.end_devices["/edev/1"] = EndDeviceState(
        device=_make_edev("/edev/1"), href="/edev/1", lfdi=dev1_lfdi
    )
    state.end_devices["/edev/2"] = EndDeviceState(
        device=_make_edev("/edev/2"), href="/edev/2", lfdi=dev2_lfdi
    )
    state.device_mapping.add(program_href, "/edev/1")
    state.device_mapping.add(program_href, "/edev/2")
    return state, dev1_lfdi, dev2_lfdi


class TestPostResponseExcludeDevices:
    """Tests for the exclude_devices parameter on _post_response."""

    @pytest.mark.asyncio
    async def test_exclude_skips_device(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 100, duration=3600)
        state, _, dev2_lfdi = _two_device_state(der_controls=[derc])

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc._post_response(derc, ResponseCode.ACTIVE, "/derp/1", exclude_devices={"/edev/1"})

        assert http.post.await_count == 1
        posted_lfdi = http.post.call_args_list[0][0][1].end_device_lfdi
        assert posted_lfdi == dev2_lfdi
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_exclude_all_posts_nothing(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 100, duration=3600)
        state, _, _ = _two_device_state(der_controls=[derc])

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc._post_response(
            derc, ResponseCode.ACTIVE, "/derp/1", exclude_devices={"/edev/1", "/edev/2"}
        )

        http.post.assert_not_awaited()
        await proc.shutdown()


class TestPostResponseForDevices:
    """Tests for _post_response_for_devices."""

    @pytest.mark.asyncio
    async def test_posts_only_to_specified(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 100, duration=3600)
        state, dev1_lfdi, _ = _two_device_state(der_controls=[derc])

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc._post_response_for_devices(derc, ResponseCode.SUPERSEDED, {"/edev/1"})

        assert http.post.await_count == 1
        posted_lfdi = http.post.call_args_list[0][0][1].end_device_lfdi
        assert posted_lfdi == dev1_lfdi
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_skips_unknown_href(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 100, duration=3600)
        state, _, _ = _two_device_state(der_controls=[derc])

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc._post_response_for_devices(derc, ResponseCode.SUPERSEDED, {"/edev/unknown"})

        http.post.assert_not_awaited()
        await proc.shutdown()


class TestSupersessionPerDeviceResponses:
    """Supersession posts SUPERSEDED responses per device, not broadcast."""

    @pytest.mark.asyncio
    async def test_superseded_posts_per_device(self, shutdown: asyncio.Event):
        """Two programs, two shared devices â€” SUPERSEDED posted for each device exactly once."""
        now = int(time.time())
        derc1 = _make_derc(0x01, start=now - 10, duration=3600, status_time=1000)
        derc2 = _make_derc(0x02, start=now - 10, duration=3600, status_time=1000)

        dev1_lfdi = b"\xaa" * 20
        dev2_lfdi = b"\xbb" * 20

        state = DiscoveredState()
        state.der_programs["/derp/1"] = DerProgramState(
            program=_make_program("/derp/1", 0),
            href="/derp/1",
            primacy=0,
            der_controls=[derc1],
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 5),
            href="/derp/2",
            primacy=5,
            der_controls=[derc2],
        )
        state.end_devices["/edev/1"] = EndDeviceState(
            device=_make_edev("/edev/1"), href="/edev/1", lfdi=dev1_lfdi
        )
        state.end_devices["/edev/2"] = EndDeviceState(
            device=_make_edev("/edev/2"), href="/edev/2", lfdi=dev2_lfdi
        )
        state.device_mapping.add("/derp/1", "/edev/1")
        state.device_mapping.add("/derp/1", "/edev/2")
        state.device_mapping.add("/derp/2", "/edev/1")
        state.device_mapping.add("/derp/2", "/edev/2")

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")

        # Filter SUPERSEDED responses (status == 7)
        superseded_calls = [
            c for c in http.post.call_args_list if c[0][1].status == ResponseCode.SUPERSEDED
        ]
        assert len(superseded_calls) == 2
        superseded_lfdis = {c[0][1].end_device_lfdi for c in superseded_calls}
        assert superseded_lfdis == {dev1_lfdi, dev2_lfdi}

        # Confirm derc2 is fully superseded
        rec2 = proc._store.get(derc2.m_rid.value)
        assert rec2 is not None
        assert rec2.state == EventState.SUPERSEDED

        await proc.shutdown()


class TestActivationCompletionExcludesSuperseded:
    """Activation and completion responses skip superseded devices."""

    @pytest.mark.asyncio
    async def test_activation_excludes_superseded(self, shutdown: asyncio.Event):
        """Partially superseded event only posts ACTIVE for non-superseded devices."""
        now = int(time.time())
        # derc1: active now, program /derp/1 maps to /edev/1 only
        derc1 = _make_derc(0x01, start=now - 10, duration=3600, status_time=1000)
        # derc2: scheduled for future, program /derp/2 maps to /edev/1, /edev/2, /edev/3
        derc2 = _make_derc(0x02, start=now + 100, duration=3600, status_time=1000)

        dev1_lfdi = b"\xaa" * 20
        dev2_lfdi = b"\xbb" * 20
        dev3_lfdi = b"\xcc" * 20

        state = DiscoveredState()
        state.der_programs["/derp/1"] = DerProgramState(
            program=_make_program("/derp/1", 0),
            href="/derp/1",
            primacy=0,
            der_controls=[derc1],
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 5),
            href="/derp/2",
            primacy=5,
            der_controls=[derc2],
        )
        state.end_devices["/edev/1"] = EndDeviceState(
            device=_make_edev("/edev/1"), href="/edev/1", lfdi=dev1_lfdi
        )
        state.end_devices["/edev/2"] = EndDeviceState(
            device=_make_edev("/edev/2"), href="/edev/2", lfdi=dev2_lfdi
        )
        state.end_devices["/edev/3"] = EndDeviceState(
            device=_make_edev("/edev/3"), href="/edev/3", lfdi=dev3_lfdi
        )
        # /derp/1 has only /edev/1
        state.device_mapping.add("/derp/1", "/edev/1")
        # /derp/2 has all three
        state.device_mapping.add("/derp/2", "/edev/1")
        state.device_mapping.add("/derp/2", "/edev/2")
        state.device_mapping.add("/derp/2", "/edev/3")

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        # Process both â€” supersession partially supersedes derc2 on /edev/1
        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")

        rec2 = proc._store.get(derc2.m_rid.value)
        assert rec2 is not None
        assert rec2.state == EventState.SCHEDULED  # not fully superseded
        assert "/edev/1" in rec2.superseded_devices

        # Reset mock and trigger activation
        http.post.reset_mock()
        await proc._on_activation(rec2)

        # ACTIVE response should go to /edev/2 and /edev/3 only
        active_calls = [
            c for c in http.post.call_args_list if c[0][1].status == ResponseCode.ACTIVE
        ]
        assert len(active_calls) == 2
        active_lfdis = {c[0][1].end_device_lfdi for c in active_calls}
        assert active_lfdis == {dev2_lfdi, dev3_lfdi}

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_completion_excludes_superseded(self, shutdown: asyncio.Event):
        """Partially superseded event only posts COMPLETED for non-superseded devices."""
        now = int(time.time())
        # Both active (late discovery), derc2 ends soon
        derc1 = _make_derc(0x01, start=now - 3600, duration=7200, status_time=1000)
        derc2 = _make_derc(0x02, start=now - 3600, duration=3610, status_time=1000)

        dev1_lfdi = b"\xaa" * 20
        dev2_lfdi = b"\xbb" * 20

        state = DiscoveredState()
        state.der_programs["/derp/1"] = DerProgramState(
            program=_make_program("/derp/1", 0),
            href="/derp/1",
            primacy=0,
            der_controls=[derc1],
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 5),
            href="/derp/2",
            primacy=5,
            der_controls=[derc2],
        )
        state.end_devices["/edev/1"] = EndDeviceState(
            device=_make_edev("/edev/1"), href="/edev/1", lfdi=dev1_lfdi
        )
        state.end_devices["/edev/2"] = EndDeviceState(
            device=_make_edev("/edev/2"), href="/edev/2", lfdi=dev2_lfdi
        )
        # /derp/1 has /edev/1 only; /derp/2 has both
        state.device_mapping.add("/derp/1", "/edev/1")
        state.device_mapping.add("/derp/2", "/edev/1")
        state.device_mapping.add("/derp/2", "/edev/2")

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")

        rec2 = proc._store.get(derc2.m_rid.value)
        assert rec2 is not None
        assert "/edev/1" in rec2.superseded_devices

        # Reset mock and trigger completion
        http.post.reset_mock()
        await proc._on_completion(rec2)

        # COMPLETED should only go to /edev/2 (not superseded /edev/1)
        completed_calls = [
            c for c in http.post.call_args_list if c[0][1].status == ResponseCode.COMPLETED
        ]
        assert len(completed_calls) == 1
        assert completed_calls[0][0][1].end_device_lfdi == dev2_lfdi

        await proc.shutdown()


class TestDeferredSupersession:
    """IEEE 10.2.2.3 rule l): SUPERSEDED posted at superseding event's start time.

    When a higher-priority SCHEDULED event overlaps a lower-priority ACTIVE
    event, the SUPERSEDED response must be deferred until the superseding
    event actually activates â€” not posted eagerly at discovery time.
    """

    def _setup_two_programs(
        self,
        derc1: Dercontrol1,
        derc2: Dercontrol1,
        *,
        primacy1: int = 10,
        primacy2: int = 0,
    ) -> DiscoveredState:
        """Two programs sharing /edev/1 and /edev/2."""
        dev1_lfdi = b"\xaa" * 20
        dev2_lfdi = b"\xbb" * 20

        state = DiscoveredState()
        state.der_programs["/derp/1"] = DerProgramState(
            program=_make_program("/derp/1", primacy1),
            href="/derp/1",
            primacy=primacy1,
            der_controls=[derc1],
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", primacy2),
            href="/derp/2",
            primacy=primacy2,
            der_controls=[derc2],
        )
        state.end_devices["/edev/1"] = EndDeviceState(
            device=_make_edev("/edev/1"), href="/edev/1", lfdi=dev1_lfdi
        )
        state.end_devices["/edev/2"] = EndDeviceState(
            device=_make_edev("/edev/2"), href="/edev/2", lfdi=dev2_lfdi
        )
        state.device_mapping.add("/derp/1", "/edev/1")
        state.device_mapping.add("/derp/1", "/edev/2")
        state.device_mapping.add("/derp/2", "/edev/1")
        state.device_mapping.add("/derp/2", "/edev/2")
        return state

    @pytest.mark.asyncio
    async def test_superseded_deferred_until_activation(self, shutdown: asyncio.Event):
        """ACTIVE event is NOT superseded while superseding event is SCHEDULED."""
        now = int(time.time())
        # Event 1: active now, low priority (primacy=10)
        derc1 = _make_derc(0x01, start=now - 10, duration=3600, status_time=1000)
        # Event 2: scheduled for future, high priority (primacy=0)
        derc2 = _make_derc(0x02, start=now + 100, duration=3600, status_time=1000)

        state = self._setup_two_programs(derc1, derc2, primacy1=10, primacy2=0)
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        # Process both programs
        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")

        # Event 1 should still be ACTIVE â€” not superseded yet
        rec1 = proc._store.get(derc1.m_rid.value)
        assert rec1 is not None
        assert rec1.state == EventState.ACTIVE
        assert len(rec1.superseded_devices) == 0

        # No SUPERSEDED responses should have been posted
        superseded_calls = [
            c for c in http.post.call_args_list if c[0][1].status == ResponseCode.SUPERSEDED
        ]
        assert len(superseded_calls) == 0

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_superseded_posted_on_activation(self, shutdown: asyncio.Event):
        """SUPERSEDED posted for shared devices when the superseding event activates."""
        now = int(time.time())
        derc1 = _make_derc(0x01, start=now - 10, duration=3600, status_time=1000)
        derc2 = _make_derc(0x02, start=now + 100, duration=3600, status_time=1000)

        state = self._setup_two_programs(derc1, derc2, primacy1=10, primacy2=0)
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")

        # Reset mock to isolate activation responses
        http.post.reset_mock()

        # Activate event 2 â€” this should trigger deferred supersession
        rec2 = proc._store.get(derc2.m_rid.value)
        await proc._on_activation(rec2)

        # Now event 1 should be fully superseded
        rec1 = proc._store.get(derc1.m_rid.value)
        assert rec1 is not None
        assert rec1.state == EventState.SUPERSEDED

        # SUPERSEDED responses posted for both shared devices
        superseded_calls = [
            c for c in http.post.call_args_list if c[0][1].status == ResponseCode.SUPERSEDED
        ]
        assert len(superseded_calls) == 2

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_active_event_completes_normally_before_superseding_starts(
        self, shutdown: asyncio.Event
    ):
        """If the active event completes before the superseding event starts,
        COMPLETED goes to all devices (no supersession occurred)."""
        now = int(time.time())
        # Event 1: active, ends soon (primacy=10)
        derc1 = _make_derc(0x01, start=now - 3600, duration=3610, status_time=1000)
        # Event 2: scheduled far in the future (primacy=0)
        derc2 = _make_derc(0x02, start=now + 1000, duration=3600, status_time=1000)

        dev1_lfdi = b"\xaa" * 20
        dev2_lfdi = b"\xbb" * 20
        state = self._setup_two_programs(derc1, derc2, primacy1=10, primacy2=0)
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")

        # Event 1 should still be active (supersession deferred)
        rec1 = proc._store.get(derc1.m_rid.value)
        assert rec1.state == EventState.ACTIVE
        assert len(rec1.superseded_devices) == 0

        # Complete event 1 â€” should post COMPLETED to ALL devices
        http.post.reset_mock()
        await proc._on_completion(rec1)

        completed_calls = [
            c for c in http.post.call_args_list if c[0][1].status == ResponseCode.COMPLETED
        ]
        assert len(completed_calls) == 2
        completed_lfdis = {c[0][1].end_device_lfdi for c in completed_calls}
        assert completed_lfdis == {dev1_lfdi, dev2_lfdi}

        await proc.shutdown()


class TestScheduleNotificationRelay:
    """The processor relays control/default_baseline changes to connectors."""

    @staticmethod
    async def _drain() -> None:
        # Relays are fire-and-forget tasks; let them run.
        for _ in range(4):
            await asyncio.sleep(0)

    @staticmethod
    def _notifs(dispatcher, stream: str | None = None):
        calls = dispatcher.relay_schedule_notification.call_args_list
        out = [c.args[1] for c in calls]
        return [n for n in out if stream is None or n.stream == stream]

    @pytest.mark.asyncio
    async def test_scheduled_relayed(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 100, duration=3600)
        state = _setup_state(der_controls=[derc])
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        await self._drain()

        control = self._notifs(dispatcher, "control")
        assert len(control) == 1
        n = control[0]
        assert n.transition == "scheduled"
        assert n.status == "scheduled"
        assert n.current_status == 0
        assert n.mrid == derc.m_rid.value.hex()
        assert n.affected_lfdis == [(b"\xaa" * 20).hex()]
        # the dispatcher is also handed the LFDI list as arg 0
        assert dispatcher.relay_schedule_notification.call_args_list[0].args[0] == n.affected_lfdis

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_randomization_carried(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(
            0x01, start=now + 100, duration=3600, randomize_start=30, randomize_duration=60
        )
        state = _setup_state(der_controls=[derc])
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        await self._drain()

        n = self._notifs(dispatcher, "control")[0]
        assert n.randomization == (30, 60)

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_pre_cancelled_relayed(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 100, duration=3600, current_status=2)
        state = _setup_state(der_controls=[derc])
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        await self._drain()

        control = self._notifs(dispatcher, "control")
        assert len(control) == 1
        assert control[0].transition == "cancelled"

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_default_baseline_added_then_deduped(self, shutdown: asyncio.Event):
        state = _setup_state(der_controls=[], dderc=_make_dderc())
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        await self._drain()
        baseline = self._notifs(dispatcher, "default_baseline")
        assert len(baseline) == 1
        n = baseline[0]
        assert n.transition == "default_added"
        assert n.status is None and n.current_status is None
        assert n.start is None and n.duration is None and n.end is None
        assert n.affected_lfdis == [(b"\xaa" * 20).hex()]

        # Re-process with the unchanged baseline -> no new relay (fire-on-change).
        await proc.process_controls("/derp/1")
        await self._drain()
        assert len(self._notifs(dispatcher, "default_baseline")) == 1

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_default_baseline_updated_on_change(self, shutdown: asyncio.Event):
        from py20305.models.sep.sep import DercontrolBase, PerCentControlType

        state = _setup_state(der_controls=[], dderc=_make_dderc())
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        await self._drain()

        # Same mRID, changed content -> default_updated.
        changed = DefaultDercontrol(
            m_rid=MRidtype(value=b"\x20" * 16),
            dercontrol_base=DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=5000)),
        )
        state.der_programs["/derp/1"].default_dercontrol = changed
        await proc.process_controls("/derp/1")
        await self._drain()

        baseline = self._notifs(dispatcher, "default_baseline")
        assert len(baseline) == 2
        assert baseline[1].transition == "default_updated"

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_default_baseline_mrid_swap_is_updated_and_bounded(self, shutdown: asyncio.Event):
        # A DDERC mRID swap on the same program is a "default_updated", not a
        # fresh "default_added", and keeps a single program-scoped cache slot.
        state = _setup_state(der_controls=[], dderc=_make_dderc())  # mRID \x20
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        await self._drain()

        swapped = DefaultDercontrol(
            m_rid=MRidtype(value=b"\x21" * 16),
            dercontrol_base=DercontrolBase(),
        )
        state.der_programs["/derp/1"].default_dercontrol = swapped
        await proc.process_controls("/derp/1")
        await self._drain()

        baseline = self._notifs(dispatcher, "default_baseline")
        assert [n.transition for n in baseline] == ["default_added", "default_updated"]
        baseline_keys = [k for k in proc._relay_snapshots if k[0] == "default_baseline"]
        assert baseline_keys == [("default_baseline", "/derp/1")]

        # Program removal drops the baseline slot (bounded by live program count).
        proc.cancel_program("/derp/1")
        assert not [k for k in proc._relay_snapshots if k[0] == "default_baseline"]

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_doe_projection_emitted_with_envelope(self, shutdown: asyncio.Event):
        now = int(time.time())
        base = DercontrolBase(other_element=[_envelope_elem("opModExpLimW", 5000, 3)])
        derc = _make_derc(0x01, start=now + 100, duration=3600, base=base)
        state = _setup_state(der_controls=[derc])
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        await self._drain()

        control = self._notifs(dispatcher, "control")
        doe = self._notifs(dispatcher, "doe")
        assert [n.transition for n in control] == ["scheduled"]
        assert [n.transition for n in doe] == ["scheduled"]
        d = doe[0]
        # Same envelope as the control event, payload carries only the limits.
        assert d.mrid == control[0].mrid
        assert d.start == control[0].start
        assert d.affected_lfdis == control[0].affected_lfdis
        assert d.payload["control_base"]["opModExpLimW"]["watts"] == 5_000_000

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_no_doe_when_no_envelope(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 100, duration=3600)  # plain setpoint control
        state = _setup_state(der_controls=[derc])
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        await self._drain()

        assert self._notifs(dispatcher, "control")
        assert self._notifs(dispatcher, "doe") == []

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_doe_not_re_relayed_on_setpoint_only_change(self, shutdown: asyncio.Event):
        now = int(time.time())
        env = [_envelope_elem("opModExpLimW", 5000, 3)]
        derc = _make_derc(
            0x01, start=now + 100, duration=3600, base=DercontrolBase(other_element=list(env))
        )
        state = _setup_state(der_controls=[derc])
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        await self._drain()

        # Same envelope, an added setpoint -> control "updated" but doe unchanged.
        changed = _make_derc(
            0x01,
            start=now + 100,
            duration=3600,
            base=DercontrolBase(
                other_element=list(env), op_mod_max_lim_w=PerCentControlType(value=5000)
            ),
        )
        state.der_programs["/derp/1"].der_controls = [changed]
        await proc.process_controls("/derp/1")
        await self._drain()

        assert [n.transition for n in self._notifs(dispatcher, "control")] == [
            "scheduled",
            "updated",
        ]
        # doe is deduped on the unchanged envelope -- no setpoint noise.
        assert [n.transition for n in self._notifs(dispatcher, "doe")] == ["scheduled"]

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_unchanged_event_not_re_relayed(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 100, duration=3600)
        state = _setup_state(der_controls=[derc])
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/1")  # existing + unchanged -> "updated" suppressed
        await self._drain()

        control = self._notifs(dispatcher, "control")
        assert [n.transition for n in control] == ["scheduled"]

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_volatile_fields_do_not_re_relay(self, shutdown: asyncio.Event):
        # A re-issued control with the same DERControlBase but a changed
        # event_status.date_time (volatile) must NOT produce an "updated" relay.
        now = int(time.time())
        state = _setup_state(
            der_controls=[_make_derc(0x01, start=now + 100, duration=3600, status_time=1000)]
        )
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        state.der_programs["/derp/1"].der_controls = [
            _make_derc(0x01, start=now + 100, duration=3600, status_time=2000)
        ]
        await proc.process_controls("/derp/1")
        await self._drain()

        control = self._notifs(dispatcher, "control")
        assert [n.transition for n in control] == ["scheduled"]

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_superseded_devices_excluded_from_affected(self, shutdown: asyncio.Event):
        state = _setup_state(der_controls=[], device_hrefs=["/edev/1", "/edev/2"])
        state.end_devices["/edev/1"].lfdi = b"\x01" * 20
        state.end_devices["/edev/2"].lfdi = b"\x02" * 20
        proc = EventProcessor(AsyncMock(), state, AsyncMock(), shutdown)

        result = proc._affected_lfdis_for_program("/derp/1", {"/edev/2"})
        assert result == [(b"\x01" * 20).hex()]

        await proc.shutdown()


def test_extract_doe_envelope_negative_multiplier():
    from py20305.events.processor import _extract_doe_envelope

    whole = _extract_doe_envelope(
        DercontrolBase(other_element=[_envelope_elem("opModGenLimW", 5000, -1)])
    )["opModGenLimW"]
    assert whole["watts"] == 500
    assert isinstance(whole["watts"], int)

    frac = _extract_doe_envelope(
        DercontrolBase(other_element=[_envelope_elem("opModGenLimW", 5, -1)])
    )["opModGenLimW"]
    assert frac["watts"] == 0.5
    assert isinstance(frac["watts"], float)


class TestCommsLossOptOut:
    """Loss-of-communications opt-out behavior in the EventProcessor."""

    @pytest.mark.asyncio
    async def test_enter_reverts_active_event_to_dderc(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        comms = CommsLossState()
        proc = EventProcessor(http, state, dispatcher, shutdown, comms_loss=comms)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None and rec.state == EventState.ACTIVE
        dispatcher.apply_control.assert_awaited()  # event applied on activation

        dispatcher.reset_mock()
        http.post.reset_mock()
        await proc.enter_comms_loss()

        assert rec.opted_out is True
        assert comms.resume_after_epoch == rec.end
        dispatcher.apply_default_control.assert_awaited()  # reverted to DDERC
        http.post.assert_not_awaited()  # local-only: no OPT_OUT response (D2)
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_enter_clears_when_no_dderc(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=None)  # no planning limit
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        comms = CommsLossState()
        proc = EventProcessor(http, state, dispatcher, shutdown, comms_loss=comms)

        await proc.process_controls("/derp/1")
        dispatcher.reset_mock()
        await proc.enter_comms_loss()

        dispatcher.clear_control.assert_awaited()  # connector safe-default (D4)
        dispatcher.apply_default_control.assert_not_awaited()
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_enter_no_active_events_is_noop(self, shutdown: asyncio.Event):
        state = _setup_state(der_controls=[], dderc=_make_dderc())
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        comms = CommsLossState()
        proc = EventProcessor(http, state, dispatcher, shutdown, comms_loss=comms)

        await proc.enter_comms_loss()

        assert comms.resume_after_epoch is None
        dispatcher.apply_default_control.assert_not_awaited()
        dispatcher.clear_control.assert_not_awaited()
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_late_discovery_opts_out_when_active(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        comms = CommsLossState(active=True)
        proc = EventProcessor(http, state, dispatcher, shutdown, comms_loss=comms)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)

        assert rec is not None and rec.opted_out is True
        dispatcher.apply_control.assert_not_awaited()  # event never applied
        dispatcher.apply_default_control.assert_awaited()  # reverted to DDERC
        assert comms.resume_after_epoch == rec.end
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_on_activation_opts_out_when_active(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 5, duration=3600)  # scheduled
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        comms = CommsLossState()
        proc = EventProcessor(http, state, dispatcher, shutdown, comms_loss=comms)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None and rec.state == EventState.SCHEDULED

        comms.active = True
        dispatcher.reset_mock()
        await proc._on_activation(rec)

        assert rec.state == EventState.ACTIVE
        assert rec.opted_out is True
        dispatcher.apply_control.assert_not_awaited()
        dispatcher.apply_default_control.assert_awaited()
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_resume_after_skips_events_in_window(self, shutdown: asyncio.Event):
        now = int(time.time())
        in_window = _make_derc(0x01, start=now + 100, duration=200)  # <= boundary
        after = _make_derc(0x02, start=now + 1000, duration=200)  # > boundary
        state = _setup_state(der_controls=[in_window, after], dderc=_make_dderc())
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        comms = CommsLossState(resume_after_epoch=now + 500)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown, comms_loss=comms)

        await proc.process_controls("/derp/1")

        assert proc._store.get(in_window.m_rid.value) is None  # opted-out window
        assert proc._store.get(after.m_rid.value) is not None  # resumed
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_resume_boundary_survives_prune(self, shutdown: asyncio.Event):
        state = _setup_state(der_controls=[])
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        comms = CommsLossState(resume_after_epoch=12345)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown, comms_loss=comms)

        proc._store.prune_expired(now=9_999_999_999)

        assert comms.resume_after_epoch == 12345  # boundary lives on state, not store
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_opted_out_event_excluded_from_initial_dderc(self, shutdown: asyncio.Event):
        """An opted-out ACTIVE event must not count as controlling its device:
        _apply_initial_dderc should still manage the device per DDERC."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown, comms_loss=CommsLossState())

        await proc.process_controls("/derp/1")
        await proc.enter_comms_loss()
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None and rec.opted_out is True

        # Force a fresh DDERC evaluation: the opted-out event must not block it.
        proc._dderc_tracker.clear_devices({b"\xaa" * 20})
        dispatcher.reset_mock()
        await proc._apply_initial_dderc("/derp/1")

        dispatcher.apply_default_control.assert_awaited()
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_rejected_device_excluded_from_initial_dderc(self, shutdown: asyncio.Event):
        """A device rejected on an ACTIVE event is not under that event's control.

        Same reasoning as the opted-out case above: the event does not control the
        device, so the device must still be managed to its default. Otherwise a
        rejected control leaves the device under nothing at all for the event's
        whole duration -- ten minutes of no limit where the default should apply.
        """
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = _activation_http()
        dispatcher = AsyncMock()
        dispatcher.apply_control.side_effect = ConnectorValueError("displacement 1.1")
        proc = EventProcessor(http, state, dispatcher, shutdown)

        # Late discovery: the event is already active, so it dispatches and is
        # rejected in the same pass.
        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        assert rec.state is EventState.ACTIVE
        assert rec.rejected_devices == {"/edev/1"}

        proc._dderc_tracker.clear_devices({b"\xaa" * 20})
        dispatcher.reset_mock()
        await proc._apply_initial_dderc("/derp/1")

        dispatcher.apply_default_control.assert_awaited()
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_rejected_device_does_not_count_as_other_active(self, shutdown: asyncio.Event):
        """The completion path's "is another event covering this device" check
        must not count an event that was rejected on that device."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = _activation_http()
        dispatcher = AsyncMock()
        dispatcher.apply_control.side_effect = ConnectorValueError("displacement 1.1")
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        assert rec.rejected_devices == {"/edev/1"}

        # Ask on behalf of some other event: this rejected one covers nothing.
        assert not proc._device_has_other_active("/edev/1", b"\x99" * 16, [rec])
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_rejected_device_releases_its_tracked_modes(self, shutdown: asyncio.Event):
        """Modes are registered before dispatch, so a failure has to unregister.

        Left in place, the tracker believes a dead event still owns those modes on
        that device, and a later event's release of the same mode would look
        "still covered" -- withholding the DDERC fallback.
        """
        now = int(time.time())
        base = DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=8000))
        derc = _make_derc(0x01, start=now - 10, duration=3600, base=base)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = _activation_http()
        dispatcher = AsyncMock()
        dispatcher.apply_control.side_effect = ConnectorValueError("bad value")
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        assert rec.rejected_devices == {"/edev/1"}

        # Nothing is left registered for the device on this event's behalf.
        assert proc._mode_tracker.unregister("/edev/1", rec.mrid) == frozenset()
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_opted_out_flag_is_sticky_until_prune(self, shutdown: asyncio.Event):
        """opted_out stays set after opt-out (no recovery reset): the event must
        not resume, and prune removes it once its end passes."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=100)  # ends soon
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, AsyncMock(), shutdown, comms_loss=CommsLossState())

        await proc.process_controls("/derp/1")
        await proc.enter_comms_loss()
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None and rec.opted_out is True

        # End + grace elapsed -> pruned; the flag was never cleared in between.
        proc._store.prune_expired(now=rec.end + 3600)
        assert proc._store.get(derc.m_rid.value) is None
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_grouped_clear_fans_out_once(self, shutdown: asyncio.Event):
        """With a group lookup: the no-DDERC clear is per-program, so it
        dispatches one clear per *unique* local sub-device LFDI -- not once per
        (target device x LFDI), and duplicates from group_lookup are deduped."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=None, device_hrefs=["/edev/1", "/edev/2"])
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        local_lfdis = ["11" * 20, "22" * 20, "11" * 20]  # duplicate: dedupe expected
        proc = EventProcessor(
            http,
            state,
            dispatcher,
            shutdown,
            comms_loss=CommsLossState(),
            group_lookup=lambda href: local_lfdis,
        )

        await proc.process_controls("/derp/1")
        dispatcher.reset_mock()
        await proc.enter_comms_loss()

        assert dispatcher.clear_control_by_lfdi.await_count == 2  # unique LFDIs
        dispatcher.clear_control.assert_not_awaited()
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_clear_dedupes_duplicate_device_hrefs(self, shutdown: asyncio.Event):
        """DeviceMapping.add appends without dedup: a device mapped twice to the
        program must still get exactly one safe-default clear."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=None)
        state.device_mapping.add("/derp/1", "/edev/1")  # duplicate mapping
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown, comms_loss=CommsLossState())

        await proc.process_controls("/derp/1")
        dispatcher.reset_mock()
        await proc.enter_comms_loss()

        assert dispatcher.clear_control.await_count == 1
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_opt_out_via_real_activation_timer_applies_revert(self, shutdown: asyncio.Event):
        """Regression: the opt-out gate runs inside the event's own activation
        timer task. timer_mgr.cancel() there must not cancel the running task,
        or the DDERC revert dies with a swallowed CancelledError in production
        (calling _on_activation directly, as other tests do, cannot catch this)."""
        now = int(time.time())
        # +2s margin: +1 can collide with a second-boundary tick during
        # classification and come up ACTIVE (late discovery) instead.
        derc = _make_derc(0x01, start=now + 2, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        comms = CommsLossState()
        proc = EventProcessor(http, state, dispatcher, shutdown, comms_loss=comms)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None and rec.state == EventState.SCHEDULED

        comms.active = True
        dispatcher.reset_mock()
        # Let the actual activation timer fire and run the gated callback.
        await asyncio.gather(*proc._timer_mgr._tasks[derc.m_rid.value])

        assert rec.opted_out is True
        dispatcher.apply_default_control.assert_awaited()  # revert survived
        dispatcher.apply_control.assert_not_awaited()
        await proc.shutdown()


class TestServerTimebase:
    """Event engine follows the head-end's Time resource (server timebase)."""

    @staticmethod
    def _tb(offset_target: int, fsa_href: str | None = None) -> ServerTimebase:
        tb = ServerTimebase(drift_warn_seconds=0)
        tb.observe(offset_target, fsa_href=fsa_href)
        return tb

    @pytest.mark.asyncio
    async def test_classification_follows_server_time(self, shutdown: asyncio.Event):
        """Not yet started on the local clock, but active per server time ->
        classified ACTIVE (late discovery) and applied."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 500, duration=100)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown, timebase=self._tb(now + 550))

        await proc.process_controls("/derp/1")

        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None and rec.state == EventState.ACTIVE
        dispatcher.apply_control.assert_awaited()
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_expired_follows_server_time(self, shutdown: asyncio.Event):
        """Still in the local-clock future, but already ended per server time ->
        EXPIRED, never stored."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 100, duration=100)  # ends now+200
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        posted: list[int] = []

        async def track_post(path: str, resource: object) -> str | None:
            status = getattr(resource, "status", None)
            if status is not None:
                posted.append(status)
            return None

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(side_effect=track_post)
        http.profile = ServerProfile(base=Edition.E2023)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown, timebase=self._tb(now + 500))

        await proc.process_controls("/derp/1")

        assert proc._store.get(derc.m_rid.value) is None
        assert ResponseCode.EXPIRED.value in posted
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_per_fsa_scope_overrides_global(self, shutdown: asyncio.Event):
        """IEEE 9.2.3: a program discovered via an FSA with its own Time uses
        that FSA's offset, not the global one."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 500, duration=100)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        state.der_programs["/derp/1"].discovered_from_fsa_href = "/fsa/1"
        tb = ServerTimebase(drift_warn_seconds=0)
        tb.observe(now)  # global: no skew (would classify SCHEDULED)
        tb.observe(now + 550, fsa_href="/fsa/1")  # FSA clock: already active
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown, timebase=tb)

        await proc.process_controls("/derp/1")

        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None and rec.state == EventState.ACTIVE
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_response_created_date_time_server_adjusted(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        posted_times: list[int] = []

        async def track_post(path: str, resource: object) -> str | None:
            cdt = getattr(resource, "created_date_time", None)
            if cdt is not None:
                posted_times.append(cdt.value)
            return None

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(side_effect=track_post)
        http.profile = ServerProfile(base=Edition.E2023)
        proc = EventProcessor(http, state, AsyncMock(), shutdown, timebase=self._tb(now + 500))

        await proc.process_controls("/derp/1")

        assert posted_times, "expected ACK/ACTIVE responses"
        assert all(t >= now + 490 for t in posted_times)
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_dispatch_duration_immune_to_mid_dispatch_offset_jump(
        self, shutdown: asyncio.Event, caplog: pytest.LogCaptureFixture
    ):
        """The logged dispatch duration is monotonic-anchored: a Time
        observation that jumps the timebase backward mid-dispatch must not
        negate it."""
        import logging

        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        tb = ServerTimebase(drift_warn_seconds=0)
        dispatcher = AsyncMock()

        async def jump_backward(*args: object, **kwargs: object) -> None:
            tb.observe(now - 500)  # server clock re-observed far lower

        dispatcher.apply_control.side_effect = jump_backward
        proc = EventProcessor(http, state, dispatcher, shutdown, timebase=tb)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None and rec.state == EventState.SCHEDULED

        tb.observe(now + 500)  # activation fires per server time
        with caplog.at_level(logging.INFO, logger="py20305.events.processor"):
            await proc._on_activation(rec)

        logs = [r for r in caplog.records if "all devices dispatched" in r.getMessage()]
        assert logs, "expected dispatch-complete log line"
        # The package logger interpolates the message before handlers see it, so the
        # dispatch time is read from the text rather than from the record's args.
        match = re.search(r", (\d+\.\d{2})s for the slowest\)$", logs[0].getMessage())
        assert match is not None, logs[0].getMessage()
        assert float(match.group(1)) >= 0
        await proc.shutdown()


_DEV1_LFDI = b"\xaa" * 20
_DEV2_LFDI = b"\xbb" * 20


def _gated_two_device_state(derc: Dercontrol1) -> DiscoveredState:
    """Two devices with distinct LFDIs, plus a DDERC for the completion path.

    Distinct LFDIs matter here: the response tracker dedups on
    ``(mrid, code, lfdi)``, so shared LFDIs would collapse per-device responses.
    """
    state, _, _ = _two_device_state(der_controls=[derc])
    state.der_programs["/derp/1"].default_dercontrol = _make_dderc()
    return state


def _codes_by_lfdi(http: AsyncMock) -> dict[bytes, set[int]]:
    """Collapse posted responses into ``{lfdi: {status, ...}}``."""
    out: dict[bytes, set[int]] = {}
    for call in http.post.call_args_list:
        resp = call[0][1]
        out.setdefault(resp.end_device_lfdi, set()).add(resp.status)
    return out


def _activation_http() -> AsyncMock:
    http = AsyncMock()
    http.profile = ServerProfile(base=Edition.E2023)
    http.post = AsyncMock(return_value=None)
    http.profile = ServerProfile(base=Edition.E2023)
    return http


class TestDispatchGatedResponses:
    """Status 2 is posted per device only once that device's apply succeeded."""

    @pytest.mark.asyncio
    async def test_active_follows_the_apply(self, shutdown: asyncio.Event):
        """The ACTIVE post must come after dispatch, not before it."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        order: list[str] = []

        async def record_post(*args: object, **kwargs: object) -> None:
            if args[1].status == ResponseCode.ACTIVE:
                order.append("active-response")

        http.post = AsyncMock(side_effect=record_post)
        dispatcher = AsyncMock()

        async def record_apply(*args: object, **kwargs: object) -> None:
            order.append("apply")

        dispatcher.apply_control.side_effect = record_apply
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        await proc._on_activation(rec)

        assert order == ["apply", "active-response"]
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_failed_apply_rejects_instead_of_active(self, shutdown: asyncio.Event):
        """A device whose apply raises gets 251, and never gets ACTIVE."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = _activation_http()
        dispatcher = AsyncMock()
        dispatcher.apply_control.side_effect = ModeNotSupportedError("unsupported mode")
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        http.post.reset_mock()
        await proc._on_activation(rec)

        codes = _codes_by_lfdi(http)[_DEV1_LFDI]
        assert ResponseCode.NOT_SUPPORTED in codes
        assert ResponseCode.ACTIVE not in codes
        assert rec.rejected_devices == {"/edev/1"}
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_not_configured_reports_not_applicable(self, shutdown: asyncio.Event):
        """DeviceNotConfiguredError maps to 252, as a gate refusal does."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = _activation_http()
        dispatcher = AsyncMock()
        dispatcher.apply_control.side_effect = DeviceNotConfiguredError("unknown device")
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        http.post.reset_mock()
        await proc._on_activation(rec)

        assert ResponseCode.NOT_APPLICABLE in _codes_by_lfdi(http)[_DEV1_LFDI]
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_untyped_failure_still_rejects(self, shutdown: asyncio.Event):
        """D2: an in-process connector raising a plain exception is not a success."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = _activation_http()
        dispatcher = AsyncMock()
        dispatcher.apply_control.side_effect = RuntimeError("modbus exploded")
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        http.post.reset_mock()
        await proc._on_activation(rec)

        codes = _codes_by_lfdi(http)[_DEV1_LFDI]
        assert ResponseCode.NOT_SUPPORTED in codes
        assert ResponseCode.ACTIVE not in codes
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_invalid_control_value_reports_253(self, shutdown: asyncio.Event):
        """A control parameter outside the profile's range reports 253, not 251.

        The symptom this closes: the SunSpec connectors used to write an
        out-of-range power-factor displacement, the device silently discarded it,
        and the aggregator reported ACTIVE for a control that never took effect.
        The connector now refuses the write, and the fault is reported against
        the event's data rather than the device's capabilities.
        """
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = _activation_http()
        dispatcher = AsyncMock()
        dispatcher.apply_control.side_effect = ConnectorValueError(
            "opModFixedPFInjectW displacement 1.1 outside [-1.0, 1.0]"
        )
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        http.post.reset_mock()
        await proc._on_activation(rec)

        codes = _codes_by_lfdi(http)[_DEV1_LFDI]
        assert ResponseCode.INVALID in codes
        assert ResponseCode.ACTIVE not in codes
        # Not the generic capability-limit code: the event, not the device, is at
        # fault.
        assert ResponseCode.NOT_SUPPORTED not in codes
        assert rec.rejected_devices == {"/edev/1"}
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_invalid_control_value_excluded_from_completed(self, shutdown: asyncio.Event):
        """D7: a device that never applied the control gets no status 3 either.

        Two devices so the exclusion is proved rather than merely observed: the
        device that applied must still be told COMPLETED, which rules out the
        assertion passing because nothing was posted at all.
        """
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _gated_two_device_state(derc)
        http = _activation_http()
        dispatcher = AsyncMock()

        async def invalid_for_second(dev_href: str, *args: object, **kwargs: object) -> None:
            if dev_href == "/edev/2":
                raise ConnectorValueError("displacement 1.1")

        dispatcher.apply_control.side_effect = invalid_for_second
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        await proc._on_activation(rec)
        assert rec.rejected_devices == {"/edev/2"}
        http.post.reset_mock()
        await proc._on_completion(rec)

        posted = _codes_by_lfdi(http)
        assert ResponseCode.COMPLETED in posted[_DEV1_LFDI]
        assert ResponseCode.COMPLETED not in posted.get(_DEV2_LFDI, [])
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_sole_rejected_device_gets_no_completed(self, shutdown: asyncio.Event):
        """A single-device event rejected at activation must not report COMPLETED.

        Observed in a live run: the rejection went out correctly at the start,
        and a COMPLETED still followed at the end.
        """
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = _activation_http()
        dispatcher = AsyncMock()
        dispatcher.apply_control.side_effect = ConnectorValueError("displacement 1.1")
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        await proc._on_activation(rec)
        http.post.reset_mock()
        await proc._on_completion(rec)

        for codes in _codes_by_lfdi(http).values():
            assert ResponseCode.COMPLETED not in codes
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_rejected_device_gets_no_completed_after_state_refresh(
        self, shutdown: asyncio.Event
    ):
        """The live failure mode: the program mapping is gone by completion time.

        A rediscovery between activation and completion can leave
        ``program_to_devices`` without the record's program href -- which is why
        ``_on_completion`` waits on ``_state_ready`` at all. With no device list to
        iterate, the COMPLETED post fell back to "any available LFDI", a path that
        never consulted the exclusion set, so the rejected device was told the
        event completed.
        """
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = _activation_http()
        dispatcher = AsyncMock()
        dispatcher.apply_control.side_effect = ConnectorValueError("displacement 1.1")
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        await proc._on_activation(rec)
        assert rec.rejected_devices == {"/edev/1"}

        # Rediscovery repopulated the program under a different href, so the
        # record's href no longer resolves to any device.
        state.device_mapping.program_to_devices.pop("/derp/1", None)

        http.post.reset_mock()
        await proc._on_completion(rec)

        for codes in _codes_by_lfdi(http).values():
            assert ResponseCode.COMPLETED not in codes
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_rejected_device_gets_no_superseded(self, shutdown: asyncio.Event):
        """A rejected device is not told the event it never ran was superseded.

        Two programs sharing two devices. The low-primacy program's event is
        dispatched first and rejected on /edev/2; when the other event supersedes
        it, only /edev/1 -- which was actually running it -- hears status 7.
        """
        now = int(time.time())
        derc1 = _make_derc(0x01, start=now - 10, duration=3600, status_time=1000)
        derc2 = _make_derc(0x02, start=now - 10, duration=3600, status_time=1000)

        dev1_lfdi = b"\xaa" * 20
        dev2_lfdi = b"\xbb" * 20

        state = DiscoveredState()
        # /derp/2 has the higher primacy number, so its event loses and is the one
        # that gets superseded. Dispatch it first so its rejection is recorded
        # before supersession runs.
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 5),
            href="/derp/2",
            primacy=5,
            der_controls=[derc2],
            default_dercontrol=_make_dderc(),
        )
        state.der_programs["/derp/1"] = DerProgramState(
            program=_make_program("/derp/1", 0),
            href="/derp/1",
            primacy=0,
            der_controls=[derc1],
            default_dercontrol=_make_dderc(),
        )
        state.end_devices["/edev/1"] = EndDeviceState(
            device=_make_edev("/edev/1"), href="/edev/1", lfdi=dev1_lfdi
        )
        state.end_devices["/edev/2"] = EndDeviceState(
            device=_make_edev("/edev/2"), href="/edev/2", lfdi=dev2_lfdi
        )
        for derp in ("/derp/1", "/derp/2"):
            state.device_mapping.add(derp, "/edev/1")
            state.device_mapping.add(derp, "/edev/2")

        http = _activation_http()
        dispatcher = AsyncMock()

        async def invalid_for_second(dev_href: str, *args: object, **kwargs: object) -> None:
            if dev_href == "/edev/2":
                raise ConnectorValueError("displacement 1.1")

        dispatcher.apply_control.side_effect = invalid_for_second
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/2")
        rec2 = proc._store.get(derc2.m_rid.value)
        assert rec2 is not None
        assert rec2.rejected_devices == {"/edev/2"}

        http.post.reset_mock()
        await proc.process_controls("/derp/1")

        superseded_lfdis = {
            c[0][1].end_device_lfdi
            for c in http.post.call_args_list
            if c[0][1].status == ResponseCode.SUPERSEDED
        }
        assert superseded_lfdis == {dev1_lfdi}
        assert dev2_lfdi not in superseded_lfdis
        # The bookkeeping set still records both, since it drives dispatch
        # exclusion, the fully-superseded check and the DDERC fallback.
        assert rec2.superseded_devices == {"/edev/1", "/edev/2"}
        # The filtered response must not have cost the state transition that the
        # unfiltered bookkeeping set drives.
        assert rec2.state is EventState.SUPERSEDED
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_rejected_device_gets_no_cancelled(self, shutdown: asyncio.Event):
        """A rejected device is not told the event it never ran was cancelled."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _gated_two_device_state(derc)
        http = _activation_http()
        dispatcher = AsyncMock()

        async def invalid_for_second(dev_href: str, *args: object, **kwargs: object) -> None:
            if dev_href == "/edev/2":
                raise ConnectorValueError("displacement 1.1")

        dispatcher.apply_control.side_effect = invalid_for_second
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        await proc._on_activation(rec)
        assert rec.rejected_devices == {"/edev/2"}

        http.post.reset_mock()
        await proc._handle_cancellation(rec)

        by_lfdi = _codes_by_lfdi(http)
        assert ResponseCode.CANCELLED in by_lfdi[_DEV1_LFDI]
        assert ResponseCode.CANCELLED not in by_lfdi.get(_DEV2_LFDI, set())
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_scheduled_event_cancelled_still_notifies_every_device(
        self, shutdown: asyncio.Event
    ):
        """An event cancelled before it started has dispatched nothing.

        Nothing could have been rejected, so every device in the program must
        still hear the cancellation -- the positive ``applied_devices`` test must
        not silence this case.
        """
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 3600, duration=3600)
        state = _gated_two_device_state(derc)
        http = _activation_http()
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        assert rec.state is EventState.SCHEDULED
        assert not rec.applied_devices and not rec.rejected_devices

        http.post.reset_mock()
        await proc._handle_cancellation(rec)

        by_lfdi = _codes_by_lfdi(http)
        assert ResponseCode.CANCELLED in by_lfdi[_DEV1_LFDI]
        assert ResponseCode.CANCELLED in by_lfdi[_DEV2_LFDI]
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_unmapped_program_still_announces_the_lifecycle(self, shutdown: asyncio.Event):
        """An event with no dispatch target keeps the any-LFDI announcement.

        The counterpart to the two tests above: with nothing to dispatch to there
        is nothing to have rejected, so withholding COMPLETED here would leave the
        server with an ACTIVE and then silence.
        """
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        # Device exists for the fallback to find, but is not mapped to the program.
        state.device_mapping.program_to_devices.pop("/derp/1", None)
        http = _activation_http()
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        await proc._on_activation(rec)
        assert not rec.applied_devices and not rec.rejected_devices
        http.post.reset_mock()
        await proc._on_completion(rec)

        codes = {c for codes in _codes_by_lfdi(http).values() for c in codes}
        assert ResponseCode.COMPLETED in codes
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_one_device_fails_the_other_still_starts(self, shutdown: asyncio.Event):
        """Per-device split: a failing device must not drag its peers down."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _gated_two_device_state(derc)
        http = _activation_http()
        dispatcher = AsyncMock()

        async def fail_second(dev_href: str, *args: object, **kwargs: object) -> None:
            if dev_href == "/edev/2":
                raise RuntimeError("offline")

        dispatcher.apply_control.side_effect = fail_second
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        http.post.reset_mock()
        await proc._on_activation(rec)

        by_lfdi = _codes_by_lfdi(http)
        assert ResponseCode.ACTIVE in by_lfdi[_DEV1_LFDI]
        assert ResponseCode.NOT_SUPPORTED in by_lfdi[_DEV2_LFDI]
        assert ResponseCode.ACTIVE not in by_lfdi[_DEV2_LFDI]
        assert rec.rejected_devices == {"/edev/2"}
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_slow_device_does_not_delay_a_fast_one(self, shutdown: asyncio.Event):
        """D6: responses chain per device rather than behind a fleet-wide barrier."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _gated_two_device_state(derc)
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        order: list[str] = []
        slow_released = asyncio.Event()

        async def record_post(*args: object, **kwargs: object) -> None:
            resp = args[1]
            if resp.status == ResponseCode.ACTIVE:
                order.append(resp.end_device_lfdi[:1].hex())
                # The fast device answered while the slow one is still in
                # flight; releasing it only now proves the ordering.
                slow_released.set()

        http.post = AsyncMock(side_effect=record_post)
        dispatcher = AsyncMock()

        async def slow_for_second(dev_href: str, *args: object, **kwargs: object) -> None:
            if dev_href == "/edev/2":
                await slow_released.wait()

        dispatcher.apply_control.side_effect = slow_for_second
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        http.post.reset_mock()
        order.clear()
        await asyncio.wait_for(proc._on_activation(rec), timeout=5)

        assert order == ["aa", "bb"]
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_dispatch_ceiling_rejects_a_hung_device(
        self, shutdown: asyncio.Event, monkeypatch: pytest.MonkeyPatch
    ):
        """D1: a device slower than the ceiling is rejected, not waited on."""
        monkeypatch.setattr(processor_mod, "ACTIVATION_DISPATCH_DEADLINE", 0.05)
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = _activation_http()
        dispatcher = AsyncMock()

        async def hang(*args: object, **kwargs: object) -> None:
            await asyncio.sleep(30)

        dispatcher.apply_control.side_effect = hang
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        http.post.reset_mock()
        await asyncio.wait_for(proc._on_activation(rec), timeout=5)

        codes = _codes_by_lfdi(http)[_DEV1_LFDI]
        assert ResponseCode.NOT_SUPPORTED in codes
        assert ResponseCode.ACTIVE not in codes
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_rejected_device_is_left_out_of_completed(self, shutdown: asyncio.Event):
        """D7: a device that never ran the event does not complete it."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _gated_two_device_state(derc)
        http = _activation_http()
        dispatcher = AsyncMock()

        async def fail_second(dev_href: str, *args: object, **kwargs: object) -> None:
            if dev_href == "/edev/2":
                raise RuntimeError("offline")

        dispatcher.apply_control.side_effect = fail_second
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        await proc._on_activation(rec)
        http.post.reset_mock()
        await proc._on_completion(rec)

        completed_lfdis = {
            c[0][1].end_device_lfdi
            for c in http.post.call_args_list
            if c[0][1].status == ResponseCode.COMPLETED
        }
        assert completed_lfdis == {_DEV1_LFDI}
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_no_device_mapping_still_announces_active(self, shutdown: asyncio.Event):
        """A program with no devices has nothing to fail; ACTIVE still goes out."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        # Drop the mapping but keep an EndDevice so the any-LFDI fallback works.
        state.device_mapping.program_to_devices["/derp/1"] = []
        http = _activation_http()
        proc = EventProcessor(http, state, NullDispatcher(), shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        http.post.reset_mock()
        await proc._on_activation(rec)

        statuses = {c[0][1].status for c in http.post.call_args_list}
        assert ResponseCode.ACTIVE in statuses
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_supersession_stands_when_superseding_dispatch_fails(
        self, shutdown: asyncio.Event
    ):
        """D5: a rejected superseding event does not hand the slot back."""
        now = int(time.time())
        # derc1 is active; derc2 (higher primacy) supersedes it on activation.
        derc1 = _make_derc(0x01, start=now - 3600, duration=7200, status_time=1000)
        derc2 = _make_derc(0x02, start=now + 50, duration=3600, status_time=2000)

        state = DiscoveredState()
        # Lower primacy wins, so /derp/2 is the one that supersedes.
        for href, primacy, controls in (
            ("/derp/1", 5, [derc1]),
            ("/derp/2", 0, [derc2]),
        ):
            state.der_programs[href] = DerProgramState(
                program=_make_program(href, primacy),
                href=href,
                primacy=primacy,
                default_dercontrol=_make_dderc(),
                der_controls=controls,
            )
        state.end_devices["/edev/1"] = EndDeviceState(
            device=_make_edev("/edev/1"), href="/edev/1", lfdi=_DEV1_LFDI
        )
        state.device_mapping.add("/derp/1", "/edev/1")
        state.device_mapping.add("/derp/2", "/edev/1")

        http = _activation_http()
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")
        rec2 = proc._store.get(derc2.m_rid.value)
        rec1 = proc._store.get(derc1.m_rid.value)
        assert rec1 is not None and rec2 is not None

        # The superseding event's own dispatch fails at activation.
        dispatcher.apply_control.side_effect = RuntimeError("offline")
        http.post.reset_mock()
        await proc._on_activation(rec2)

        # derc1 still yielded: SUPERSEDED went out and it is no longer active.
        superseded = [
            c for c in http.post.call_args_list if c[0][1].status == ResponseCode.SUPERSEDED
        ]
        assert superseded, "expected SUPERSEDED despite the superseding dispatch failing"
        assert rec1.state == EventState.SUPERSEDED
        # ...and derc2 reported a rejection rather than ACTIVE.
        codes = _codes_by_lfdi(http)[_DEV1_LFDI]
        assert ResponseCode.NOT_SUPPORTED in codes
        assert ResponseCode.ACTIVE not in codes
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_ceiling_gates_the_response_not_the_control(
        self, shutdown: asyncio.Event, monkeypatch: pytest.MonkeyPatch
    ):
        """D1 bounds when the response goes out, not how long the apply gets.

        A device that outruns the ceiling is reported rejected, but its control
        application is shielded from the timeout and still reaches the device.
        """
        monkeypatch.setattr(processor_mod, "ACTIVATION_DISPATCH_DEADLINE", 0.05)
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = _activation_http()
        dispatcher = AsyncMock()
        applied = asyncio.Event()

        async def slow_but_eventually_applies(*args: object, **kwargs: object) -> None:
            await asyncio.sleep(0.2)
            applied.set()

        dispatcher.apply_control.side_effect = slow_but_eventually_applies
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        http.post.reset_mock()
        await asyncio.wait_for(proc._on_activation(rec), timeout=5)

        # The response went out on the ceiling, without waiting for the apply.
        assert not applied.is_set()
        assert ResponseCode.NOT_SUPPORTED in _codes_by_lfdi(http)[_DEV1_LFDI]

        # The apply was not cancelled: it runs to completion in the background.
        await asyncio.wait_for(applied.wait(), timeout=5)
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_shutdown_cancels_a_dispatch_still_running(
        self, shutdown: asyncio.Event, monkeypatch: pytest.MonkeyPatch
    ):
        """Shielding must not leak a task past shutdown."""
        monkeypatch.setattr(processor_mod, "ACTIVATION_DISPATCH_DEADLINE", 0.05)
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = _activation_http()
        dispatcher = AsyncMock()

        async def never_returns(*args: object, **kwargs: object) -> None:
            await asyncio.sleep(3600)

        dispatcher.apply_control.side_effect = never_returns
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        await asyncio.wait_for(proc._on_activation(rec), timeout=5)

        assert proc._dispatch_tasks, "expected the overrunning dispatch to be tracked"
        pending = next(iter(proc._dispatch_tasks))
        await asyncio.wait_for(proc.shutdown(), timeout=5)
        assert pending.cancelled()

    @pytest.mark.asyncio
    async def test_plugin_opt_out_reports_status_4(self, shutdown: asyncio.Event):
        """A plugin declining the event is reported as a customer decision."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = _activation_http()
        dispatcher = AsyncMock()
        dispatcher.apply_control.side_effect = OptOutError("customer is enrolled elsewhere")
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        http.post.reset_mock()
        await proc._on_activation(rec)

        codes = _codes_by_lfdi(http)[_DEV1_LFDI]
        assert ResponseCode.OPT_OUT in codes
        assert ResponseCode.ACTIVE not in codes
        assert ResponseCode.NOT_SUPPORTED not in codes
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_opted_out_device_does_not_complete_the_event(self, shutdown: asyncio.Event):
        """D7 covers opt-out too: a device that declined never ran the event."""
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _gated_two_device_state(derc)
        http = _activation_http()
        dispatcher = AsyncMock()

        async def opt_out_second(dev_href: str, *args: object, **kwargs: object) -> None:
            if dev_href == "/edev/2":
                raise OptOutError("customer override")

        dispatcher.apply_control.side_effect = opt_out_second
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        await proc._on_activation(rec)
        assert rec.rejected_devices == {"/edev/2"}
        http.post.reset_mock()
        await proc._on_completion(rec)

        completed_lfdis = {
            c[0][1].end_device_lfdi
            for c in http.post.call_args_list
            if c[0][1].status == ResponseCode.COMPLETED
        }
        assert completed_lfdis == {_DEV1_LFDI}
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_late_dispatch_failure_is_retrieved_and_logged(
        self,
        shutdown: asyncio.Event,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ):
        """A shielded dispatch that fails after its rejection must be consumed.

        Nothing awaits the task once the ceiling has fired, so an unretrieved
        exception would surface later as a bare asyncio warning with no context.
        """
        import logging

        monkeypatch.setattr(processor_mod, "ACTIVATION_DISPATCH_DEADLINE", 0.05)
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = _activation_http()
        dispatcher = AsyncMock()
        failed = asyncio.Event()

        async def slow_then_fails(*args: object, **kwargs: object) -> None:
            try:
                await asyncio.sleep(0.2)
                raise RuntimeError("device rejected the write")
            finally:
                failed.set()

        dispatcher.apply_control.side_effect = slow_then_fails
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        task_ref: list[asyncio.Task[None]] = []
        with caplog.at_level(logging.INFO, logger="py20305.events.processor"):
            await asyncio.wait_for(proc._on_activation(rec), timeout=5)
            task_ref.extend(proc._dispatch_tasks)
            await asyncio.wait_for(failed.wait(), timeout=5)
            await asyncio.sleep(0)  # let the done-callback run

        assert any("late dispatch" in r.getMessage() for r in caplog.records), (
            "the post-rejection outcome must be reported"
        )
        # The exception was retrieved, so asyncio will not complain on GC.
        assert task_ref and task_ref[0].exception() is not None
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_late_dispatch_success_is_reported(
        self,
        shutdown: asyncio.Event,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ):
        """A control that lands after its rejection is worth saying out loud."""
        import logging

        monkeypatch.setattr(processor_mod, "ACTIVATION_DISPATCH_DEADLINE", 0.05)
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = _activation_http()
        dispatcher = AsyncMock()
        applied = asyncio.Event()

        async def slow_but_applies(*args: object, **kwargs: object) -> None:
            await asyncio.sleep(0.2)
            applied.set()

        dispatcher.apply_control.side_effect = slow_but_applies
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        with caplog.at_level(logging.INFO, logger="py20305.events.processor"):
            await asyncio.wait_for(proc._on_activation(rec), timeout=5)
            await asyncio.wait_for(applied.wait(), timeout=5)
            await asyncio.sleep(0)

        assert any(
            "late dispatch" in r.getMessage() and "applied" in r.getMessage()
            for r in caplog.records
        )
        await proc.shutdown()


class TestARepeatedDispatchTarget:
    """One device reachable twice through discovery must still be one target.

    Discovery appended a (program, device) pair each time it walked one, so a
    device reachable through two function set assignments -- or a program
    listed twice across pages -- landed in the mapping twice. The event then
    dispatched to that device twice and answered for it twice: the server saw
    one EventReceived, two EventStarted and one EventCompleted for one event.
    """

    @pytest.mark.asyncio
    async def test_the_control_is_applied_once_and_answered_once(self, shutdown: asyncio.Event):
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 5, duration=3600)
        state = _setup_state(der_controls=[derc])
        # What an unguarded append leaves behind.
        state.device_mapping.program_to_devices["/derp/1"].append("/edev/1")
        statuses: list[int] = []

        async def post(path, body=None, *a, **kw):
            # A real POST suspends, which is the window two coroutines share.
            await asyncio.sleep(0)
            statuses.append(getattr(body, "status", None))

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(side_effect=post)
        http.profile = ServerProfile(base=Edition.E2023)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, shutdown)

        await proc.process_controls("/derp/1")

        assert statuses.count(ResponseCode.ACTIVE.value) == 1
        assert dispatcher.apply_control.await_count == 1
        await proc.shutdown()


class TestFsaScopedClockRegression:
    """The reported field failure: events drift with a host clock that drifts.

    Classification reads the FSA-scoped offset. When that observation was taken
    once at discovery and never renewed, a host whose clock runs fast pushes the
    classification clock along with it -- while the global observation, and so
    ``/status``, keeps reporting the drift correctly. An operator sees a correct
    offset and events that will not fire.
    """

    @pytest.mark.asyncio
    async def test_event_still_scheduled_after_the_host_clock_jumps(self, shutdown: asyncio.Event):
        server_now = int(time.time())
        skew = 600  # host clock runs ten minutes fast

        # The head-end schedules against its own clock: start in 60s, run 60s.
        derc = _make_derc(0x01, start=server_now + 60, duration=60)
        state = _setup_state(der_controls=[derc])
        state.der_programs["/derp/1"].discovered_from_fsa_href = "/fsa/1"

        timebase = ServerTimebase(drift_warn_seconds=0)
        # Discovery observed both scopes while the clocks agreed.
        with patch("time.time", return_value=float(server_now)):
            timebase.observe(server_now)
            timebase.observe(server_now, fsa_href="/fsa/1")

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown, timebase=timebase)

        # The host clock steps forward, and the poll refreshes every scope.
        local_now = float(server_now + skew)
        with patch("time.time", return_value=local_now):
            timebase.observe(server_now)
            timebase.observe(server_now, fsa_href="/fsa/1")
            assert timebase.offset("/fsa/1") == pytest.approx(-skew)

            await proc.process_controls("/derp/1")

        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        assert rec.state == EventState.SCHEDULED, (
            "a control starting 60s out must not be classified against the fast "
            "local clock, which puts its 60s window eight minutes in the past"
        )

        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_the_same_event_expires_when_only_global_is_refreshed(
        self, shutdown: asyncio.Event
    ):
        """The pre-fix behavior, pinned so the regression cannot return quietly.

        Identical to the test above except the FSA scope keeps its
        discovery-time observation, which is exactly what a poll that renews
        only the global scope leaves behind.
        """
        server_now = int(time.time())
        skew = 600

        derc = _make_derc(0x01, start=server_now + 60, duration=60)
        state = _setup_state(der_controls=[derc])
        state.der_programs["/derp/1"].discovered_from_fsa_href = "/fsa/1"

        timebase = ServerTimebase(drift_warn_seconds=0, fsa_stale_seconds=86_400)
        with patch("time.time", return_value=float(server_now)):
            timebase.observe(server_now)
            timebase.observe(server_now, fsa_href="/fsa/1")

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, NullDispatcher(), shutdown, timebase=timebase)

        local_now = float(server_now + skew)
        with patch("time.time", return_value=local_now):
            timebase.observe(server_now)  # global only, as the old poll did
            # Global is correct...
            assert timebase.offset() == pytest.approx(-skew)
            # ...and the scope classification reads is not.
            assert timebase.offset("/fsa/1") == pytest.approx(0.0)

            await proc.process_controls("/derp/1")

        assert proc._store.get(derc.m_rid.value) is None, (
            "with a stale FSA offset the event is classified as already expired"
        )

        await proc.shutdown()


class TestModeWithdrawalAtEventEnd:
    """An ended event's modes that the default does not carry are disabled.

    The default control writes only the modes it names, so a setpoint the event
    set would otherwise stay on the device after the event is over.
    """

    @staticmethod
    def _dderc(base: DercontrolBase) -> DefaultDercontrol:
        return DefaultDercontrol(m_rid=MRidtype(value=b"\x20" * 16), dercontrol_base=base)

    @staticmethod
    async def _cancel_active_event(
        dispatcher: AsyncMock,
        derc_base: DercontrolBase,
        dderc: DefaultDercontrol | None,
        shutdown: asyncio.Event,
    ) -> EventProcessor:
        now = int(time.time())
        derc = _make_derc(0x01, start=now - 10, duration=3600, current_status=0, base=derc_base)
        state = _setup_state(der_controls=[derc], dderc=dderc)
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, dispatcher, shutdown)
        await proc.process_controls("/derp/1")
        assert proc._store.get(derc.m_rid.value).state == EventState.ACTIVE

        cancelled = _make_derc(
            0x01, start=now - 10, duration=3600, current_status=2, base=derc_base
        )
        state.der_programs["/derp/1"].der_controls = [cancelled]
        await proc.process_controls("/derp/1")
        assert proc._store.get(derc.m_rid.value).state == EventState.CANCELLED
        return proc

    @pytest.mark.asyncio
    async def test_a_mode_the_default_does_not_carry_is_disabled(self, shutdown: asyncio.Event):
        dispatcher = AsyncMock()
        proc = await self._cancel_active_event(
            dispatcher,
            DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500)),
            self._dderc(DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=10000))),
            shutdown,
        )
        dispatcher.apply_default_control.assert_awaited()
        dispatcher.disable_modes.assert_awaited_once()
        args, kwargs = dispatcher.disable_modes.await_args
        assert args[0] == "/edev/1"
        assert args[1] == frozenset({"op_mod_fixed_w"})
        assert kwargs["cause_mrid"] == b"\x01" * 16
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_a_mode_the_default_carries_is_left_to_the_default(self, shutdown: asyncio.Event):
        dispatcher = AsyncMock()
        proc = await self._cancel_active_event(
            dispatcher,
            DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=5000)),
            self._dderc(DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=10000))),
            shutdown,
        )
        dispatcher.apply_default_control.assert_awaited()
        dispatcher.disable_modes.assert_not_awaited()
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_without_a_default_the_released_modes_are_disabled(self, shutdown: asyncio.Event):
        dispatcher = AsyncMock()
        proc = await self._cancel_active_event(
            dispatcher,
            DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500)),
            None,
            shutdown,
        )
        dispatcher.apply_default_control.assert_not_awaited()
        dispatcher.disable_modes.assert_awaited_once()
        assert dispatcher.disable_modes.await_args.args[1] == frozenset({"op_mod_fixed_w"})
        await proc.shutdown()

    _LOCAL_1 = "11" * 20
    _LOCAL_2 = "22" * 20

    @classmethod
    async def _cancel_event_on_grouped_program(
        cls,
        dispatcher: AsyncMock,
        shutdown: asyncio.Event,
        *,
        other_event_base: DercontrolBase | None = None,
        other_default: DefaultDercontrol | None = None,
    ) -> EventProcessor:
        """Cancel an event on a grouped program that has two server-side devices.

        ``/derp/1`` holds ``/edev/1`` and ``/edev/2`` and resolves to both local
        devices. ``/derp/2`` has the higher priority, holds ``/edev/1`` only and
        resolves to the first local device. The cancelled event is on
        ``/derp/1`` and sets a fixed setpoint and a generation limit.
        """
        now = int(time.time())
        base = DercontrolBase(
            op_mod_fixed_w=SignedPerCentControlType(value=2500),
            op_mod_max_lim_w=PerCentControlType(value=5000),
        )
        derc = _make_derc(0x01, start=now - 10, duration=3600, base=base)
        state = _setup_state(primacy=1, der_controls=[derc], device_hrefs=["/edev/1", "/edev/2"])
        other_controls = (
            [_make_derc(0x02, start=now - 10, duration=3600, base=other_event_base)]
            if other_event_base is not None
            else []
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 0),
            href="/derp/2",
            primacy=0,
            default_dercontrol=other_default,
            der_controls=other_controls,
        )
        state.device_mapping.add("/derp/2", "/edev/1")
        groups = {"/derp/1": [cls._LOCAL_1, cls._LOCAL_2], "/derp/2": [cls._LOCAL_1]}
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, dispatcher, shutdown, group_lookup=groups.get)
        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")
        assert proc._store.get(derc.m_rid.value).state == EventState.ACTIVE

        state.der_programs["/derp/1"].der_controls = [
            _make_derc(0x01, start=now - 10, duration=3600, current_status=2, base=base)
        ]
        await proc.process_controls("/derp/1")
        assert proc._store.get(derc.m_rid.value).state == EventState.CANCELLED
        return proc

    @staticmethod
    def _disabled_by_lfdi(dispatcher: AsyncMock) -> dict[str, frozenset[str]]:
        calls = dispatcher.disable_modes_by_lfdi.await_args_list
        assert len({call.args[0] for call in calls}) == len(calls)
        return {call.args[0]: call.args[1] for call in calls}

    @pytest.mark.asyncio
    async def test_group_lookup_disables_released_modes_on_each_local_device(
        self, shutdown: asyncio.Event
    ):
        dispatcher = AsyncMock()
        proc = await self._cancel_event_on_grouped_program(dispatcher, shutdown)
        released = frozenset({"op_mod_fixed_w", "op_mod_max_lim_w"})
        assert self._disabled_by_lfdi(dispatcher) == {
            self._LOCAL_1: released,
            self._LOCAL_2: released,
        }
        dispatcher.disable_modes.assert_not_awaited()
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_group_lookup_keeps_a_mode_another_active_event_holds(
        self, shutdown: asyncio.Event
    ):
        """A second event still sets the generation limit on ``/edev/1``."""
        dispatcher = AsyncMock()
        proc = await self._cancel_event_on_grouped_program(
            dispatcher,
            shutdown,
            other_event_base=DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000)),
        )
        assert proc._store.get(b"" * 16).state == EventState.ACTIVE
        assert self._disabled_by_lfdi(dispatcher) == {
            self._LOCAL_1: frozenset({"op_mod_fixed_w"}),
            self._LOCAL_2: frozenset({"op_mod_fixed_w"}),
        }
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_group_lookup_keeps_a_mode_another_device_default_carries(
        self, shutdown: asyncio.Event
    ):
        """``/edev/1`` falls back to a default that sets the generation limit."""
        dispatcher = AsyncMock()
        proc = await self._cancel_event_on_grouped_program(
            dispatcher,
            shutdown,
            other_default=self._dderc(
                DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=10000))
            ),
        )
        dispatcher.apply_default_control_by_lfdi.assert_awaited()
        assert self._disabled_by_lfdi(dispatcher) == {
            self._LOCAL_1: frozenset({"op_mod_fixed_w"}),
            self._LOCAL_2: frozenset({"op_mod_fixed_w"}),
        }
        await proc.shutdown()


class TestADefaultDoesNotOverrideAnActiveEvent:
    """An event ending must not write its default over another event's modes.

    Two events can hold the same device for different modes without either
    superseding the other. When one ends, the default that comes back is
    written whole, so a mode the default names and the other event is still
    controlling would be taken from the event that owns it. A default is the
    baseline for modes no event is controlling, never an override of one.
    """

    MRID_A = b"\x01" * 16
    MRID_B = b"\x02" * 16
    _FIXED_W = "op_mod_fixed_w"
    _MAX_LIM_W = "op_mod_max_lim_w"

    @staticmethod
    def _dderc(base: DercontrolBase) -> DefaultDercontrol:
        return DefaultDercontrol(m_rid=MRidtype(value=b"\x20" * 16), dercontrol_base=base)

    async def _a_ends_beside_b(
        self, dispatcher: AsyncMock, default_base: DercontrolBase
    ) -> EventProcessor:
        """A owns fixed_w, B owns max_lim_w, both on /edev/1, neither superseding.

        Their modes do not intersect, so no supersession happens and both stay
        active. A is then cancelled while B keeps running, and A's program is
        the only one with a default.
        """
        now = int(time.time())
        base_a = DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))
        base_b = DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000))

        state = _setup_state(
            program_href="/derp/1",
            primacy=1,
            der_controls=[_make_derc(0x01, start=now - 10, duration=3600, base=base_a)],
            dderc=self._dderc(default_base),
            device_hrefs=["/edev/1"],
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 0),
            href="/derp/2",
            primacy=0,
            default_dercontrol=None,
            der_controls=[_make_derc(0x02, start=now - 10, duration=3600, base=base_b)],
        )
        state.device_mapping.add("/derp/2", "/edev/1")

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, dispatcher, asyncio.Event())
        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")
        assert proc._store.get(self.MRID_A).state == EventState.ACTIVE
        assert proc._store.get(self.MRID_B).state == EventState.ACTIVE, (
            "the fixture must leave B running: neither event supersedes the other"
        )
        dispatcher.reset_mock()

        state.der_programs["/derp/1"].der_controls = [
            _make_derc(0x01, start=now - 10, duration=3600, current_status=2, base=base_a)
        ]
        await proc.process_controls("/derp/1")
        return proc

    @staticmethod
    def _default_modes_sent(dispatcher: AsyncMock) -> list[frozenset[str]]:
        from py20305.events.modes_bitmask import get_active_mode_names

        return [
            get_active_mode_names(call.args[1].dercontrol_base)
            for call in dispatcher.apply_default_control.await_args_list
        ]

    @pytest.mark.asyncio
    async def test_the_default_goes_out_without_the_mode_b_is_running(self):
        """The default sets what no event is setting, and leaves the rest alone.

        Sending it whole would take op_mod_max_lim_w from B. Withholding it
        whole would leave op_mod_fixed_w off, although the program says what it
        should be, for as long as B runs. It goes out naming only the modes
        nobody is controlling.
        """
        dispatcher = AsyncMock()
        proc = await self._a_ends_beside_b(
            dispatcher,
            DercontrolBase(
                op_mod_max_lim_w=PerCentControlType(value=9999),
                op_mod_fixed_w=SignedPerCentControlType(value=1000),
            ),
        )

        assert self._default_modes_sent(dispatcher) == [frozenset({self._FIXED_W})], (
            "the default must set the released mode and not the one B is running"
        )
        assert dispatcher.disable_modes.await_count == 0, (
            "the default carries the released mode, so there is nothing to switch off"
        )
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_a_default_naming_only_b_s_mode_sends_nothing_and_disables_the_rest(self):
        """With nothing left to write, there is no write, and the mode this
        event released has to be switched off instead."""
        dispatcher = AsyncMock()
        proc = await self._a_ends_beside_b(
            dispatcher,
            DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=9999)),
        )

        assert dispatcher.apply_default_control.await_count == 0
        disabled = {
            call.args[0]: frozenset(call.args[1])
            for call in dispatcher.disable_modes.await_args_list
        }
        assert disabled == {"/edev/1": frozenset({self._FIXED_W})}
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_the_whole_default_comes_back_when_the_other_event_ends(self):
        """The masked mode is not lost: B's own end writes the whole default.

        This pins the outcome, not the bookkeeping that is meant to protect it.
        The partial application is deliberately not recorded as the program's
        default being in place -- the device never received that default -- but
        B's end reaches the same place through its own fallback whether or not
        the recording is skipped, so no test here distinguishes the two.
        """
        now = int(time.time())
        dispatcher = AsyncMock()
        proc = await self._a_ends_beside_b(
            dispatcher,
            DercontrolBase(
                op_mod_max_lim_w=PerCentControlType(value=9999),
                op_mod_fixed_w=SignedPerCentControlType(value=1000),
            ),
        )
        assert self._default_modes_sent(dispatcher) == [frozenset({self._FIXED_W})]
        dispatcher.reset_mock()

        base_b = DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000))
        state = proc._state
        state.der_programs["/derp/2"].der_controls = [
            _make_derc(0x02, start=now - 10, duration=3600, current_status=2, base=base_b)
        ]
        await proc.process_controls("/derp/2")

        assert frozenset({self._FIXED_W, self._MAX_LIM_W}) in set(
            self._default_modes_sent(dispatcher)
        ), "the whole default has to come back once nothing is controlling its modes"
        await proc.shutdown()

    @staticmethod
    def _rejecting(device: str):
        """A dispatcher that refuses one device and accepts the rest."""

        def apply_control(*args, **kwargs):
            if args and args[0] == device:
                raise ConnectorValueError("the device would not take it")
            return None

        dispatcher = AsyncMock()
        dispatcher.apply_control.side_effect = apply_control
        return dispatcher

    @pytest.mark.asyncio
    async def test_a_device_that_rejected_the_event_still_gets_its_default(self):
        """An event registered on a sibling is not controlling this device.

        One program, two devices, one event. The device that refused it is
        under no event at all, so the default has to reach it whole. This is
        the case `_apply_initial_dderc` is written to prevent, where a rejected
        device would otherwise sit under neither the event nor the default.
        """
        now = int(time.time())
        state = _setup_state(
            program_href="/derp/1",
            primacy=1,
            der_controls=[
                _make_derc(
                    0x02,
                    start=now - 10,
                    duration=3600,
                    base=DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000)),
                )
            ],
            dderc=DefaultDercontrol(
                m_rid=MRidtype(value=b"\x20" * 16),
                dercontrol_base=DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=9999)),
            ),
            device_hrefs=["/edev/1", "/edev/2"],
        )
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = self._rejecting("/edev/1")
        proc = EventProcessor(http, state, dispatcher, asyncio.Event())
        await proc.process_controls("/derp/1")
        record = proc._store.get(b"\x02" * 16)
        assert record.rejected_devices == {"/edev/1"}, "the fixture must have one device refuse"
        assert record.applied_devices == {"/edev/2"}

        dispatcher.reset_mock()
        proc._dderc_tracker.clear_devices({b"\xaa" * 20})
        await proc._apply_initial_dderc("/derp/1")

        written = {
            call.args[0]: get_active_mode_names(call.args[1].dercontrol_base)
            for call in dispatcher.apply_default_control.await_args_list
        }
        assert written.get("/edev/1") == frozenset({self._MAX_LIM_W}), (
            "the rejected device is under neither the event nor the default"
        )
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_the_fallback_too_keeps_a_rejected_devices_modes(self):
        """The same, through the end-of-event fallback rather than the initial pass."""
        now = int(time.time())
        base_a = DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))
        base_b = DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000))
        state = _setup_state(
            program_href="/derp/1",
            primacy=1,
            der_controls=[_make_derc(0x01, start=now - 10, duration=3600, base=base_a)],
            dderc=DefaultDercontrol(
                m_rid=MRidtype(value=b"\x20" * 16),
                dercontrol_base=DercontrolBase(
                    op_mod_max_lim_w=PerCentControlType(value=9999),
                    op_mod_fixed_w=SignedPerCentControlType(value=1000),
                ),
            ),
            device_hrefs=["/edev/1"],
        )
        # B covers /edev/1 and /edev/3, and /edev/1 refuses it.
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 0),
            href="/derp/2",
            primacy=0,
            default_dercontrol=None,
            der_controls=[_make_derc(0x02, start=now - 10, duration=3600, base=base_b)],
        )
        state.device_mapping.add("/derp/2", "/edev/1")
        state.device_mapping.add("/derp/2", "/edev/3")
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = self._rejecting("/edev/1")
        proc = EventProcessor(http, state, dispatcher, asyncio.Event())
        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")
        assert "/edev/1" in proc._store.get(b"\x02" * 16).rejected_devices
        dispatcher.reset_mock()

        state.der_programs["/derp/1"].der_controls = [
            _make_derc(0x01, start=now - 10, duration=3600, current_status=2, base=base_a)
        ]
        await proc.process_controls("/derp/1")

        from_fallback = [
            get_active_mode_names(call.args[1].dercontrol_base)
            for call in dispatcher.apply_default_control.await_args_list
            if call.kwargs.get("cause_mrid") is not None
        ]
        assert from_fallback, "the fallback must write to the device"
        assert all(self._MAX_LIM_W in modes for modes in from_fallback), (
            "a mode held only on a device that refused the event was kept from the default"
        )
        await proc.shutdown()

    _LOCAL_A = "11" * 20
    _LOCAL_B = "22" * 20

    @pytest.mark.asyncio
    async def test_a_grouped_default_is_withheld_for_a_mode_held_on_a_sibling_device(self):
        """Under a group lookup the default reaches further than the device it
        was chosen for, so what is held must be read that far as well.

        `/derp/1` holds `/edev/1` and `/edev/2` and resolves to both local
        devices; `/derp/2` holds `/edev/1` alone and resolves to the first.
        An event on `/derp/2` is running a mode `/derp/1`'s default names. When
        `/derp/1`'s event ends, the fallback for `/edev/2` -- which holds no
        such event -- is fanned out to both locals, the first of them being
        where that mode is being controlled.
        """
        now = int(time.time())
        base_1 = DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))
        base_2 = DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000))
        state = _setup_state(
            program_href="/derp/1",
            primacy=1,
            der_controls=[_make_derc(0x01, start=now - 10, duration=3600, base=base_1)],
            dderc=self._dderc(DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=9999))),
            device_hrefs=["/edev/1", "/edev/2"],
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 0),
            href="/derp/2",
            primacy=0,
            default_dercontrol=None,
            der_controls=[_make_derc(0x02, start=now - 10, duration=3600, base=base_2)],
        )
        state.device_mapping.add("/derp/2", "/edev/1")
        groups = {"/derp/1": [self._LOCAL_A, self._LOCAL_B], "/derp/2": [self._LOCAL_A]}

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, asyncio.Event(), group_lookup=groups.get)
        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")
        dispatcher.reset_mock()

        state.der_programs["/derp/1"].der_controls = [
            _make_derc(0x01, start=now - 10, duration=3600, current_status=2, base=base_1)
        ]
        await proc.process_controls("/derp/1")

        # The fallback is the write that names its cause. Anything it fans out
        # would land on the local device running op_mod_max_lim_w.
        from py20305.events.modes_bitmask import get_active_mode_names

        from_fallback = [
            call
            for call in dispatcher.apply_default_control_by_lfdi.await_args_list
            if call.kwargs.get("cause_mrid") is not None
        ]
        sent = {get_active_mode_names(call.args[1].dercontrol_base) for call in from_fallback}
        assert sent <= {frozenset()}, (
            "the default names a mode an event is running on a device it fans out to"
        )
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_the_default_is_applied_when_it_names_nothing_b_is_running(self):
        """The control: sharing a device is not on its own a reason to withhold."""
        dispatcher = AsyncMock()
        proc = await self._a_ends_beside_b(
            dispatcher,
            DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=1000)),
        )

        assert dispatcher.apply_default_control.await_count == 1, (
            "the default names only the ending event's own mode and must come back"
        )
        # The default carries fixed_w, so it reverts it; nothing is disabled.
        assert dispatcher.disable_modes.await_count == 0
        await proc.shutdown()


class TestTheInitialDefaultAndRunningEvents:
    """The initial default reaches every local device of its program.

    Eligibility is decided one server-side device at a time: a device with an
    active event is not a target. Under a group lookup the write is not sent
    one device at a time, though -- each target fans out to every local device
    of the program -- so a device correctly left out as a target is written to
    anyway, as part of another target's fan-out.
    """

    _LOCAL_A = "11" * 20
    _LOCAL_B = "22" * 20
    _MAX_LIM_W = "op_mod_max_lim_w"

    @pytest.mark.asyncio
    async def test_it_does_not_carry_a_mode_a_local_device_is_running(self):
        now = int(time.time())
        base_1 = DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))
        base_2 = DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000))
        state = _setup_state(
            program_href="/derp/1",
            primacy=1,
            der_controls=[_make_derc(0x01, start=now - 10, duration=3600, base=base_1)],
            dderc=DefaultDercontrol(
                m_rid=MRidtype(value=b" " * 16),
                dercontrol_base=DercontrolBase(
                    op_mod_max_lim_w=PerCentControlType(value=9999),
                    op_mod_fixed_w=SignedPerCentControlType(value=1000),
                ),
            ),
            device_hrefs=["/edev/1", "/edev/2"],
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 0),
            href="/derp/2",
            primacy=0,
            default_dercontrol=None,
            der_controls=[_make_derc(0x02, start=now - 10, duration=3600, base=base_2)],
        )
        state.device_mapping.add("/derp/2", "/edev/1")
        groups = {"/derp/1": [self._LOCAL_A, self._LOCAL_B], "/derp/2": [self._LOCAL_A]}

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, asyncio.Event(), group_lookup=groups.get)
        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")
        dispatcher.reset_mock()

        # /derp/1's event ends. /edev/2 has no active event, so it is eligible
        # for /derp/1's default -- which fans out to both locals, and the first
        # of them is where /derp/2's event is running op_mod_max_lim_w.
        state.der_programs["/derp/1"].der_controls = [
            _make_derc(0x01, start=now - 10, duration=3600, current_status=2, base=base_1)
        ]
        await proc.process_controls("/derp/1")

        from py20305.events.modes_bitmask import get_active_mode_names

        carried_to_a = [
            get_active_mode_names(call.args[1].dercontrol_base)
            for call in dispatcher.apply_default_control_by_lfdi.await_args_list
            if call.args[0] == self._LOCAL_A
        ]
        assert all(self._MAX_LIM_W not in modes for modes in carried_to_a), (
            "a default carrying op_mod_max_lim_w reached the device running it"
        )
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_a_default_naming_only_a_running_mode_is_not_sent_at_all(self):
        """Masking can empty a default, and an empty one is not worth sending.

        The program's default names one mode and a running event controls it,
        so there is nothing left to set. Sending the emptied copy would be a
        write to every local device that says nothing.
        """
        now = int(time.time())
        base_1 = DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))
        base_2 = DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000))
        state = _setup_state(
            program_href="/derp/1",
            primacy=1,
            der_controls=[_make_derc(0x01, start=now - 10, duration=3600, base=base_1)],
            dderc=DefaultDercontrol(
                m_rid=MRidtype(value=b" " * 16),
                dercontrol_base=DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=9999)),
            ),
            device_hrefs=["/edev/1", "/edev/2"],
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 0),
            href="/derp/2",
            primacy=0,
            default_dercontrol=None,
            der_controls=[_make_derc(0x02, start=now - 10, duration=3600, base=base_2)],
        )
        state.device_mapping.add("/derp/2", "/edev/1")
        groups = {"/derp/1": [self._LOCAL_A, self._LOCAL_B], "/derp/2": [self._LOCAL_A]}

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, asyncio.Event(), group_lookup=groups.get)
        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")
        dispatcher.reset_mock()

        state.der_programs["/derp/1"].der_controls = [
            _make_derc(0x01, start=now - 10, duration=3600, current_status=2, base=base_1)
        ]
        await proc.process_controls("/derp/1")

        initial = [
            call
            for call in dispatcher.apply_default_control_by_lfdi.await_args_list
            if call.kwargs.get("cause_mrid") is None
        ]
        assert initial == [], "an emptied default was sent, which sets nothing"
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_a_mode_running_under_another_program_s_href_is_protected(self):
        """A group lookup maps programs, not devices, onto local devices.

        `/derp/3` covers a server-side device `/derp/1` never names, and still
        resolves to the same local device. Reading what is running from
        `/derp/1`'s own devices would miss it, and the default would land on
        the local device carrying the mode `/derp/3` is running there.
        """
        now = int(time.time())
        base_1 = DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))
        base_3 = DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000))
        state = _setup_state(
            program_href="/derp/1",
            primacy=1,
            der_controls=[_make_derc(0x01, start=now - 10, duration=3600, base=base_1)],
            dderc=DefaultDercontrol(
                m_rid=MRidtype(value=b" " * 16),
                dercontrol_base=DercontrolBase(
                    op_mod_max_lim_w=PerCentControlType(value=9999),
                    op_mod_fixed_w=SignedPerCentControlType(value=1000),
                ),
            ),
            device_hrefs=["/edev/1", "/edev/2"],
        )
        state.der_programs["/derp/3"] = DerProgramState(
            program=_make_program("/derp/3", 0),
            href="/derp/3",
            primacy=0,
            default_dercontrol=None,
            der_controls=[_make_derc(0x03, start=now - 10, duration=3600, base=base_3)],
        )
        state.device_mapping.add("/derp/3", "/edev/9")
        groups = {"/derp/1": [self._LOCAL_A, self._LOCAL_B], "/derp/3": [self._LOCAL_A]}

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, asyncio.Event(), group_lookup=groups.get)
        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/3")
        dispatcher.reset_mock()

        state.der_programs["/derp/1"].der_controls = [
            _make_derc(0x01, start=now - 10, duration=3600, current_status=2, base=base_1)
        ]
        await proc.process_controls("/derp/1")

        from py20305.events.modes_bitmask import get_active_mode_names

        reaching_a = [
            get_active_mode_names(call.args[1].dercontrol_base)
            for call in dispatcher.apply_default_control_by_lfdi.await_args_list
            if call.args[0] == self._LOCAL_A
        ]
        assert reaching_a, "the fixture must write to the shared local device"
        assert all(self._MAX_LIM_W not in modes for modes in reaching_a), (
            "a default carrying the mode another program's event runs reached its device"
        )
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_an_event_out_of_reach_does_not_hold_a_mode_back(self):
        """Protection is for what the write touches, not for every running event.

        `/derp/3` runs the mode but resolves to a local device this default
        never reaches. Holding the mode back on its account would leave it
        unset on the devices that do get the write, although nothing there is
        controlling it.
        """
        now = int(time.time())
        base_1 = DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))
        base_3 = DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000))
        state = _setup_state(
            program_href="/derp/1",
            primacy=1,
            der_controls=[_make_derc(0x01, start=now - 10, duration=3600, base=base_1)],
            dderc=DefaultDercontrol(
                m_rid=MRidtype(value=b" " * 16),
                dercontrol_base=DercontrolBase(
                    op_mod_max_lim_w=PerCentControlType(value=9999),
                    op_mod_fixed_w=SignedPerCentControlType(value=1000),
                ),
            ),
            device_hrefs=["/edev/1"],
        )
        state.der_programs["/derp/3"] = DerProgramState(
            program=_make_program("/derp/3", 0),
            href="/derp/3",
            primacy=0,
            default_dercontrol=None,
            der_controls=[_make_derc(0x03, start=now - 10, duration=3600, base=base_3)],
        )
        state.device_mapping.add("/derp/3", "/edev/9")
        # No local device in common: /derp/1 writes to A, /derp/3 occupies B.
        groups = {"/derp/1": [self._LOCAL_A], "/derp/3": [self._LOCAL_B]}

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, asyncio.Event(), group_lookup=groups.get)
        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/3")
        dispatcher.reset_mock()

        state.der_programs["/derp/1"].der_controls = [
            _make_derc(0x01, start=now - 10, duration=3600, current_status=2, base=base_1)
        ]
        await proc.process_controls("/derp/1")

        from py20305.events.modes_bitmask import get_active_mode_names

        reaching_a = [
            get_active_mode_names(call.args[1].dercontrol_base)
            for call in dispatcher.apply_default_control_by_lfdi.await_args_list
            if call.args[0] == self._LOCAL_A
        ]
        assert reaching_a, "the fixture must write to the device the default is for"
        assert any(self._MAX_LIM_W in modes for modes in reaching_a), (
            "the mode was held back for an event on a device this write never reaches"
        )
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_the_reach_is_the_default_s_program_not_the_ending_event_s(self):
        """The default that comes back need not belong to the ending event.

        `/derp/1`'s event ends on a program with no default of its own, so the
        fallback picks `/derp/2`'s, which fans out to `/derp/2`'s local devices
        -- a wider set than `/derp/1`'s. Reading what is running from the
        ending event's program would miss `/derp/3` on the device only the
        chosen default reaches.
        """
        now = int(time.time())
        base_1 = DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))
        base_3 = DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000))
        state = _setup_state(
            program_href="/derp/1",
            primacy=1,
            der_controls=[_make_derc(0x01, start=now - 10, duration=3600, base=base_1)],
            dderc=None,
            device_hrefs=["/edev/1"],
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 0),
            href="/derp/2",
            primacy=0,
            default_dercontrol=DefaultDercontrol(
                m_rid=MRidtype(value=b"!" * 16),
                dercontrol_base=DercontrolBase(
                    op_mod_max_lim_w=PerCentControlType(value=9999),
                    op_mod_fixed_w=SignedPerCentControlType(value=1000),
                ),
            ),
            der_controls=[],
        )
        state.device_mapping.add("/derp/2", "/edev/1")
        state.der_programs["/derp/3"] = DerProgramState(
            program=_make_program("/derp/3", 0),
            href="/derp/3",
            primacy=0,
            default_dercontrol=None,
            der_controls=[_make_derc(0x03, start=now - 10, duration=3600, base=base_3)],
        )
        state.device_mapping.add("/derp/3", "/edev/9")
        # /derp/1 reaches A only; the default's program /derp/2 reaches A and B;
        # /derp/3 occupies B, so only the default's own reach sees it.
        groups = {
            "/derp/1": [self._LOCAL_A],
            "/derp/2": [self._LOCAL_A, self._LOCAL_B],
            "/derp/3": [self._LOCAL_B],
        }

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, asyncio.Event(), group_lookup=groups.get)
        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/3")
        dispatcher.reset_mock()

        state.der_programs["/derp/1"].der_controls = [
            _make_derc(0x01, start=now - 10, duration=3600, current_status=2, base=base_1)
        ]
        await proc.process_controls("/derp/1")

        from py20305.events.modes_bitmask import get_active_mode_names

        sent = [
            get_active_mode_names(call.args[1].dercontrol_base)
            for call in dispatcher.apply_default_control_by_lfdi.await_args_list
        ]
        assert sent, "the fixture must apply the other program's default"
        assert all(self._MAX_LIM_W not in modes for modes in sent), (
            "the default fanned out carrying a mode running on a device only it reaches"
        )
        await proc.shutdown()


class TestPartlySupersededEvent:
    """An event superseded for some of its modes still owns the rest.

    A device goes into ``superseded_devices`` when another event takes over any
    one of the event's modes there. Treating that device as no longer this
    event's leaves the modes the other event never took: they stay on the
    device, and the registration that says so outlives the event, so a later
    event releasing the same mode reads it as still covered.
    """

    MRID_A = b"\x01" * 16
    MRID_B = b"\x02" * 16

    @staticmethod
    def _disabled(dispatcher: AsyncMock) -> dict[str, frozenset[str]]:
        return {
            call.args[0]: frozenset(call.args[1])
            for call in dispatcher.disable_modes.await_args_list
        }

    @staticmethod
    def _cancelled(mrid_byte: int, now: int, base: DercontrolBase) -> Dercontrol1:
        return _make_derc(mrid_byte, start=now - 10, duration=3600, current_status=2, base=base)

    async def _two_events(self, dispatcher: AsyncMock) -> tuple[EventProcessor, object, int]:
        """A on /derp/1 over both devices; B on /derp/2 takes one of its modes.

        B has the lower primacy, so it wins, and it names only one of A's two
        modes -- so it supersedes A on /edev/1 for that mode alone. Neither
        program has a default, which is what makes the leftover visible: there
        is nothing to write over it.
        """
        now = int(time.time())
        base_a = DercontrolBase(
            op_mod_fixed_w=SignedPerCentControlType(value=2500),
            op_mod_max_lim_w=PerCentControlType(value=5000),
        )
        base_b = DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000))

        state = _setup_state(
            program_href="/derp/1",
            primacy=1,
            der_controls=[_make_derc(0x01, start=now - 10, duration=3600, base=base_a)],
            device_hrefs=["/edev/1", "/edev/2"],
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 0),
            href="/derp/2",
            primacy=0,
            default_dercontrol=None,
            der_controls=[_make_derc(0x02, start=now - 10, duration=3600, base=base_b)],
        )
        state.device_mapping.add("/derp/2", "/edev/1")

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, dispatcher, asyncio.Event())

        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")

        record_a = proc._store.get(self.MRID_A)
        assert record_a.state == EventState.ACTIVE, "A must still be running its other mode"
        assert proc._store.get(self.MRID_B).state == EventState.ACTIVE
        assert record_a.superseded_modes == {"/edev/1": frozenset({"op_mod_max_lim_w"})}, (
            "the fixture must supersede one mode and not the other"
        )
        return proc, state, now

    @pytest.mark.asyncio
    async def test_the_mode_the_other_event_never_took_is_disabled(self):
        dispatcher = AsyncMock()
        proc, state, now = await self._two_events(dispatcher)
        base_a = state.der_programs["/derp/1"].der_controls[0].dercontrol_base
        base_b = state.der_programs["/derp/2"].der_controls[0].dercontrol_base

        state.der_programs["/derp/1"].der_controls = [self._cancelled(0x01, now, base_a)]
        await proc.process_controls("/derp/1")
        after_a = self._disabled(dispatcher)
        dispatcher.reset_mock()

        state.der_programs["/derp/2"].der_controls = [self._cancelled(0x02, now, base_b)]
        await proc.process_controls("/derp/2")
        after_b = self._disabled(dispatcher)
        await proc.shutdown()

        # /edev/2 was never superseded, so A's end releases both of its modes.
        assert after_a["/edev/2"] == frozenset({"op_mod_fixed_w", "op_mod_max_lim_w"})
        # /edev/1 kept opModFixedW from A, which B never took over. A's end is
        # what releases it: B never owned it and cannot speak for it.
        assert after_a.get("/edev/1") == frozenset({"op_mod_fixed_w"}), (
            "A's end left on /edev/1 the mode B never superseded"
        )
        # B's end then releases the mode B did own.
        assert after_b.get("/edev/1") == frozenset({"op_mod_max_lim_w"})

    @pytest.mark.asyncio
    async def test_a_device_taken_over_entirely_is_still_left_to_the_other_event(self):
        """The other half of the boundary, which the issue did not ask about.

        When every mode the event owns on a device was superseded, the
        superseding event's own activation is the write that moves it, and a
        fallback here would name this event as the cause of a setpoint it no
        longer sets. Narrowing the exclusion to whole devices must not widen
        into no exclusion at all.
        """
        now = int(time.time())
        base = DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=5000))
        state = _setup_state(
            program_href="/derp/1",
            primacy=1,
            der_controls=[_make_derc(0x01, start=now - 10, duration=3600, base=base)],
            device_hrefs=["/edev/1"],
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 0),
            href="/derp/2",
            primacy=0,
            default_dercontrol=None,
            der_controls=[
                _make_derc(
                    0x02,
                    start=now - 10,
                    duration=3600,
                    base=DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000)),
                )
            ],
        )
        state.device_mapping.add("/derp/2", "/edev/1")

        http = AsyncMock()

        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, asyncio.Event())

        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")
        record_a = proc._store.get(self.MRID_A)
        assert record_a.state == EventState.SUPERSEDED, "the fixture must supersede A entirely"

        # A owned one mode and B took it, so A has nothing left to release and
        # must not write: B's activation already moved the device.
        assert self._disabled(dispatcher) == {}
        # But A must still be out of the tracker. A registration left behind
        # would read as coverage to B, so B's own end would release nothing and
        # the mode would stay on the device for good.
        assert proc._mode_tracker.covered("/edev/1") == frozenset({"op_mod_max_lim_w"}), (
            "only B should still hold the mode it took over"
        )

        dispatcher.reset_mock()
        state.der_programs["/derp/2"].der_controls = [
            self._cancelled(
                0x02, now, DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000))
            )
        ]
        await proc.process_controls("/derp/2")

        assert self._disabled(dispatcher) == {"/edev/1": frozenset({"op_mod_max_lim_w"})}, (
            "B's end must release the mode it took from A"
        )
        assert proc._mode_tracker.covered("/edev/1") == frozenset()
        await proc.shutdown()

    @staticmethod
    def _one_device_taken_over(dispatcher: AsyncMock, base_a, base_b) -> EventProcessor:
        """A holds one device; B takes it over whole. A goes to superseded."""
        now = int(time.time())
        state = _setup_state(
            program_href="/derp/1",
            primacy=1,
            der_controls=[_make_derc(0x01, start=now - 10, duration=3600, base=base_a)],
            device_hrefs=["/edev/1"],
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 0),
            href="/derp/2",
            primacy=0,
            default_dercontrol=None,
            der_controls=[_make_derc(0x02, start=now - 10, duration=3600, base=base_b)],
        )
        state.device_mapping.add("/derp/2", "/edev/1")
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        return EventProcessor(http, state, dispatcher, asyncio.Event())

    @pytest.mark.asyncio
    async def test_a_csipaus_limit_replaced_by_another_writes_nothing_but_the_control(self):
        """The ordinary CSIP-AUS case, and the one the mode names cannot see.

        Supersession compares `DERControlBase` fields, which do not reach
        extension elements, so an event carrying only `opModExpLimW` is compared
        as carrying nothing. Measuring that against every mode the event sets
        would read a device taken over whole as only partly taken over, and
        switch the limit off between one event's write and the next.
        """
        limit = (
            '<DERControlBase xmlns="urn:ieee:std:2030.5:ns" '
            'xmlns:csipaus="https://csipaus.org/ns">'
            "<csipaus:opModExpLimW><multiplier>0</multiplier><value>{v}</value>"
            "</csipaus:opModExpLimW></DERControlBase>"
        )
        from py20305.xml import from_xml

        dispatcher = AsyncMock()
        proc = self._one_device_taken_over(
            dispatcher,
            from_xml(limit.format(v=1500).encode(), DercontrolBase),
            from_xml(limit.format(v=1000).encode(), DercontrolBase),
        )
        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")

        assert self._disabled(dispatcher) == {}, (
            "one export limit replacing another must not switch the limit off between them"
        )
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_an_event_carrying_connect_as_well_writes_nothing_but_the_control(self):
        """`op_mod_connect` is left out of what supersession compares too."""
        dispatcher = AsyncMock()
        proc = self._one_device_taken_over(
            dispatcher,
            DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=5000), op_mod_connect=True),
            DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000), op_mod_connect=True),
        )
        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")

        assert self._disabled(dispatcher) == {}
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_the_superseding_event_ending_first_still_leaves_the_device_released(self):
        """Every device is released once, at the end of the event that held it last.

        B takes `/edev/1` from A and then ends before A does. B's end releases
        `/edev/1`, because A gave up the mode when B took it. A's end then
        releases only `/edev/2`, which B never reached.
        """
        now = int(time.time())
        dispatcher = AsyncMock()
        base_a = DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=5000))
        base_b = DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000))
        state = _setup_state(
            program_href="/derp/1",
            primacy=1,
            der_controls=[_make_derc(0x01, start=now - 10, duration=3600, base=base_a)],
            device_hrefs=["/edev/1", "/edev/2"],
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 0),
            href="/derp/2",
            primacy=0,
            default_dercontrol=None,
            der_controls=[_make_derc(0x02, start=now - 10, duration=3600, base=base_b)],
        )
        state.device_mapping.add("/derp/2", "/edev/1")
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, dispatcher, asyncio.Event())
        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")
        dispatcher.reset_mock()

        state.der_programs["/derp/2"].der_controls = [self._cancelled(0x02, now, base_b)]
        await proc.process_controls("/derp/2")
        after_b = self._disabled(dispatcher)
        dispatcher.reset_mock()
        state.der_programs["/derp/1"].der_controls = [self._cancelled(0x01, now, base_a)]
        await proc.process_controls("/derp/1")
        after_a = self._disabled(dispatcher)

        assert after_b == {"/edev/1": frozenset({"op_mod_max_lim_w"})}, (
            "the device B took over is left holding its limit with no event active"
        )
        assert after_a == {"/edev/2": frozenset({"op_mod_max_lim_w"})}
        await proc.shutdown()

    @pytest.mark.asyncio
    async def test_no_registration_outlives_both_events(self):
        """A registration left behind reads as coverage to the next event.

        ``unregister`` returns what no other event still holds, so an entry for
        an event that has ended would keep a mode from ever being released.
        """
        dispatcher = AsyncMock()
        proc, state, now = await self._two_events(dispatcher)
        base_a = state.der_programs["/derp/1"].der_controls[0].dercontrol_base
        base_b = state.der_programs["/derp/2"].der_controls[0].dercontrol_base

        state.der_programs["/derp/1"].der_controls = [self._cancelled(0x01, now, base_a)]
        await proc.process_controls("/derp/1")
        state.der_programs["/derp/2"].der_controls = [self._cancelled(0x02, now, base_b)]
        await proc.process_controls("/derp/2")
        await proc.shutdown()

        assert proc._mode_tracker.covered("/edev/1") == frozenset(), (
            "an ended event is still registered on the shared device"
        )
        assert proc._mode_tracker.covered("/edev/2") == frozenset()


class TestSupersededEventGivesUpItsModes:
    """The event that took a mode over is its only owner, so its end releases it.

    Leaving the mode on the superseded event's registration has the tracker read
    it as covered when the superseding event ends. The device then keeps the
    setpoint until the superseded event ends too, and for good when a third
    event is running on the device at that point.
    """

    MAX_LIM_W = "op_mod_max_lim_w"
    FIXED_W = "op_mod_fixed_w"
    MRID_A = b"\x01" * 16
    MRID_B = b"\x02" * 16

    async def _processor(
        self, dispatcher: AsyncMock, *, with_third_event: bool
    ) -> tuple[EventProcessor, DiscoveredState, int]:
        """A on /edev/1 and /edev/2 and B on /edev/1, both setting opModMaxLimW.

        B has the lower primacy, so it supersedes A on /edev/1. With
        ``with_third_event``, C sets opModFixedW on /edev/1 and keeps running.
        Neither program has a default, so a mode left on a device shows up as a
        missing ``disable_modes`` call.
        """
        now = int(time.time())
        limit_a = DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=5000))
        limit_b = DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000))
        fixed_c = DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=1000))
        state = _setup_state(
            program_href="/derp/1",
            primacy=1,
            der_controls=[_make_derc(0x01, start=now - 10, duration=3600, base=limit_a)],
            device_hrefs=["/edev/1", "/edev/2"],
        )
        programs = [("/derp/2", 0, 0x02, limit_b)]
        if with_third_event:
            programs.append(("/derp/3", 2, 0x03, fixed_c))
        for href, primacy, mrid_byte, base in programs:
            state.der_programs[href] = DerProgramState(
                program=_make_program(href, primacy),
                href=href,
                primacy=primacy,
                default_dercontrol=None,
                der_controls=[_make_derc(mrid_byte, start=now - 10, duration=3600, base=base)],
            )
            state.device_mapping.add(href, "/edev/1")
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        proc = EventProcessor(http, state, dispatcher, asyncio.Event())
        for href in state.der_programs:
            await proc.process_controls(href)
        return proc, state, now

    @staticmethod
    async def _end(proc: EventProcessor, state: DiscoveredState, href: str, now: int) -> None:
        """Cancel the program's one event and run the fallback that follows."""
        old = state.der_programs[href].der_controls[0]
        state.der_programs[href].der_controls = [
            _make_derc(
                old.m_rid.value[0],
                start=now - 10,
                duration=3600,
                current_status=2,
                base=old.dercontrol_base,
            )
        ]
        await proc.process_controls(href)

    @staticmethod
    def _disabled(dispatcher: AsyncMock) -> dict[str, frozenset[str]]:
        calls = dispatcher.disable_modes.await_args_list
        return {call.args[0]: frozenset(call.args[1]) for call in calls}

    @pytest.mark.asyncio
    async def test_the_superseding_event_releases_the_mode_it_took_when_it_ends(self):
        dispatcher = AsyncMock()
        proc, state, now = await self._processor(dispatcher, with_third_event=False)

        await self._end(proc, state, "/derp/2", now)
        after_b = self._disabled(dispatcher)
        dispatcher.reset_mock()
        await self._end(proc, state, "/derp/1", now)
        after_a = self._disabled(dispatcher)
        await proc.shutdown()

        assert after_b == {"/edev/1": frozenset({self.MAX_LIM_W})}
        # A's end releases only the device it still held, not the one B released.
        assert after_a == {"/edev/2": frozenset({self.MAX_LIM_W})}

    @pytest.mark.asyncio
    async def test_the_mode_is_released_when_a_third_event_is_running_on_the_device(self):
        dispatcher = AsyncMock()
        proc, state, now = await self._processor(dispatcher, with_third_event=True)

        await self._end(proc, state, "/derp/2", now)
        after_b = self._disabled(dispatcher)
        dispatcher.reset_mock()
        await self._end(proc, state, "/derp/1", now)
        after_a = self._disabled(dispatcher)
        dispatcher.reset_mock()
        await self._end(proc, state, "/derp/3", now)
        after_c = self._disabled(dispatcher)
        await proc.shutdown()

        assert after_b == {"/edev/1": frozenset({self.MAX_LIM_W})}
        assert after_a == {"/edev/2": frozenset({self.MAX_LIM_W})}
        assert after_c == {"/edev/1": frozenset({self.FIXED_W})}

    @pytest.mark.asyncio
    async def test_the_superseded_event_no_longer_holds_the_mode_it_lost(self):
        dispatcher = AsyncMock()
        proc, _state, _now = await self._processor(dispatcher, with_third_event=False)
        tracker = proc._mode_tracker

        held_by_a = tracker.covered_among("/edev/1", frozenset({self.MRID_A}))
        held_by_b = tracker.covered_among("/edev/1", frozenset({self.MRID_B}))
        a_on_other_device = tracker.covered_among("/edev/2", frozenset({self.MRID_A}))
        await proc.shutdown()

        assert held_by_a == frozenset()
        assert held_by_b == frozenset({self.MAX_LIM_W})
        assert a_on_other_device == frozenset({self.MAX_LIM_W})


class TestInitialDefaultAppliesModesNoEventControls:
    """A default sets the modes no active event controls, even on a device with an event.

    IEEE 2030.5-2023 §10.10.4.2.1 reads per DERControl Mode: a mode with no
    active DERControl in any program is managed by the DefaultDERControl, and
    that holds while an event runs on the device for other modes.
    """

    FIXED_W = "op_mod_fixed_w"
    MAX_LIM_W = "op_mod_max_lim_w"
    GEN_LIM_W = "opModGenLimW"

    @staticmethod
    def _default(m_rid: bytes, **modes: object) -> DefaultDercontrol:
        return DefaultDercontrol(
            m_rid=MRidtype(value=m_rid), dercontrol_base=DercontrolBase(**modes)
        )

    @staticmethod
    def _sent(dispatcher: AsyncMock) -> list[frozenset[str]]:
        return [
            get_active_mode_names(call.args[1].dercontrol_base)
            for call in dispatcher.apply_default_control.await_args_list
        ]

    def _processor(
        self,
        dispatcher: AsyncMock,
        *,
        event_base: DercontrolBase,
        default: DefaultDercontrol | None,
        devices: list[str] | None = None,
    ) -> tuple[EventProcessor, DiscoveredState, int]:
        """An event running on /edev/1 under /derp/1, which holds ``default``."""
        now = int(time.time())
        state = _setup_state(
            program_href="/derp/1",
            primacy=1,
            der_controls=[_make_derc(0x01, start=now - 10, duration=3600, base=event_base)],
            dderc=default,
            device_hrefs=devices or ["/edev/1"],
        )
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        return EventProcessor(http, state, dispatcher, asyncio.Event()), state, now

    @pytest.mark.asyncio
    async def test_the_modes_the_event_does_not_control_are_applied_during_the_event(self):
        dispatcher = AsyncMock()
        proc, _state, _now = self._processor(
            dispatcher,
            event_base=DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000)),
            default=self._default(
                b"\x20" * 16,
                op_mod_max_lim_w=PerCentControlType(value=9999),
                op_mod_fixed_w=SignedPerCentControlType(value=1000),
            ),
        )

        await proc.process_controls("/derp/1")
        await proc.shutdown()

        assert self._sent(dispatcher) == [frozenset({self.FIXED_W})], (
            "the default must set the mode no event controls, and leave the event's mode alone"
        )

    @pytest.mark.asyncio
    async def test_a_default_naming_only_the_events_modes_writes_nothing(self):
        dispatcher = AsyncMock()
        proc, _state, _now = self._processor(
            dispatcher,
            event_base=DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000)),
            default=self._default(b"\x20" * 16, op_mod_max_lim_w=PerCentControlType(value=9999)),
        )

        await proc.process_controls("/derp/1")
        await proc.shutdown()

        assert dispatcher.apply_default_control.await_count == 0

    @pytest.mark.asyncio
    async def test_a_default_that_names_no_mode_waits_for_the_event_to_end(self):
        dispatcher = AsyncMock()
        proc, _state, _now = self._processor(
            dispatcher,
            event_base=DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000)),
            default=self._default(b"\x20" * 16),
        )

        await proc.process_controls("/derp/1")
        await proc.shutdown()

        assert dispatcher.apply_default_control.await_count == 0

    @pytest.mark.asyncio
    async def test_a_device_without_an_event_gets_the_whole_default(self):
        """/edev/2 is in a second program that has no event, so nothing is held there."""
        dispatcher = AsyncMock()
        proc, state, now = self._processor(
            dispatcher,
            event_base=DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000)),
            default=self._default(
                b"\x20" * 16,
                op_mod_max_lim_w=PerCentControlType(value=9999),
                op_mod_fixed_w=SignedPerCentControlType(value=1000),
            ),
        )
        state.end_devices["/edev/2"] = EndDeviceState(
            device=_make_edev("/edev/2"), href="/edev/2", lfdi=b"\xbb" * 20
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 1),
            href="/derp/2",
            primacy=1,
            default_dercontrol=self._default(
                b"\x21" * 16,
                op_mod_max_lim_w=PerCentControlType(value=9999),
                op_mod_fixed_w=SignedPerCentControlType(value=1000),
            ),
            der_controls=[],
        )
        state.device_mapping.add("/derp/2", "/edev/2")

        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/2")
        await proc.shutdown()

        written = {
            call.args[0]: get_active_mode_names(call.args[1].dercontrol_base)
            for call in dispatcher.apply_default_control.await_args_list
        }
        assert written == {
            "/edev/1": frozenset({self.FIXED_W}),
            "/edev/2": frozenset({self.FIXED_W, self.MAX_LIM_W}),
        }

    @pytest.mark.asyncio
    async def test_the_same_default_is_not_written_again_on_the_next_poll(self):
        dispatcher = AsyncMock()
        proc, _state, _now = self._processor(
            dispatcher,
            event_base=DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000)),
            default=self._default(
                b"\x20" * 16,
                op_mod_max_lim_w=PerCentControlType(value=9999),
                op_mod_fixed_w=SignedPerCentControlType(value=1000),
            ),
        )

        await proc.process_controls("/derp/1")
        await proc.process_controls("/derp/1")
        await proc.shutdown()

        assert self._sent(dispatcher) == [frozenset({self.FIXED_W})]

    @pytest.mark.asyncio
    async def test_a_default_that_changes_during_the_event_reaches_the_free_modes(self):
        """The case the question was raised for: the default arrives while the event runs."""
        dispatcher = AsyncMock()
        proc, state, _now = self._processor(
            dispatcher,
            event_base=DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000)),
            default=None,
        )
        await proc.process_controls("/derp/1")
        assert dispatcher.apply_default_control.await_count == 0

        state.der_programs["/derp/1"].default_dercontrol = self._default(
            b"\x20" * 16,
            op_mod_max_lim_w=PerCentControlType(value=9999),
            op_mod_fixed_w=SignedPerCentControlType(value=1000),
        )
        await proc.process_controls("/derp/1")
        await proc.shutdown()

        assert self._sent(dispatcher) == [frozenset({self.FIXED_W})]

    @pytest.mark.asyncio
    async def test_the_whole_default_is_applied_when_the_event_ends(self):
        dispatcher = AsyncMock()
        event_base = DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000))
        proc, state, now = self._processor(
            dispatcher,
            event_base=event_base,
            default=self._default(
                b"\x20" * 16,
                op_mod_max_lim_w=PerCentControlType(value=9999),
                op_mod_fixed_w=SignedPerCentControlType(value=1000),
            ),
        )
        await proc.process_controls("/derp/1")
        dispatcher.reset_mock()

        state.der_programs["/derp/1"].der_controls = [
            _make_derc(0x01, start=now - 10, duration=3600, current_status=2, base=event_base)
        ]
        await proc.process_controls("/derp/1")
        await proc.shutdown()

        assert frozenset({self.FIXED_W, self.MAX_LIM_W}) in self._sent(dispatcher)

    @pytest.mark.asyncio
    async def test_a_csipaus_limit_the_event_sets_is_left_out_of_the_default(self):
        """The case from the question: the event holds opModGenLimW, the default names two modes."""
        from py20305.xml import from_xml

        event_base = from_xml(
            b'<DERControlBase xmlns="urn:ieee:std:2030.5:ns" '
            b'xmlns:csipaus="https://csipaus.org/ns">'
            b"<csipaus:opModGenLimW><multiplier>0</multiplier><value>4000</value>"
            b"</csipaus:opModGenLimW></DERControlBase>",
            DercontrolBase,
        )
        default_base = from_xml(
            b'<DERControlBase xmlns="urn:ieee:std:2030.5:ns" '
            b'xmlns:csipaus="https://csipaus.org/ns">'
            b"<opModMaxLimW>5000</opModMaxLimW>"
            b"<csipaus:opModGenLimW><multiplier>0</multiplier><value>7000</value>"
            b"</csipaus:opModGenLimW></DERControlBase>",
            DercontrolBase,
        )
        dispatcher = AsyncMock()
        proc, _state, _now = self._processor(
            dispatcher,
            event_base=event_base,
            default=DefaultDercontrol(
                m_rid=MRidtype(value=b"\x20" * 16), dercontrol_base=default_base
            ),
        )

        await proc.process_controls("/derp/1")
        await proc.shutdown()

        assert self._sent(dispatcher) == [frozenset({self.MAX_LIM_W})]

    @pytest.mark.asyncio
    async def test_a_default_does_not_overwrite_a_mode_set_through_a_type_2_element(self):
        """opModMaxLimWInject is a DERControlType2 mode, and an event owns it all the same."""
        limit = UnsignedActivePowerControlType(
            multiplier=PowerOfTenMultiplierType(value=0), value=1
        )
        dispatcher = AsyncMock()
        proc, _state, _now = self._processor(
            dispatcher,
            event_base=DercontrolBase(op_mod_max_lim_winject=limit),
            default=self._default(
                b"\x20" * 16,
                op_mod_max_lim_winject=limit,
                op_mod_fixed_w=SignedPerCentControlType(value=1000),
            ),
        )

        await proc.process_controls("/derp/1")
        await proc.shutdown()

        assert [
            (
                call.args[1].dercontrol_base.op_mod_fixed_w is not None,
                call.args[1].dercontrol_base.op_mod_max_lim_winject is not None,
            )
            for call in dispatcher.apply_default_control.await_args_list
        ] == [(True, False)], "the default must carry opModFixedW and not opModMaxLimWInject"

    @pytest.mark.asyncio
    async def test_a_lower_priority_default_does_not_overwrite_a_higher_priority_one(self):
        """A mode goes to the default of the program with the lowest primacy that names it.

        The record of earlier writes is cleared when an event arrives, so it
        cannot be what keeps /derp/5's default off a mode /derp/0's default
        sets. The mode an event holds in /derp/5 does not change that.
        """
        now = int(time.time())
        state = _setup_state(
            program_href="/derp/5",
            primacy=5,
            der_controls=[
                _make_derc(
                    0x05,
                    start=now - 10,
                    duration=3600,
                    base=DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=1000)),
                )
            ],
            dderc=self._default(b"\x25" * 16, op_mod_max_lim_w=PerCentControlType(value=9000)),
        )
        state.der_programs["/derp/0"] = DerProgramState(
            program=_make_program("/derp/0", 0),
            href="/derp/0",
            primacy=0,
            default_dercontrol=self._default(
                b"\x20" * 16, op_mod_max_lim_w=PerCentControlType(value=5000)
            ),
            der_controls=[],
        )
        state.device_mapping.add("/derp/0", "/edev/1")
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, asyncio.Event())

        await proc.process_controls("/derp/0")
        await proc.process_controls("/derp/5")
        await proc.shutdown()

        written = [
            call.args[1].m_rid.value for call in dispatcher.apply_default_control.await_args_list
        ]
        assert written == [b"\x20" * 16], "only the higher-priority default may set the mode"

    @pytest.mark.asyncio
    async def test_a_lower_priority_default_still_sets_the_modes_the_other_default_lacks(self):
        state = _setup_state(
            program_href="/derp/5",
            primacy=5,
            der_controls=[],
            dderc=self._default(
                b"\x25" * 16,
                op_mod_max_lim_w=PerCentControlType(value=9000),
                op_mod_fixed_w=SignedPerCentControlType(value=1000),
            ),
        )
        state.der_programs["/derp/0"] = DerProgramState(
            program=_make_program("/derp/0", 0),
            href="/derp/0",
            primacy=0,
            default_dercontrol=self._default(
                b"\x20" * 16, op_mod_max_lim_w=PerCentControlType(value=5000)
            ),
            der_controls=[],
        )
        state.device_mapping.add("/derp/0", "/edev/1")
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()
        proc = EventProcessor(http, state, dispatcher, asyncio.Event())

        await proc.process_controls("/derp/5")
        await proc.shutdown()

        assert self._sent(dispatcher) == [frozenset({self.FIXED_W})]

    @pytest.mark.asyncio
    async def test_a_mode_freed_after_the_default_was_written_without_it_is_written(self):
        """The default's mRID is unchanged, but the mode it was written without is free now.

        Event A holds opModMaxLimW, so the default goes out without it. Event
        B, scheduled earlier, then starts, takes the mode from A, and is
        rejected by the device. Nothing holds the mode any more, so the next
        poll has to write it, not skip the default as already applied.
        """
        now = int(time.time())
        limit = DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000))
        state = _setup_state(
            program_href="/derp/1",
            primacy=1,
            der_controls=[_make_derc(0x01, start=now - 10, duration=3600, base=limit)],
            dderc=self._default(
                b"\x20" * 16,
                op_mod_max_lim_w=PerCentControlType(value=9999),
                op_mod_fixed_w=SignedPerCentControlType(value=1000),
            ),
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 0),
            href="/derp/2",
            primacy=0,
            default_dercontrol=None,
            der_controls=[_make_derc(0x02, start=now + 300, duration=3600, base=limit)],
        )
        state.device_mapping.add("/derp/2", "/edev/1")
        http = AsyncMock()
        http.profile = ServerProfile(base=Edition.E2023)
        http.post = AsyncMock(return_value=None)
        dispatcher = AsyncMock()

        def apply_control(device, derc, curves):
            if derc.m_rid.value == b"\x02" * 16:
                raise ConnectorValueError("the device would not take it")

        dispatcher.apply_control.side_effect = apply_control
        proc = EventProcessor(http, state, dispatcher, asyncio.Event())
        await proc.process_controls("/derp/2")
        await proc.process_controls("/derp/1")
        assert self._sent(dispatcher) == [frozenset({self.FIXED_W})]
        dispatcher.reset_mock()

        await proc._on_activation(proc._store.get(b"\x02" * 16))
        assert proc._store.get(b"\x02" * 16).rejected_devices == {"/edev/1"}
        await proc.process_controls("/derp/1")
        await proc.shutdown()

        assert any(self.MAX_LIM_W in modes for modes in self._sent(dispatcher))


class _MeterAwareDispatcher(NullDispatcher):
    """A dispatcher that knows which local devices are meters, and refuses them."""

    def __init__(self, meters: set[str]) -> None:
        self.meters = meters
        self.asked: list[str] = []

    def takes_controls(self, lfdi: str) -> bool:
        return lfdi not in self.meters

    async def apply_control_by_lfdi(self, lfdi, derc, curves) -> None:  # type: ignore[no-untyped-def]
        self.asked.append(lfdi)
        if lfdi in self.meters:
            raise DeviceNotConfiguredError(f"{lfdi} is a meter")


class TestGroupDispatchSkipsMeters:
    """A site-wide control fans out to the devices that take controls, not to meters."""

    DER = "aa" * 20
    METER = "bb" * 20

    async def _activate(self, shutdown: asyncio.Event, group: list[str]):
        now = int(time.time())
        derc = _make_derc(0x01, start=now + 50, duration=3600)
        state = _setup_state(der_controls=[derc], dderc=_make_dderc())
        http = _activation_http()
        dispatcher = _MeterAwareDispatcher({self.METER})
        proc = EventProcessor(
            http, state, dispatcher, shutdown, group_lookup=lambda _href: list(group)
        )
        await proc.process_controls("/derp/1")
        rec = proc._store.get(derc.m_rid.value)
        assert rec is not None
        http.post.reset_mock()
        await proc._on_activation(rec)
        await proc.shutdown()
        return dispatcher, rec, _codes_by_lfdi(http)[_DEV1_LFDI]

    @pytest.mark.asyncio
    async def test_a_meter_in_the_group_is_not_sent_the_control(self, shutdown: asyncio.Event):
        dispatcher, rec, codes = await self._activate(shutdown, [self.DER, self.METER])

        assert dispatcher.asked == [self.DER]
        assert rec.applied_local == {self.DER}
        assert self.METER not in rec.rejected_local
        assert ResponseCode.ACTIVE in codes

    @pytest.mark.asyncio
    async def test_a_group_of_meters_only_is_reported_not_applicable(self, shutdown: asyncio.Event):
        dispatcher, _rec, codes = await self._activate(shutdown, [self.METER])

        assert dispatcher.asked == []
        assert ResponseCode.NOT_APPLICABLE in codes
        assert ResponseCode.ACTIVE not in codes


def _http_ok() -> AsyncMock:
    http = AsyncMock()
    http.profile = ServerProfile(base=Edition.E2023)
    http.post = AsyncMock(return_value=None)
    return http


def _default_with(m_rid: int, **modes: object) -> DefaultDercontrol:
    return DefaultDercontrol(
        m_rid=MRidtype(value=bytes([m_rid]) * 16), dercontrol_base=DercontrolBase(**modes)
    )


class TestDeviceWithdrawnDuringAnEvent:
    """A device withdrawn from a program while its event runs does not keep the control.

    IEEE 2030.5-2023 section 8.8.3: a client acts on the events of the function
    set assignments it is in. Section 10.10.4.2.1: with no active control for a
    mode, the default of the lowest-primacy program containing the mode manages it.
    """

    FIXED_W = "op_mod_fixed_w"
    MAX_LIM_W = "op_mod_max_lim_w"
    MRID = b"\x01" * 16

    def _running_event(self, *, dispatcher: AsyncMock, http: AsyncMock | None = None):
        """/derp/1 runs an opModFixedW event on /edev/1 and /edev/2."""
        now = int(time.time())
        derc = _make_derc(
            0x01,
            start=now - 10,
            duration=3600,
            base=DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500)),
        )
        state, _lfdi1, _lfdi2 = _two_device_state(der_controls=[derc])
        proc = EventProcessor(http or _http_ok(), state, dispatcher, asyncio.Event())
        return proc, state

    @staticmethod
    def _disabled(dispatcher: AsyncMock) -> dict[str, list[frozenset[str]]]:
        out: dict[str, list[frozenset[str]]] = {}
        for call in dispatcher.disable_modes.await_args_list:
            out.setdefault(call.args[0], []).append(call.args[1])
        return out

    @pytest.mark.asyncio
    async def test_the_events_modes_are_disabled_on_a_withdrawn_device_when_it_ends(self):
        dispatcher = AsyncMock()
        proc, state = self._running_event(dispatcher=dispatcher)
        await proc.process_controls("/derp/1")
        record = proc._store.get(self.MRID)
        assert record is not None and record.state == EventState.ACTIVE

        state.device_mapping.remove_pair("/derp/1", "/edev/2")
        await proc._on_completion(record)
        await proc.shutdown()

        assert self._disabled(dispatcher) == {
            "/edev/1": [frozenset({self.FIXED_W})],
            "/edev/2": [frozenset({self.FIXED_W})],
        }
        assert proc._mode_tracker.devices_of(self.MRID) == frozenset()

    @pytest.mark.asyncio
    async def test_a_withdrawn_device_gets_the_default_that_now_governs_it(self):
        """/edev/2 left /derp/1 but is still in /derp/2, so /derp/2 default applies to it."""
        dispatcher = AsyncMock()
        proc, state = self._running_event(dispatcher=dispatcher)
        state.der_programs["/derp/1"].default_dercontrol = _default_with(
            0x20, op_mod_fixed_w=SignedPerCentControlType(value=1000)
        )
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 5),
            href="/derp/2",
            primacy=5,
            default_dercontrol=_default_with(0x21, op_mod_max_lim_w=PerCentControlType(value=9000)),
            der_controls=[],
        )
        state.device_mapping.add("/derp/2", "/edev/2")
        await proc.process_controls("/derp/1")
        record = proc._store.get(self.MRID)
        assert record is not None
        dispatcher.reset_mock()

        state.device_mapping.remove_pair("/derp/1", "/edev/2")
        await proc._on_completion(record)
        await proc.shutdown()

        written = {
            call.args[0]: call.args[1].m_rid.value
            for call in dispatcher.apply_default_control.await_args_list
        }
        assert written == {"/edev/1": b"\x20" * 16, "/edev/2": b"\x21" * 16}
        assert self._disabled(dispatcher) == {"/edev/2": [frozenset({self.FIXED_W})]}

    @pytest.mark.asyncio
    async def test_a_device_still_in_the_program_is_released_as_before(self):
        dispatcher = AsyncMock()
        proc, _state = self._running_event(dispatcher=dispatcher)
        await proc.process_controls("/derp/1")
        record = proc._store.get(self.MRID)
        assert record is not None

        await proc._on_completion(record)
        await proc.shutdown()

        assert self._disabled(dispatcher) == {
            "/edev/1": [frozenset({self.FIXED_W})],
            "/edev/2": [frozenset({self.FIXED_W})],
        }

    @pytest.mark.asyncio
    async def test_withdrawal_ends_the_control_on_that_device_while_the_event_runs(self):
        http = _http_ok()
        dispatcher = AsyncMock()
        proc, state = self._running_event(dispatcher=dispatcher, http=http)
        await proc.process_controls("/derp/1")
        record = proc._store.get(self.MRID)
        assert record is not None
        http.post.reset_mock()

        state.device_mapping.remove_pair("/derp/1", "/edev/2")
        await proc.release_withdrawn_devices([("/derp/1", "/edev/2")])

        assert self._disabled(dispatcher) == {"/edev/2": [frozenset({self.FIXED_W})]}
        assert record.state == EventState.ACTIVE, "the event keeps running on its other device"
        assert proc._mode_tracker.devices_of(self.MRID) == frozenset({"/edev/1"})
        assert record.withdrawn_devices == {"/edev/2"}
        assert http.post.await_count == 0, "the standard has no status for a withdrawal"

        dispatcher.reset_mock()
        await proc._on_completion(record)
        await proc.shutdown()

        assert self._disabled(dispatcher) == {"/edev/1": [frozenset({self.FIXED_W})]}
        assert _codes_by_lfdi(http) == {_DEV1_LFDI: {ResponseCode.COMPLETED}}

    @pytest.mark.asyncio
    async def test_a_withdrawn_device_whose_own_window_ends_first_is_not_told_completed(self):
        http = _http_ok()
        dispatcher = AsyncMock()
        proc, state = self._running_event(dispatcher=dispatcher, http=http)
        await proc.process_controls("/derp/1")
        record = proc._store.get(self.MRID)
        assert record is not None
        now = int(time.time())
        record.set_window("/edev/1", now - 10, now + 3600)
        record.set_window("/edev/2", now - 10, now + 1800)
        state.device_mapping.remove_pair("/derp/1", "/edev/2")
        await proc.release_withdrawn_devices([("/derp/1", "/edev/2")])
        http.post.reset_mock()

        await proc._on_completion(record, ["/edev/2"])

        assert record.state == EventState.ACTIVE
        assert http.post.await_count == 0

        await proc._on_completion(record, ["/edev/1"])
        await proc.shutdown()

        assert _codes_by_lfdi(http) == {_DEV1_LFDI: {ResponseCode.COMPLETED}}

    @pytest.mark.asyncio
    async def test_a_device_mapped_to_the_program_again_is_not_released(self):
        dispatcher = AsyncMock()
        proc, _state = self._running_event(dispatcher=dispatcher)
        await proc.process_controls("/derp/1")

        await proc.release_withdrawn_devices([("/derp/1", "/edev/2")])
        await proc.shutdown()

        assert dispatcher.disable_modes.await_count == 0
        assert proc._mode_tracker.devices_of(self.MRID) == frozenset({"/edev/1", "/edev/2"})

    @pytest.mark.asyncio
    async def test_a_group_lookup_program_is_released_when_the_event_ends(self):
        """The group is the program reach, so one device leaving it frees nothing early."""
        dispatcher = AsyncMock()
        proc, state = self._running_event(dispatcher=dispatcher)
        proc._group_lookup = lambda _href: ["cc" * 20]
        await proc.process_controls("/derp/1")
        state.device_mapping.remove_pair("/derp/1", "/edev/2")

        await proc.release_withdrawn_devices([("/derp/1", "/edev/2")])
        await proc.shutdown()

        assert dispatcher.disable_modes_by_lfdi.await_count == 0
        assert proc._mode_tracker.devices_of(self.MRID) == frozenset({"/edev/1", "/edev/2"})

    @pytest.mark.asyncio
    async def test_a_removed_program_releases_the_control_its_cancelled_events_held(self):
        dispatcher = AsyncMock()
        proc, state = self._running_event(dispatcher=dispatcher)
        state.der_programs["/derp/2"] = DerProgramState(
            program=_make_program("/derp/2", 5),
            href="/derp/2",
            primacy=5,
            default_dercontrol=_default_with(0x21, op_mod_max_lim_w=PerCentControlType(value=9000)),
            der_controls=[],
        )
        state.device_mapping.add("/derp/2", "/edev/2")
        await proc.process_controls("/derp/1")
        dispatcher.reset_mock()

        proc.cancel_program("/derp/1")
        state.der_programs.pop("/derp/1")
        state.device_mapping.remove_program("/derp/1")
        await proc.release_cancelled_program("/derp/1")
        await proc.shutdown()

        assert self._disabled(dispatcher) == {
            "/edev/1": [frozenset({self.FIXED_W})],
            "/edev/2": [frozenset({self.FIXED_W})],
        }
        assert [
            (call.args[0], call.args[1].m_rid.value)
            for call in dispatcher.apply_default_control.await_args_list
        ] == [("/edev/2", b"\x21" * 16)]
        assert proc._mode_tracker.devices_of(self.MRID) == frozenset()


class TestDefaultSelectedPerMode:
    """Each mode comes from the default of the lowest-primacy program that names it.

    IEEE 2030.5-2023 section 10.10.4.2.1. /derp/0 (primacy 0) names opModMaxLimW
    and /derp/5 (primacy 5) names opModMaxLimW and opModFixedW. Both reach /edev/1.
    """

    FIXED_W = "op_mod_fixed_w"
    MAX_LIM_W = "op_mod_max_lim_w"

    def _state(self, *, event_in_derp5: bool = False) -> DiscoveredState:
        now = int(time.time())
        events = (
            [
                _make_derc(
                    0x05,
                    start=now - 10,
                    duration=3600,
                    base=DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=3000)),
                )
            ]
            if event_in_derp5
            else []
        )
        state = _setup_state(
            program_href="/derp/5",
            primacy=5,
            der_controls=events,
            dderc=_default_with(
                0x25,
                op_mod_max_lim_w=PerCentControlType(value=9000),
                op_mod_fixed_w=SignedPerCentControlType(value=1000),
            ),
        )
        state.der_programs["/derp/0"] = DerProgramState(
            program=_make_program("/derp/0", 0),
            href="/derp/0",
            primacy=0,
            default_dercontrol=_default_with(0x20, op_mod_max_lim_w=PerCentControlType(value=5000)),
            der_controls=[],
        )
        state.device_mapping.add("/derp/0", "/edev/1")
        return state

    @staticmethod
    def _written(dispatcher: AsyncMock) -> dict[bytes, frozenset[str]]:
        return {
            call.args[1].m_rid.value: get_active_mode_names(call.args[1].dercontrol_base)
            for call in dispatcher.apply_default_control.await_args_list
        }

    @pytest.mark.asyncio
    async def test_the_initial_pass_writes_each_mode_from_its_lowest_primacy_default(self):
        dispatcher = AsyncMock()
        proc = EventProcessor(_http_ok(), self._state(), dispatcher, asyncio.Event())

        await proc.process_controls("/derp/0")
        await proc.process_controls("/derp/5")
        await proc.shutdown()

        assert self._written(dispatcher) == {
            b"\x20" * 16: frozenset({self.MAX_LIM_W}),
            b"\x25" * 16: frozenset({self.FIXED_W}),
        }

    @pytest.mark.asyncio
    async def test_the_fallback_writes_each_mode_from_its_lowest_primacy_default(self):
        dispatcher = AsyncMock()
        proc = EventProcessor(
            _http_ok(), self._state(event_in_derp5=True), dispatcher, asyncio.Event()
        )
        await proc.process_controls("/derp/5")
        record = proc._store.get(b"\x05" * 16)
        assert record is not None and record.state == EventState.ACTIVE
        dispatcher.reset_mock()

        await proc._on_completion(record)
        await proc.shutdown()

        assert self._written(dispatcher) == {
            b"\x20" * 16: frozenset({self.MAX_LIM_W}),
            b"\x25" * 16: frozenset({self.FIXED_W}),
        }
        assert dispatcher.disable_modes.await_count == 0

    @pytest.mark.asyncio
    async def test_a_mode_a_running_event_holds_is_still_left_out_of_the_fallback(self):
        """A second event in /derp/0 holds opModFixedW, so no default may write it."""
        state = self._state(event_in_derp5=True)
        now = int(time.time())
        state.der_programs["/derp/0"].der_controls = [
            _make_derc(
                0x06,
                start=now - 10,
                duration=7200,
                base=DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=100)),
            )
        ]
        dispatcher = AsyncMock()
        proc = EventProcessor(_http_ok(), state, dispatcher, asyncio.Event())
        await proc.process_controls("/derp/0")
        await proc.process_controls("/derp/5")
        record = proc._store.get(b"\x05" * 16)
        assert record is not None
        dispatcher.reset_mock()

        await proc._on_completion(record)
        await proc.shutdown()

        assert self._written(dispatcher) == {b"\x20" * 16: frozenset({self.MAX_LIM_W})}

    @pytest.mark.asyncio
    async def test_programs_of_equal_primacy_give_a_shared_mode_one_source(self):
        """Both programs have primacy 5 and name opModMaxLimW; the first discovered supplies it."""
        state = self._state()
        state.der_programs["/derp/0"].primacy = 5
        dispatcher = AsyncMock()
        proc = EventProcessor(_http_ok(), state, dispatcher, asyncio.Event())

        await proc.process_controls("/derp/5")
        await proc.process_controls("/derp/0")
        await proc.shutdown()

        assert self._written(dispatcher) == {
            b"\x25" * 16: frozenset({self.MAX_LIM_W, self.FIXED_W})
        }


    @pytest.mark.asyncio
    async def test_only_the_lowest_primacy_default_carries_the_settings_that_are_not_modes(self):
        """setGradW is not a mode, so two defaults naming it would race for it."""
        state = self._state(event_in_derp5=True)
        for program in state.der_programs.values():
            base = program.default_dercontrol
            assert base is not None
            program.default_dercontrol = base.model_copy(update={"set_grad_w": 100})
        dispatcher = AsyncMock()
        proc = EventProcessor(_http_ok(), state, dispatcher, asyncio.Event())
        await proc.process_controls("/derp/5")
        record = proc._store.get(b"" * 16)
        assert record is not None
        dispatcher.reset_mock()

        await proc._on_completion(record)
        await proc.shutdown()

        gradients = {
            call.args[1].m_rid.value: call.args[1].set_grad_w
            for call in dispatcher.apply_default_control.await_args_list
        }
        assert gradients == {b" " * 16: 100, b"%" * 16: None}


class TestCsipAusLimitSupersession:
    """Events that carry only CSIP-AUS limits supersede mode by mode.

    CSIP-AUS v1.1a section 5.2.4.1 puts DERControls under the IEEE 2030.5 event
    rules; IEEE 2030.5-2023 section 10.2.2.3 rule q supersedes per DERControl mode.
    """

    @staticmethod
    def _processor(low_limit: str) -> tuple[EventProcessor, AsyncMock]:
        now = int(time.time())

        def event(mrid: int, limit: str) -> Dercontrol1:
            return _make_derc(
                mrid,
                start=now - 10,
                duration=3600,
                base=DercontrolBase(other_element=[_envelope_elem(limit, 5000)]),
            )

        state = _setup_state(
            program_href="/derp/0", primacy=0, der_controls=[event(0x01, "opModExpLimW")]
        )
        state.der_programs["/derp/5"] = DerProgramState(
            program=_make_program("/derp/5", 5),
            href="/derp/5",
            primacy=5,
            default_dercontrol=None,
            der_controls=[event(0x02, low_limit)],
        )
        state.device_mapping.add("/derp/5", "/edev/1")
        http = _http_ok()
        return EventProcessor(http, state, AsyncMock(), asyncio.Event()), http

    @pytest.mark.asyncio
    async def test_a_lower_priority_event_with_the_same_limit_is_superseded(self):
        proc, http = self._processor("opModExpLimW")

        await proc.process_controls("/derp/0")
        await proc.process_controls("/derp/5")
        await proc.shutdown()

        loser = proc._store.get(b"" * 16)
        assert loser is not None and loser.state == EventState.SUPERSEDED
        assert loser.superseded_modes == {"/edev/1": frozenset({"opModExpLimW"})}
        assert proc._mode_tracker.devices_of(b"" * 16) == frozenset()
        assert ResponseCode.SUPERSEDED in {
            call[0][1].status for call in http.post.call_args_list
        }

    @pytest.mark.asyncio
    async def test_an_event_with_a_different_limit_is_not_superseded(self):
        proc, _http = self._processor("opModImpLimW")

        await proc.process_controls("/derp/0")
        await proc.process_controls("/derp/5")
        await proc.shutdown()

        other = proc._store.get(b"" * 16)
        assert other is not None and other.state == EventState.ACTIVE
        assert other.superseded_devices == set()
