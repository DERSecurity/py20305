"""Tests for reading shared DERPrograms in one client process for the others.

Each ``CsipClient`` stands for one process of a host that runs several
processes for one certificate. One process is built with ``assignments`` and
reads the DERPrograms the FunctionSetAssignments name; the others act for
their EndDevices and take the DERPrograms from it through ``program_source``.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence

import pytest

from py20305.client.csip_client import CsipClient
from py20305.client.programs import ProgramSource, program_from_record, program_record
from py20305.client.scope import DeviceSet
from py20305.client.state import DerProgramState
from py20305.events.dispatch import NullDispatcher
from py20305.subscription.manager import SubscriptionManager
from py20305.subscription.store import MemorySubscriptionStore
from tests.scale_out_server import NOTIFY, Control, FakeTreeServer, notification_xml

C1 = "C1000000000000000000000000000001"
C2 = "C2000000000000000000000000000002"
ACK, ACTIVE = 1, 2


def _fsa(i: int) -> str:
    return f"/edev/{i}/fsa/1"


def _now() -> int:
    return int(time.time())


class RecordingDispatcher(NullDispatcher):
    """Records each control it is asked to apply, as (device href, mRID)."""

    def __init__(self) -> None:
        self.controls: list[tuple[str, str]] = []

    async def apply_control(self, device_href, derc, curves) -> None:  # type: ignore[override]
        self.controls.append((device_href, derc.m_rid.value.hex().upper()))


async def _serve(aiohttp_server, fake: FakeTreeServer) -> str:
    server = await aiohttp_server(fake.app())
    return str(server.make_url("")).rstrip("/")


def _program_process(
    base_url: str,
    assignments: list[str],
    store: MemorySubscriptionStore | None = None,
    **kwargs: object,
) -> CsipClient:
    """Build the process that reads the programs of ``assignments``."""
    client = CsipClient(base_url, reconcile_enabled=False, assignments=assignments, **kwargs)  # type: ignore[arg-type]
    if store is not None:
        client.attach_subscriptions(SubscriptionManager(client.http, NOTIFY, store=store))
    return client


def _device_process(
    base_url: str,
    devices: list[int],
    dispatcher: NullDispatcher,
    source: ProgramSource | None = None,
    store: MemorySubscriptionStore | None = None,
) -> CsipClient:
    """Build a process acting for EndDevices ``devices``, fed programs by ``source``."""
    client = CsipClient(
        base_url,
        reconcile_enabled=False,
        dispatcher=dispatcher,
        device_filter=DeviceSet(hrefs=[f"/edev/{i}" for i in devices]),
        own_end_device=False,
        program_source=source,
    )
    if store is not None:
        client.attach_subscriptions(SubscriptionManager(client.http, NOTIFY, store=store))
    return client


class SwitchableSource:
    """A program source that knows nothing until it is given a client to read from."""

    def __init__(self) -> None:
        self.client: CsipClient | None = None
        self.asked: list[str] = []

    async def programs_for(self, assignment_href: str) -> Sequence[DerProgramState] | None:
        self.asked.append(assignment_href)
        if self.client is None:
            return None
        return await self.client.programs_for(assignment_href)


class TestProgramOnlyProcess:
    async def test_a_program_named_by_several_assignments_is_read_once(self, aiohttp_server):
        fake = FakeTreeServer(devices=3, program_of={0: 0, 1: 0, 2: 0})
        base_url = await _serve(aiohttp_server, fake)
        client = _program_process(base_url, [_fsa(0), _fsa(1), _fsa(2)])
        try:
            await client.connect()

            assert list(client.state.der_programs) == ["/derp/0"]
            assert fake.gets("/derp/0/derc") == 1
            for i in range(3):
                assert fake.gets(_fsa(i)) == 1
                assert fake.gets(f"{_fsa(i)}/derp") == 1
        finally:
            await client.shutdown()

    async def test_a_program_only_process_walks_no_end_device(self, aiohttp_server):
        fake = FakeTreeServer(devices=3)
        base_url = await _serve(aiohttp_server, fake)
        client = _program_process(base_url, [_fsa(1)])
        try:
            await client.connect()

            assert client.state.end_devices == {}
            assert fake.gets("/edev") == 1
            for i in range(3):
                assert fake.gets(f"/edev/{i}/fsa") == 0
            assert list(client.state.der_programs) == ["/derp/1"]
        finally:
            await client.shutdown()

    async def test_a_program_only_process_subscribes_to_its_programs_only(self, aiohttp_server):
        fake = FakeTreeServer(devices=2)
        base_url = await _serve(aiohttp_server, fake)
        client = _program_process(base_url, [_fsa(0), _fsa(1)], MemorySubscriptionStore())
        try:
            await client.connect()

            assert sorted(fake.sub_posts) == ["/derp/0/derc", "/derp/1/derc"]
        finally:
            await client.shutdown()

    async def test_the_program_poll_reads_the_assigned_programs_again(self, aiohttp_server):
        fake = FakeTreeServer(devices=2)
        base_url = await _serve(aiohttp_server, fake)
        client = _program_process(base_url, [_fsa(0)])
        try:
            await client.connect()

            await client.poll_now()

            assert fake.gets(f"{_fsa(0)}/derp") == 2
            assert fake.gets("/derp/0/derc") == 2
            assert fake.gets(_fsa(0)) == 1
            client._start_polls()
            assert "derp" in client._scheduler.active_keys
            assert "edev" not in client._scheduler.active_keys
        finally:
            await client.shutdown()

    async def test_a_program_only_process_applies_and_answers_no_control(self, aiohttp_server):
        fake = FakeTreeServer(devices=2, controls={0: [Control(C1, start=_now() - 5)]})
        base_url = await _serve(aiohttp_server, fake)
        dispatcher = RecordingDispatcher()
        client = _program_process(base_url, [_fsa(0)], dispatcher=dispatcher)
        try:
            await client.connect()
            await client.poll_now()

            assert len(client.state.der_programs["/derp/0"].der_controls) == 1
            assert client._event_processor._store.get(bytes.fromhex(C1)) is None
            assert dispatcher.controls == []
            assert fake.responses == []
        finally:
            await client.shutdown()

    async def test_set_assignments_reads_only_what_is_new_without_rediscovery(
        self, aiohttp_server
    ):
        fake = FakeTreeServer(devices=3, program_of={0: 0, 1: 0, 2: 2})
        base_url = await _serve(aiohttp_server, fake)
        client = _program_process(base_url, [_fsa(0)], MemorySubscriptionStore())
        try:
            await client.connect()

            await client.set_assignments([_fsa(0), _fsa(1), _fsa(2)])

            assert sorted(client.state.der_programs) == ["/derp/0", "/derp/2"]
            assert fake.gets("/dcap") == 1
            assert fake.gets(f"{_fsa(0)}/derp") == 1
            assert fake.gets("/derp/0/derc") == 1
            assert fake.gets("/derp/2/derc") == 1
            assert sorted(fake.sub_posts) == ["/derp/0/derc", "/derp/2/derc"]
            assert client.assignments == frozenset({_fsa(0), _fsa(1), _fsa(2)})
        finally:
            await client.shutdown()

    async def test_set_assignments_drops_a_program_no_assignment_names(self, aiohttp_server):
        fake = FakeTreeServer(devices=2)
        base_url = await _serve(aiohttp_server, fake)
        client = _program_process(base_url, [_fsa(0), _fsa(1)])
        try:
            await client.connect()

            await client.set_assignments([_fsa(1)])

            assert list(client.state.der_programs) == ["/derp/1"]
            assert await client.programs_for(_fsa(0)) is None
        finally:
            await client.shutdown()

    async def test_on_programs_read_receives_the_assignments_read(self, aiohttp_server):
        fake = FakeTreeServer(devices=2)
        base_url = await _serve(aiohttp_server, fake)
        calls: list[set[str]] = []

        async def on_read(hrefs: set[str]) -> None:
            calls.append(hrefs)

        client = _program_process(base_url, [_fsa(0)], on_programs_read=on_read)
        try:
            await client.connect()
            await client.set_assignments([_fsa(0), _fsa(1)])

            assert calls == [{_fsa(0)}, {_fsa(1)}]
        finally:
            await client.shutdown()

    async def test_a_program_only_process_acts_only_on_its_program_resources(
        self, aiohttp_server
    ):
        fake = FakeTreeServer(devices=2)
        base_url = await _serve(aiohttp_server, fake)
        client = _program_process(base_url, [_fsa(0)])
        try:
            await client.connect()

            assert client.acts_for_resource("/derp/0/derc")
            assert client.acts_for_resource(f"{_fsa(0)}/derp")
            assert not client.acts_for_resource("/derp/1/derc")
            assert not client.acts_for_resource("/edev/0/fsa")
            assert not client.acts_for_resource("/edev")
        finally:
            await client.shutdown()

    async def test_a_control_list_notification_is_fetched_and_reported(self, aiohttp_server):
        fake = FakeTreeServer(devices=2)
        base_url = await _serve(aiohttp_server, fake)
        calls: list[set[str]] = []

        async def on_read(hrefs: set[str]) -> None:
            calls.append(hrefs)

        client = _program_process(
            base_url, [_fsa(0)], MemorySubscriptionStore(), on_programs_read=on_read
        )
        try:
            await client.connect()
            [sub_href] = [h for h, r in fake.subscriptions.items() if r == "/derp/0/derc"]
            fake.controls[0] = [Control(C1, start=_now() + 60)]

            acted = await client.process_notification(notification_xml("/derp/0/derc", sub_href))

            assert acted is True
            assert fake.gets("/derp/0/derc") == 2
            assert len(client.state.der_programs["/derp/0"].der_controls) == 1
            assert calls[-1] == {_fsa(0)}
        finally:
            await client.shutdown()

    async def test_a_poll_running_during_set_assignments_keeps_only_the_new_assignments(
        self, aiohttp_server
    ):
        fake = FakeTreeServer(devices=3)
        base_url = await _serve(aiohttp_server, fake)
        client = _program_process(base_url, [_fsa(0), _fsa(1)])
        try:
            await client.connect()
            fake.hold = f"{_fsa(0)}/derp"
            poll = asyncio.create_task(client.poll_now())
            await fake.reached.wait()
            update = asyncio.create_task(client.set_assignments([_fsa(2)]))
            await asyncio.sleep(0.1)
            fake.release.set()
            await asyncio.gather(poll, update)

            assert set(client.state.assignments) == {_fsa(2)}
            assert list(client.state.der_programs) == ["/derp/2"]
        finally:
            await client.shutdown()

    async def test_set_assignments_does_not_claim_other_resources_while_it_reads(
        self, aiohttp_server
    ):
        fake = FakeTreeServer(devices=3)
        base_url = await _serve(aiohttp_server, fake)
        client = _program_process(base_url, [_fsa(0)])
        try:
            await client.connect()
            fake.hold = f"{_fsa(2)}/derp"
            update = asyncio.create_task(client.set_assignments([_fsa(2)]))
            await fake.reached.wait()

            # An EndDevice is never a program-only process's to act for.
            claimed = client.acts_for_resource("/edev/1")

            fake.release.set()
            await update
            assert claimed is False
        finally:
            await client.shutdown()

    async def test_on_programs_read_may_call_set_assignments_after_a_rediscovery(
        self, aiohttp_server
    ):
        fake = FakeTreeServer(devices=2)
        base_url = await _serve(aiohttp_server, fake)
        armed = False

        async def on_read(hrefs: set[str]) -> None:
            nonlocal armed
            if armed:
                armed = False
                await client.set_assignments([_fsa(0), _fsa(1)])

        client = _program_process(base_url, [_fsa(0)], on_programs_read=on_read)
        try:
            await client.connect()
            armed = True

            assert await asyncio.wait_for(client.trigger_rediscovery(), timeout=10) is True
            assert client.assignments == frozenset({_fsa(0), _fsa(1)})
        finally:
            await client.shutdown()

    def test_assignments_and_a_device_filter_cannot_both_be_set(self):
        with pytest.raises(ValueError, match="assignments and device_filter"):
            CsipClient(
                "https://server.example.com",
                assignments=[_fsa(0)],
                device_filter=DeviceSet(hrefs=["/edev/0"]),
            )

    def test_assignments_and_a_program_source_cannot_both_be_set(self):
        with pytest.raises(ValueError, match="assignments and program_source"):
            CsipClient(
                "https://server.example.com",
                assignments=[_fsa(0)],
                program_source=SwitchableSource(),
            )

    async def test_set_assignments_needs_a_client_built_with_assignments(self):
        client = CsipClient("https://server.example.com")
        try:
            with pytest.raises(RuntimeError, match="assignments"):
                await client.set_assignments([_fsa(0)])
        finally:
            await client.shutdown()


class TestProgramSource:
    async def test_a_process_with_a_source_reads_no_program_from_the_server(
        self, aiohttp_server
    ):
        fake = FakeTreeServer(devices=2)
        base_url = await _serve(aiohttp_server, fake)
        programs = _program_process(base_url, [_fsa(1)])
        devices = _device_process(base_url, [1], RecordingDispatcher(), source=programs)
        try:
            await programs.connect()
            await devices.connect()
            await devices.poll_now()

            assert fake.gets("/derp/1/derc") == 1
            assert fake.gets(f"{_fsa(1)}/derp") == 1
            assert fake.gets("/edev/1/fsa") == 1
            assert list(devices.state.der_programs) == ["/derp/1"]
            assert devices.state.device_mapping.program_to_devices == {"/derp/1": ["/edev/1"]}
        finally:
            await devices.shutdown()
            await programs.shutdown()

    async def test_a_process_fed_programs_dispatches_what_a_fetching_process_does(
        self, aiohttp_server
    ):
        def tree() -> FakeTreeServer:
            return FakeTreeServer(
                devices=2,
                controls={
                    1: [Control(C1, start=_now() - 5), Control(C2, start=_now() + 3600)],
                },
            )

        fetched_fake = tree()
        fetched_dispatcher = RecordingDispatcher()
        fetching = _device_process(
            await _serve(aiohttp_server, fetched_fake), [1], fetched_dispatcher
        )
        fed_fake = tree()
        fed_url = await _serve(aiohttp_server, fed_fake)
        fed_dispatcher = RecordingDispatcher()
        programs = _program_process(fed_url, [_fsa(1)])
        fed = _device_process(fed_url, [1], fed_dispatcher, source=programs)
        try:
            await fetching.connect()
            await fetching.poll_now()
            await programs.connect()
            await fed.connect()
            await fed.poll_now()

            assert fetched_dispatcher.controls == [("/edev/1", C1)]
            assert fed_dispatcher.controls == fetched_dispatcher.controls
            assert fed_fake.responses_for(1) == fetched_fake.responses_for(1)
            assert sorted(fed_fake.responses_for(1)) == [(C1, ACK), (C1, ACTIVE), (C2, ACK)]
        finally:
            await fed.shutdown()
            await programs.shutdown()
            await fetching.shutdown()

    async def test_a_control_the_source_adds_is_dispatched_at_the_next_poll(
        self, aiohttp_server
    ):
        fake = FakeTreeServer(devices=2)
        base_url = await _serve(aiohttp_server, fake)
        dispatcher = RecordingDispatcher()
        programs = _program_process(base_url, [_fsa(1)])
        devices = _device_process(base_url, [1], dispatcher, source=programs)
        try:
            await programs.connect()
            await devices.connect()
            await devices.poll_now()
            assert dispatcher.controls == []

            fake.controls[1] = [Control(C1, start=_now() - 5)]
            await programs.poll_now()
            await devices.poll_now()

            assert dispatcher.controls == [("/edev/1", C1)]
            assert fake.gets("/derp/1/derc") == 2
        finally:
            await devices.shutdown()
            await programs.shutdown()

    async def test_programs_the_source_does_not_know_yet_arrive_at_a_later_poll(
        self, aiohttp_server
    ):
        fake = FakeTreeServer(devices=2, controls={1: [Control(C1, start=_now() - 5)]})
        base_url = await _serve(aiohttp_server, fake)
        dispatcher = RecordingDispatcher()
        source = SwitchableSource()
        devices = _device_process(base_url, [1], dispatcher, source=source)
        programs = _program_process(base_url, [])
        try:
            await devices.connect()
            assert devices.state.der_programs == {}
            assert source.asked == [_fsa(1)]

            await programs.connect()
            await programs.set_assignments(source.asked)
            source.client = programs
            await devices.poll_now()

            assert list(devices.state.der_programs) == ["/derp/1"]
            assert dispatcher.controls == [("/edev/1", C1)]
        finally:
            await programs.shutdown()
            await devices.shutdown()

    async def test_a_process_with_a_source_subscribes_to_no_program_resource(
        self, aiohttp_server
    ):
        fake = FakeTreeServer(devices=2)
        base_url = await _serve(aiohttp_server, fake)
        programs = _program_process(base_url, [_fsa(1)])
        devices = _device_process(
            base_url, [1], RecordingDispatcher(), programs, MemorySubscriptionStore()
        )
        try:
            await programs.connect()
            await devices.connect()

            assert sorted(fake.sub_posts) == ["/edev", "/edev/1/fsa"]
            assert "derp" not in devices._scheduler.suppressed_keys
        finally:
            await devices.shutdown()
            await programs.shutdown()

    async def test_a_process_with_a_source_ignores_notifications_about_programs(
        self, aiohttp_server
    ):
        fake = FakeTreeServer(devices=2)
        base_url = await _serve(aiohttp_server, fake)
        programs = _program_process(base_url, [_fsa(0), _fsa(1)])
        devices = _device_process(base_url, [1], RecordingDispatcher(), source=programs)
        every_device = CsipClient(base_url, reconcile_enabled=False, program_source=programs)
        try:
            await programs.connect()
            await devices.connect()
            await every_device.connect()

            for client in (devices, every_device):
                assert not client.acts_for_resource("/derp/1/derc")
                assert not client.acts_for_resource(f"{_fsa(1)}/derp")
                assert client.acts_for_resource("/edev/1/fsa")
            assert not every_device.acts_for_resource("/derp/0/derc")
            assert every_device.acts_for_resource("/edev/0/fsa")
        finally:
            await every_device.shutdown()
            await devices.shutdown()
            await programs.shutdown()

    async def test_program_notifications_stay_ignored_while_a_rediscovery_runs(
        self, aiohttp_server
    ):
        fake = FakeTreeServer(devices=2)
        base_url = await _serve(aiohttp_server, fake)
        programs = _program_process(base_url, [_fsa(1)])
        devices = _device_process(base_url, [1], RecordingDispatcher(), source=programs)
        try:
            await programs.connect()
            await devices.connect()
            fake.hold = "/edev"
            rediscovery = asyncio.create_task(devices.trigger_rediscovery())
            await fake.reached.wait()

            assert not devices.acts_for_resource("/derp/1/derc")
            assert not devices.acts_for_resource(f"{_fsa(1)}/derp")
            fake.release.set()
            assert await rediscovery is True
        finally:
            await devices.shutdown()
            await programs.shutdown()

    async def test_program_notifications_stay_ignored_after_a_failed_rediscovery(
        self, aiohttp_server
    ):
        fake = FakeTreeServer(devices=2)
        base_url = await _serve(aiohttp_server, fake)
        programs = _program_process(base_url, [_fsa(1)])
        # No device filter: without one, every resource outside the provided
        # programs is in scope, so only the exclusion keeps these out.
        devices = CsipClient(base_url, reconcile_enabled=False, program_source=programs)
        try:
            await programs.connect()
            await devices.connect()

            def refuse(i: int) -> str:
                raise RuntimeError("server error")

            fake._fsa_list = refuse  # type: ignore[method-assign]
            assert await devices.trigger_rediscovery() is False

            assert not devices.acts_for_resource("/derp/1/derc")
            assert not devices.acts_for_resource(f"{_fsa(1)}/derp")
        finally:
            await devices.shutdown()
            await programs.shutdown()

    async def test_the_device_capability_program_list_serves_as_an_assignment(
        self, aiohttp_server
    ):
        # EndDevice 1 has no FunctionSetAssignments list of its own here, so its
        # programs come from the DeviceCapability's DERProgramList.
        fake = FakeTreeServer(devices=2, dcap_program=5, controls={5: [Control(C1, _now() - 5)]})
        base_url = await _serve(aiohttp_server, fake)
        dispatcher = RecordingDispatcher()
        programs = _program_process(base_url, ["/derp"])
        devices = _device_process(base_url, [1], dispatcher, source=programs)
        original_fsa_list = fake._fsa_list
        fake._fsa_list = lambda i: (  # type: ignore[method-assign]
            original_fsa_list(i)
            if i != 1
            else (
                '<FunctionSetAssignmentsList xmlns="urn:ieee:std:2030.5:ns" '
                'href="/edev/1/fsa" all="0" results="0"/>'
            )
        )
        try:
            await programs.connect()
            await devices.connect()
            await devices.poll_now()

            assert list(programs.state.der_programs) == ["/derp/5"]
            assert list(devices.state.der_programs) == ["/derp/5"]
            assert dispatcher.controls == [("/edev/1", C1)]
            assert fake.gets("/derp") == 1
            assert fake.gets("/derp/5/derc") == 1
        finally:
            await devices.shutdown()
            await programs.shutdown()

    async def test_a_program_record_round_trips(self, aiohttp_server):
        fake = FakeTreeServer(devices=1, controls={0: [Control(C1, start=_now() + 60)]})
        base_url = await _serve(aiohttp_server, fake)
        programs = _program_process(base_url, [_fsa(0)])
        try:
            await programs.connect()
            [state] = await programs.programs_for(_fsa(0)) or []

            copy = program_from_record(program_record(state))

            assert copy.href == state.href
            assert copy.program == state.program
            assert copy.der_controls == state.der_controls
            assert copy.der_controls_complete is True
            assert copy.primacy == state.primacy
            assert copy.discovered_from_fsa_href == _fsa(0)
        finally:
            await programs.shutdown()

    async def test_a_client_with_assignments_is_a_program_source(self):
        client = CsipClient("https://server.example.com", assignments=[])
        try:
            assert isinstance(client, ProgramSource)
        finally:
            await client.shutdown()
