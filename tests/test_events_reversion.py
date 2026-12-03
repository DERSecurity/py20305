"""A mode no event or default governs reverts to the device's own setting.

IEEE 2030.5-2023 §10.10.4.2.1 manages a mode with no active DERControl by the
DefaultDERControl of the highest-priority program that names it. The CSIP
implementation guide §4.4.2 settles the case where no default names it: "In the
absence of scheduled controls, DERs SHALL revert to a default control setting
specified by interconnection tariffs, the utility Interconnection Handbook or as
specified by the last DefaultDERControl."

These tests pin two consequences:

- An event's modes are withdrawn when it ends and no default names them,
  connect and energize included, so a device an event disconnected does not
  stay disconnected.
- A value the server removes from a DefaultDERControl stops at once: the mode
  falls to the next program's default that names it, or is withdrawn. The
  removal is answered with Table 31 status 6 when the default's
  responseRequired asks for it.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from py20305.client.state import DerProgramState, DiscoveredState, EndDeviceState
from py20305.connectors.base import BaseConnector
from py20305.connectors.dispatcher import ConnectorDispatcher
from py20305.events.processor import EventProcessor
from py20305.events.response import ResponseCode
from py20305.models.sep.sep import (
    DateTimeInterval,
    DefaultDercontrol,
    DefaultDercontrolResponse,
    Dercontrol1,
    DercontrolBase,
    Derprogram1,
    EndDevice1,
    EventStatus,
    MRidtype,
    OneHourRangeType,
    PerCentControlType,
    PrimacyType,
    Sfditype,
    SignedPerCentControlType,
    TimeType,
)
from py20305.server_profile import Edition, ServerProfile

LFDI = "aa" * 20
DEVICE = "/edev/1"


class _Recorder(BaseConnector):
    """Record every connect, energize, fixed-W and max-W call, in order."""

    connector_name = "recorder"

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def update_op_mod_connect(self, params):
        self.calls.append(("connect", dict(params)))

    async def update_op_mod_energize(self, params):
        self.calls.append(("energize", dict(params)))

    async def update_op_mod_fixed_w(self, params):
        self.calls.append(("fixed_w", dict(params)))

    async def update_op_mod_max_lim_w(self, params):
        self.calls.append(("max_lim_w", dict(params)))

    def of(self, name: str) -> list[dict[str, Any]]:
        return [params for called, params in self.calls if called == name]


def _dispatcher(connector: BaseConnector) -> ConnectorDispatcher:
    registry = Mock()

    def get_connector(key: str):
        if key.lower() != LFDI:
            return None
        proxy = Mock()
        proxy.aresolve = AsyncMock(return_value=connector)
        return proxy

    registry.get_connector.side_effect = get_connector
    return ConnectorDispatcher(registry, lfdi_resolver=lambda _href: LFDI)


def _control(base: DercontrolBase, *, status: int = 0) -> Dercontrol1:
    now = int(time.time())
    return Dercontrol1(
        m_rid=MRidtype(value=b"\x01" * 16),
        creation_time=TimeType(value=now - 20),
        event_status=EventStatus(
            current_status=status, date_time=TimeType(value=now), potentially_superseded=False
        ),
        interval=DateTimeInterval(duration=3600, start=TimeType(value=now - 10)),
        dercontrol_base=base,
        response_required=b"\x07",
        reply_to="/rsps/0/rsp",
    )


def _default(
    base: DercontrolBase,
    *,
    mrid: bytes = b"\x20" * 16,
    response_required: bytes | None = None,
    reply_to: str | None = None,
) -> DefaultDercontrol:
    extra: dict[str, Any] = {}
    if response_required is not None:
        extra["response_required"] = response_required
    if reply_to is not None:
        extra["reply_to"] = reply_to
    return DefaultDercontrol(m_rid=MRidtype(value=mrid), dercontrol_base=base, **extra)


def _program(
    href: str, primacy: int, default: DefaultDercontrol | None, controls: list[Dercontrol1]
) -> DerProgramState:
    return DerProgramState(
        program=Derprogram1(
            m_rid=MRidtype(value=href.encode().ljust(16, b"\x00")[:16]),
            primacy=PrimacyType(value=primacy),
        ),
        href=href,
        primacy=primacy,
        default_dercontrol=default,
        der_controls=controls,
        der_controls_complete=True,
    )


def _state(*programs: DerProgramState) -> DiscoveredState:
    state = DiscoveredState()
    for program in programs:
        state.der_programs[program.href] = program
        state.device_mapping.add(program.href, DEVICE)
    state.end_devices[DEVICE] = EndDeviceState(
        device=EndDevice1(
            m_rid=MRidtype(value=b"\x30" * 16),
            s_fdi=Sfditype(value=0),
            changed_time=TimeType(value=0),
        ),
        href=DEVICE,
        lfdi=bytes.fromhex(LFDI),
    )
    return state


def _http() -> AsyncMock:
    http = AsyncMock()
    http.profile = ServerProfile(base=Edition.E2023)
    http.post = AsyncMock(return_value=None)
    return http


def _processor(state: DiscoveredState, connector: BaseConnector, http: AsyncMock) -> EventProcessor:
    return EventProcessor(http, state, _dispatcher(connector), asyncio.Event())


class TestEventEndWithdrawsConnect:
    @pytest.mark.asyncio
    async def test_withdrawing_connect_and_energize_reaches_the_connector(self) -> None:
        connector = _Recorder()
        dispatcher = _dispatcher(connector)

        await dispatcher.disable_modes(DEVICE, frozenset({"op_mod_connect", "op_mod_energize"}))

        assert connector.of("connect") == [{"enabled": False}]
        assert connector.of("energize") == [{"enabled": False}]

    @pytest.mark.asyncio
    async def test_a_cancelled_disconnect_event_with_no_default_withdraws_connect(self) -> None:
        connector = _Recorder()
        program = _program("/derp/1", 0, None, [_control(DercontrolBase(op_mod_connect=False))])
        processor = _processor(_state(program), connector, _http())

        await processor.process_controls("/derp/1")
        assert connector.of("connect") == [{"enabled": True, "value": False}]

        program.der_controls = [_control(DercontrolBase(op_mod_connect=False), status=2)]
        await processor.process_controls("/derp/1")
        await processor.shutdown()

        assert connector.of("connect")[-1] == {"enabled": False}

    @pytest.mark.asyncio
    async def test_a_default_naming_connect_governs_instead_of_a_withdrawal(self) -> None:
        connector = _Recorder()
        program = _program(
            "/derp/1",
            0,
            _default(DercontrolBase(op_mod_connect=True)),
            [_control(DercontrolBase(op_mod_connect=False))],
        )
        processor = _processor(_state(program), connector, _http())

        await processor.process_controls("/derp/1")
        program.der_controls = [_control(DercontrolBase(op_mod_connect=False), status=2)]
        await processor.process_controls("/derp/1")
        await processor.shutdown()

        assert connector.of("connect")[-1] == {"enabled": True, "value": True}
        assert {"enabled": False} not in connector.of("connect")

    @pytest.mark.asyncio
    async def test_an_event_end_waits_for_a_default_release_in_flight(self) -> None:
        """The fallback of an ended event waits while a release of removed
        default values holds the default-write lock, so the release cannot
        withdraw a mode after the fallback restored it."""
        connector = _Recorder()
        program = _program("/derp/1", 0, None, [_control(DercontrolBase(op_mod_connect=False))])
        processor = _processor(_state(program), connector, _http())
        await processor.process_controls("/derp/1")

        program.der_controls = [_control(DercontrolBase(op_mod_connect=False), status=2)]
        async with processor._default_writes:
            task = asyncio.create_task(processor.process_controls("/derp/1"))
            for _ in range(50):
                await asyncio.sleep(0)
            assert {"enabled": False} not in connector.of("connect")
        await task
        await processor.shutdown()

        assert connector.of("connect")[-1] == {"enabled": False}


def _responses(http: AsyncMock) -> list[DefaultDercontrolResponse]:
    return [
        call.args[1]
        for call in http.post.await_args_list
        if isinstance(call.args[1], DefaultDercontrolResponse)
    ]


class TestRemovedDefaultValue:
    @pytest.mark.asyncio
    async def test_a_value_removed_from_the_default_is_withdrawn_at_once(self) -> None:
        connector = _Recorder()
        default = _default(
            DercontrolBase(
                op_mod_fixed_w=SignedPerCentControlType(value=2500),
                op_mod_max_lim_w=PerCentControlType(value=8000),
            )
        )
        program = _program("/derp/1", 0, default, [])
        processor = _processor(_state(program), connector, _http())

        await processor.process_controls("/derp/1")
        assert connector.of("fixed_w")[-1]["enabled"] is True

        program.default_dercontrol = _default(
            DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=8000))
        )
        await processor.process_controls("/derp/1")
        await processor.shutdown()

        assert connector.of("fixed_w")[-1] == {"enabled": False}
        assert {"enabled": False} not in connector.of("max_lim_w")

    @pytest.mark.asyncio
    async def test_a_removed_default_withdraws_every_mode_it_applied(self) -> None:
        connector = _Recorder()
        program = _program(
            "/derp/1",
            0,
            _default(DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))),
            [],
        )
        processor = _processor(_state(program), connector, _http())

        await processor.process_controls("/derp/1")
        program.default_dercontrol = None
        await processor.process_controls("/derp/1")
        await processor.shutdown()

        assert connector.of("fixed_w")[-1] == {"enabled": False}

    @pytest.mark.asyncio
    async def test_a_default_that_could_not_be_read_releases_nothing(self) -> None:
        connector = _Recorder()
        program = _program(
            "/derp/1",
            0,
            _default(DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))),
            [],
        )
        processor = _processor(_state(program), connector, _http())

        await processor.process_controls("/derp/1")
        # A rediscovery rebuilt the program and the default did not parse.
        program.default_dercontrol = None
        program.default_dercontrol_unread = True
        await processor.process_controls("/derp/1")
        assert {"enabled": False} not in connector.of("fixed_w")

        # The next read succeeds with the same default: still nothing released.
        program.default_dercontrol = _default(
            DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))
        )
        program.default_dercontrol_unread = False
        await processor.process_controls("/derp/1")
        await processor.shutdown()

        assert {"enabled": False} not in connector.of("fixed_w")

    @pytest.mark.asyncio
    async def test_a_removed_value_falls_to_the_next_programs_default(self) -> None:
        connector = _Recorder()
        first = _program(
            "/derp/1",
            0,
            _default(DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))),
            [],
        )
        second = _program(
            "/derp/2",
            1,
            _default(
                DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=4000)),
                mrid=b"\x21" * 16,
            ),
            [],
        )
        processor = _processor(_state(first, second), connector, _http())

        await processor.process_controls("/derp/1")
        await processor.process_controls("/derp/2")
        assert connector.of("fixed_w")[-1] == {"enabled": True, "value": 2500}

        first.default_dercontrol = None
        await processor.process_controls("/derp/1")
        await processor.shutdown()

        assert connector.of("fixed_w")[-1] == {"enabled": True, "value": 4000}
        assert {"enabled": False} not in connector.of("fixed_w")

    @pytest.mark.asyncio
    async def test_a_value_an_event_holds_is_left_to_the_event(self) -> None:
        connector = _Recorder()
        program = _program(
            "/derp/1",
            0,
            _default(DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))),
            [],
        )
        processor = _processor(_state(program), connector, _http())

        await processor.process_controls("/derp/1")
        program.der_controls = [
            _control(DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=6000)))
        ]
        await processor.process_controls("/derp/1")
        assert connector.of("fixed_w")[-1] == {"enabled": True, "value": 6000}

        program.default_dercontrol = None
        await processor.process_controls("/derp/1")

        assert connector.of("fixed_w")[-1] == {"enabled": True, "value": 6000}
        await processor.shutdown()

    @pytest.mark.asyncio
    async def test_the_removal_is_answered_cancelled_when_asked_for(self) -> None:
        connector = _Recorder()
        http = _http()
        program = _program(
            "/derp/1",
            0,
            _default(
                DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500)),
                # Bit 1, specific responses: Table 31 puts status 6 under it.
                response_required=b"\x02",
                reply_to="/rsps/1/rsp",
            ),
            [],
        )
        processor = _processor(_state(program), connector, http)

        await processor.process_controls("/derp/1")
        program.default_dercontrol = None
        await processor.process_controls("/derp/1")
        await processor.shutdown()

        responses = _responses(http)
        assert [r.status for r in responses] == [ResponseCode.CANCELLED.value]
        assert responses[0].subject.value == b"\x20" * 16
        assert responses[0].end_device_lfdi == bytes.fromhex(LFDI)
        assert http.post.await_args_list[-1].args[0] == "/rsps/1/rsp"

    @pytest.mark.asyncio
    async def test_the_removal_is_not_answered_without_response_required(self) -> None:
        connector = _Recorder()
        http = _http()
        program = _program(
            "/derp/1",
            0,
            _default(
                DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500)),
                reply_to="/rsps/1/rsp",
            ),
            [],
        )
        processor = _processor(_state(program), connector, http)

        await processor.process_controls("/derp/1")
        program.default_dercontrol = None
        await processor.process_controls("/derp/1")
        await processor.shutdown()

        assert _responses(http) == []

    @pytest.mark.asyncio
    async def test_an_unchanged_default_is_not_withdrawn_or_answered(self) -> None:
        connector = _Recorder()
        http = _http()
        default = _default(
            DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500)),
            response_required=b"\x02",
            reply_to="/rsps/1/rsp",
        )
        program = _program("/derp/1", 0, default, [])
        processor = _processor(_state(program), connector, http)

        await processor.process_controls("/derp/1")
        await processor.process_controls("/derp/1")
        await processor.shutdown()

        assert {"enabled": False} not in connector.of("fixed_w")
        assert _responses(http) == []


class _FailsOnce(_Recorder):
    """Fail the first withdrawal of fixed W, then accept every call."""

    def __init__(self) -> None:
        super().__init__()
        self.failed = False

    async def update_op_mod_fixed_w(self, params):
        if params == {"enabled": False} and not self.failed:
            self.failed = True
            raise RuntimeError("device busy")
        await super().update_op_mod_fixed_w(params)


class TestRemovalIsSettled:
    @pytest.mark.asyncio
    async def test_a_failed_withdrawal_is_tried_again_on_the_next_pass(self) -> None:
        connector = _FailsOnce()
        http = _http()
        program = _program(
            "/derp/1",
            0,
            _default(
                DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500)),
                response_required=b"\x02",
                reply_to="/rsps/1/rsp",
            ),
            [],
        )
        processor = _processor(_state(program), connector, http)

        await processor.process_controls("/derp/1")
        program.default_dercontrol = None
        await processor.process_controls("/derp/1")
        assert connector.failed
        assert connector.of("fixed_w")[-1] == {"enabled": True, "value": 2500}
        assert _responses(http) == []

        await processor.process_controls("/derp/1")
        await processor.shutdown()

        assert connector.of("fixed_w")[-1] == {"enabled": False}
        assert [r.status for r in _responses(http)] == [ResponseCode.CANCELLED.value]

    @pytest.mark.asyncio
    async def test_a_failed_response_is_posted_on_the_next_pass(self) -> None:
        connector = _Recorder()
        http = _http()
        program = _program(
            "/derp/1",
            0,
            _default(
                DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500)),
                response_required=b"\x02",
                reply_to="/rsps/1/rsp",
            ),
            [],
        )
        processor = _processor(_state(program), connector, http)

        await processor.process_controls("/derp/1")
        program.default_dercontrol = None
        http.post = AsyncMock(side_effect=RuntimeError("server busy"))
        await processor.process_controls("/derp/1")
        http.post = AsyncMock(return_value=None)
        await processor.process_controls("/derp/1")
        await processor.shutdown()

        assert [r.status for r in _responses(http)] == [ResponseCode.CANCELLED.value]

    @pytest.mark.asyncio
    async def test_each_removal_from_one_default_is_answered(self) -> None:
        connector = _Recorder()
        http = _http()

        def default(base: DercontrolBase) -> DefaultDercontrol:
            return _default(base, response_required=b"\x02", reply_to="/rsps/1/rsp")

        program = _program(
            "/derp/1",
            0,
            default(
                DercontrolBase(
                    op_mod_fixed_w=SignedPerCentControlType(value=2500),
                    op_mod_max_lim_w=PerCentControlType(value=8000),
                )
            ),
            [],
        )
        processor = _processor(_state(program), connector, http)

        await processor.process_controls("/derp/1")
        program.default_dercontrol = default(
            DercontrolBase(op_mod_max_lim_w=PerCentControlType(value=8000))
        )
        await processor.process_controls("/derp/1")
        program.default_dercontrol = default(DercontrolBase())
        await processor.process_controls("/derp/1")
        await processor.shutdown()

        responses = _responses(http)
        assert [r.status for r in responses] == [ResponseCode.CANCELLED.value] * 2
        assert responses[0].modes_responded != responses[1].modes_responded


class TestRemovedDefaultOwnership:
    @pytest.mark.asyncio
    async def test_a_default_that_returns_unchanged_is_applied_again(self) -> None:
        connector = _Recorder()

        def default() -> DefaultDercontrol:
            return _default(DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500)))

        program = _program("/derp/1", 0, default(), [])
        processor = _processor(_state(program), connector, _http())

        await processor.process_controls("/derp/1")
        program.default_dercontrol = None
        await processor.process_controls("/derp/1")
        assert connector.of("fixed_w")[-1] == {"enabled": False}

        program.default_dercontrol = default()
        await processor.process_controls("/derp/1")
        await processor.shutdown()

        assert connector.of("fixed_w")[-1] == {"enabled": True, "value": 2500}


class _Settings(_Recorder):
    """Also record the setGradW setting a default carries."""

    async def update_set_grad_w(self, params):
        self.calls.append(("set_grad_w", dict(params)))


def _group_processor(
    state: DiscoveredState, connector: BaseConnector, http: AsyncMock, groups: dict[str, list[str]]
) -> EventProcessor:
    return EventProcessor(
        http,
        state,
        _dispatcher(connector),
        asyncio.Event(),
        group_lookup=lambda program: groups.get(program),
    )


class TestRemovalOwnership:
    @pytest.mark.asyncio
    async def test_an_unread_default_still_governs_at_an_event_end(self) -> None:
        connector = _Recorder()
        program = _program(
            "/derp/1",
            0,
            _default(DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))),
            [_control(DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=6000)))],
        )
        processor = _processor(_state(program), connector, _http())

        await processor.process_controls("/derp/1")
        assert connector.of("fixed_w")[-1] == {"enabled": True, "value": 6000}
        # A rediscovery rebuilt the program and its default did not parse.
        program.default_dercontrol = None
        program.default_dercontrol_unread = True
        program.der_controls = [
            _control(DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=6000)), status=2)
        ]
        await processor.process_controls("/derp/1")
        await processor.shutdown()

        assert connector.of("fixed_w")[-1] == {"enabled": True, "value": 2500}

    @pytest.mark.asyncio
    async def test_an_event_in_its_wind_down_keeps_its_mode(self) -> None:
        connector = _Recorder()
        control = _control(DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=6000)))
        control.randomize_duration = OneHourRangeType(value=600)
        program = _program(
            "/derp/1",
            0,
            _default(DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))),
            [control],
        )
        processor = _processor(_state(program), connector, _http())

        await processor.process_controls("/derp/1")
        cancelled = control.model_copy(
            update={
                "event_status": EventStatus(
                    current_status=2,
                    date_time=TimeType(value=int(time.time())),
                    potentially_superseded=False,
                )
            }
        )
        program.der_controls = [cancelled]
        await processor.process_controls("/derp/1")
        program.default_dercontrol = None
        await processor.process_controls("/derp/1")

        assert {"enabled": False} not in connector.of("fixed_w")
        await processor.shutdown()

    @pytest.mark.asyncio
    async def test_the_lead_fallback_default_keeps_its_settings(self) -> None:
        connector = _Settings()
        first = _program(
            "/derp/1",
            0,
            _default(DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))),
            [],
        )
        second_default = _default(
            DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=4000)),
            mrid=b"\x21" * 16,
        ).model_copy(update={"set_grad_w": 500})
        second = _program("/derp/2", 1, second_default, [])
        processor = _processor(_state(first, second), connector, _http())

        await processor.process_controls("/derp/1")
        await processor.process_controls("/derp/2")
        connector.calls.clear()

        first.default_dercontrol = None
        await processor.process_controls("/derp/1")
        await processor.process_controls("/derp/2")
        await processor.shutdown()

        assert connector.of("fixed_w")[-1] == {"enabled": True, "value": 4000}
        assert connector.of("set_grad_w") == [{"enabled": True, "value": 500}]

    @pytest.mark.asyncio
    async def test_a_lower_default_that_never_governed_is_not_answered(self) -> None:
        connector = _Recorder()
        http = _http()

        def default(mrid: bytes, reply: str) -> DefaultDercontrol:
            return _default(
                DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500)),
                mrid=mrid,
                response_required=b"\x02",
                reply_to=reply,
            )

        first = _program("/derp/1", 0, default(b"\x20" * 16, "/rsps/1/rsp"), [])
        second = _program("/derp/2", 1, default(b"\x21" * 16, "/rsps/2/rsp"), [])
        processor = _processor(_state(first, second), connector, http)

        await processor.process_controls("/derp/1")
        await processor.process_controls("/derp/2")
        first.default_dercontrol = None
        second.default_dercontrol = None
        await processor.process_controls("/derp/1")
        await processor.process_controls("/derp/2")
        await processor.shutdown()

        responses = _responses(http)
        assert [r.subject.value for r in responses] == [b"\x20" * 16]

    @pytest.mark.asyncio
    async def test_a_group_withdrawal_keeps_a_mode_another_device_still_has(self) -> None:
        connector = _Recorder()
        lower = _program(
            "/derp/1",
            1,
            _default(DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))),
            [],
        )
        higher = _program(
            "/derp/0",
            0,
            _default(
                DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=4000)),
                mrid=b"\x21" * 16,
            ),
            [],
        )
        state = _state(lower)
        state.der_programs["/derp/0"] = higher
        state.end_devices["/edev/2"] = EndDeviceState(
            device=EndDevice1(
                m_rid=MRidtype(value=b"\x31" * 16),
                s_fdi=Sfditype(value=1),
                changed_time=TimeType(value=0),
            ),
            href="/edev/2",
            lfdi=bytes.fromhex("bb" * 20),
        )
        state.device_mapping.add("/derp/1", "/edev/2")
        state.device_mapping.add("/derp/0", "/edev/2")
        processor = _group_processor(state, connector, _http(), {"/derp/1": [LFDI]})

        await processor.process_controls("/derp/1")
        lower.default_dercontrol = None
        await processor.process_controls("/derp/1")
        await processor.shutdown()

        assert {"enabled": False} not in connector.of("fixed_w")

    @pytest.mark.asyncio
    async def test_a_refused_withdrawal_stays_pending(self) -> None:
        connector = _Recorder()
        http = _http()
        program = _program(
            "/derp/1",
            0,
            _default(
                DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500)),
                response_required=b"\x02",
                reply_to="/rsps/1/rsp",
            ),
            [],
        )
        processor = _processor(_state(program), connector, http)
        await processor.process_controls("/derp/1")

        refusing = AsyncMock(side_effect=[False, True])
        processor._dispatcher.disable_modes = refusing  # type: ignore[method-assign]
        program.default_dercontrol = None
        await processor.process_controls("/derp/1")
        assert _responses(http) == []

        await processor.process_controls("/derp/1")
        await processor.shutdown()

        assert refusing.await_count == 2
        assert [r.status for r in _responses(http)] == [ResponseCode.CANCELLED.value]


class TestRemovalRetries:
    @pytest.mark.asyncio
    async def test_a_removed_program_still_retries_a_failed_withdrawal(self) -> None:
        connector = _FailsOnce()
        program = _program(
            "/derp/1",
            0,
            _default(DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))),
            [],
        )
        state = _state(program)
        processor = _processor(state, connector, _http())

        await processor.process_controls("/derp/1")
        program.default_dercontrol = None
        await processor.process_controls("/derp/1")
        assert connector.failed
        assert connector.of("fixed_w")[-1] == {"enabled": True, "value": 2500}

        # The server then removes the whole program.
        processor.cancel_program("/derp/1")
        del state.der_programs["/derp/1"]
        await processor.release_cancelled_program("/derp/1")
        await processor.shutdown()

        assert connector.of("fixed_w")[-1] == {"enabled": False}

    @pytest.mark.asyncio
    async def test_a_release_is_retried_after_the_last_program_is_gone(self) -> None:
        class _FailsTwice(_Recorder):
            def __init__(self) -> None:
                super().__init__()
                self.failures = 0

            async def update_op_mod_fixed_w(self, params):
                if params == {"enabled": False} and self.failures < 2:
                    self.failures += 1
                    raise RuntimeError("device busy")
                await super().update_op_mod_fixed_w(params)

        connector = _FailsTwice()
        program = _program(
            "/derp/1",
            0,
            _default(DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))),
            [],
        )
        state = _state(program)
        processor = _processor(state, connector, _http())

        await processor.process_controls("/derp/1")
        program.default_dercontrol = None
        await processor.process_controls("/derp/1")
        processor.cancel_program("/derp/1")
        del state.der_programs["/derp/1"]
        await processor.release_cancelled_program("/derp/1")
        assert connector.failures == 2

        # No program is left, so only the per-poll retry reaches the release.
        await processor.settle_pending_removals()
        await processor.shutdown()

        assert connector.of("fixed_w")[-1] == {"enabled": False}

    @pytest.mark.asyncio
    async def test_a_refused_initial_default_is_sent_again(self) -> None:
        connector = _Recorder()
        program = _program(
            "/derp/1",
            0,
            _default(DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))),
            [],
        )
        processor = _processor(_state(program), connector, _http())
        refusing = AsyncMock(side_effect=[False, True])
        processor._dispatcher.apply_default_control = refusing  # type: ignore[method-assign]

        await processor.process_controls("/derp/1")
        await processor.process_controls("/derp/1")
        await processor.process_controls("/derp/1")
        await processor.shutdown()

        assert refusing.await_count == 2

    @pytest.mark.asyncio
    async def test_an_unread_default_falls_back_to_the_latest_read(self) -> None:
        connector = _Recorder()
        program = _program(
            "/derp/1",
            0,
            _default(DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))),
            [_control(DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=6000)))],
        )
        state = _state(program)
        processor = _processor(state, connector, _http())
        await processor.process_controls("/derp/1")

        # A later read returned a new default that no pass processed, then a
        # rediscovery's read of it failed.
        state.last_read_defaults["/derp/1"] = _default(
            DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=3500)),
            mrid=b"\x22" * 16,
        )
        program.default_dercontrol = None
        program.default_dercontrol_unread = True
        program.der_controls = [
            _control(DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=6000)), status=2)
        ]
        await processor.process_controls("/derp/1")
        await processor.shutdown()

        assert connector.of("fixed_w")[-1] == {"enabled": True, "value": 3500}


class TestDefaultReadFailure:
    @pytest.mark.asyncio
    async def test_discovery_marks_a_default_that_did_not_parse(self) -> None:
        from py20305.client.discovery import _discover_program
        from py20305.client.errors import Sep2PayloadError
        from py20305.models.sep.sep import DefaultDercontrolLink

        client = AsyncMock()
        client.get = AsyncMock(
            side_effect=Sep2PayloadError("bad xml", path="/derp/1/dderc", body_length=9)
        )
        program = Derprogram1(
            m_rid=MRidtype(value=b"\x10" * 16),
            primacy=PrimacyType(value=0),
            default_dercontrol_link=DefaultDercontrolLink(href="/derp/1/dderc"),
        )

        state = await _discover_program(client, program, "/derp/1")

        assert state.default_dercontrol is None
        assert state.default_dercontrol_unread is True

    @pytest.mark.asyncio
    async def test_an_older_failed_read_does_not_mark_a_newer_read_unread(self) -> None:
        from py20305.client.discovery import refresh_der_controls_for_program
        from py20305.client.errors import Sep2PayloadError, Sep2ProtocolError
        from py20305.models.sep.sep import DefaultDercontrolLink

        def get(href, model):
            if model is DefaultDercontrol:
                raise Sep2PayloadError("bad xml", path=href, body_length=9)
            raise Sep2ProtocolError("absent", status_code=404)

        client = AsyncMock()
        client.get = AsyncMock(side_effect=get)
        program = _program("/derp/1", 0, None, [])
        program.program = Derprogram1(
            m_rid=MRidtype(value=b"\x10" * 16),
            primacy=PrimacyType(value=0),
            default_dercontrol_link=DefaultDercontrolLink(href="/derp/1/dderc"),
        )
        # A read that started later has already landed.
        program.read_tickets["default_dercontrol"] = 10**12
        state = _state(program)

        await refresh_der_controls_for_program(client, state, "/derp/1")

        assert program.default_dercontrol_unread is False

    @pytest.mark.asyncio
    async def test_discovery_leaves_an_absent_default_read(self) -> None:
        from py20305.client.discovery import _discover_program
        from py20305.client.errors import Sep2ProtocolError
        from py20305.models.sep.sep import DefaultDercontrolLink

        client = AsyncMock()
        client.get = AsyncMock(side_effect=Sep2ProtocolError("gone", status_code=404))
        program = Derprogram1(
            m_rid=MRidtype(value=b"\x10" * 16),
            primacy=PrimacyType(value=0),
            default_dercontrol_link=DefaultDercontrolLink(href="/derp/1/dderc"),
        )

        state = await _discover_program(client, program, "/derp/1")

        assert state.default_dercontrol is None
        assert state.default_dercontrol_unread is False


class TestReleasedDeviceDefaults:
    @pytest.mark.asyncio
    async def test_a_device_taken_back_without_a_snapshot_releases_no_default_value(
        self,
    ) -> None:
        """Releasing a device drops this process's record of which default wrote
        its modes. The process that held it meanwhile may have written another
        program's value, so a removal after the device comes back is not
        released on the strength of the old record."""
        connector = _Recorder()
        program = _program(
            "/derp/1",
            0,
            _default(DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=2500))),
            [],
        )
        processor = _processor(_state(program), connector, _http())

        await processor.process_controls("/derp/1")
        await processor.release_devices([DEVICE])
        processor.load_devices([DEVICE])
        program.default_dercontrol = None
        await processor.process_controls("/derp/1")
        await processor.shutdown()

        assert {"enabled": False} not in connector.of("fixed_w")
