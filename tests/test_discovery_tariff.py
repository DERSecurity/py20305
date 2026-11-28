"""Tests for the Pricing (tariff) discovery walk in client.discovery."""

from __future__ import annotations

from types import SimpleNamespace as NS
from typing import Any

import pytest

from py20305.client.discovery import (
    _discover_tariff_profile,
    _discover_tariffs_for_fsa,
    refresh_tariffs,
)
from py20305.client.errors import Sep2PayloadError, Sep2ProtocolError
from py20305.client.state import DiscoveredState, TariffProfileState, TariffRateComponentState
from py20305.xml.serialization import from_xml


class _MockClient:
    """Minimal Sep2Client stub: get_list returns responses keyed by path."""

    def __init__(self, responses: dict[str, Any]) -> None:
        self._responses = responses

    def update_discovered_devices(self, prefix_map: dict[str, str]) -> None:
        return None

    async def get_list(self, path: str, model_type: type) -> list[Any]:
        key = path.split("?")[0]
        if key not in self._responses:
            raise ValueError(f"no mock response for {key}")
        val = self._responses[key]
        if isinstance(val, Exception):
            raise val
        return val if isinstance(val, list) else [val]


def _link(href: str) -> NS:
    return NS(href=href)


def _tti(href: str, tou_tier: int = 0) -> NS:
    return NS(
        href=href,
        tou_tier=NS(value=tou_tier),
        consumption_tariff_interval_list_link=_link(f"{href}/cti"),
    )


def _rate_component(href: str, tti_href: str) -> NS:
    return NS(href=href, time_tariff_interval_list_link=_link(tti_href))


def _tariff_profile(href: str, rc_href: str, primacy: int = 1) -> NS:
    return NS(href=href, primacy=NS(value=primacy), rate_component_list_link=_link(rc_href))


def _fsa(href: str, tp_list_href: str | None) -> NS:
    link = _link(tp_list_href) if tp_list_href else None
    return NS(href=href, tariff_profile_list_link=link)


@pytest.mark.asyncio
async def test_discover_tariffs_full_walk():
    tp = _tariff_profile("/tp/1", "/tp/1/rc", primacy=3)
    rc = _rate_component("/tp/1/rc/1", "/tp/1/rc/1/tti")
    tti1, tti2 = _tti("/tp/1/rc/1/tti/1"), _tti("/tp/1/rc/1/tti/2")
    client = _MockClient(
        {
            "/tp": NS(poll_rate=900, tariff_profile=[tp]),
            "/tp/1/rc": NS(rate_component=[rc]),
            "/tp/1/rc/1/tti": NS(subscribable=1, time_tariff_interval=[tti1, tti2]),
        }
    )
    state = DiscoveredState()
    await _discover_tariffs_for_fsa(client, _fsa("/fsa/1", "/tp"), state)

    assert set(state.tariff_profiles) == {"/tp/1"}
    profile = state.tariff_profiles["/tp/1"]
    assert profile.primacy == 3
    assert profile.discovered_from_fsa_href == "/fsa/1"
    assert len(profile.rate_components) == 1

    component = profile.rate_components[0]
    assert component.href == "/tp/1/rc/1"
    assert [i.href for i in component.time_tariff_intervals] == [
        "/tp/1/rc/1/tti/1",
        "/tp/1/rc/1/tti/2",
    ]
    assert component.tti_list_subscribable is True


@pytest.mark.asyncio
async def test_poll_rate_captured():
    tp = _tariff_profile("/tp/1", "/tp/1/rc")
    client = _MockClient(
        {
            "/tp": NS(poll_rate=1200, tariff_profile=[tp]),
            "/tp/1/rc": NS(rate_component=[]),
        }
    )
    state = DiscoveredState()
    await _discover_tariffs_for_fsa(client, _fsa("/fsa/1", "/tp"), state)
    assert state.poll_rates.get("tariff") is not None


@pytest.mark.asyncio
async def test_missing_tariff_link_is_noop():
    client = _MockClient({})
    state = DiscoveredState()
    await _discover_tariffs_for_fsa(client, _fsa("/fsa/1", None), state)
    assert state.tariff_profiles == {}


@pytest.mark.asyncio
async def test_empty_tariff_list_yields_no_profiles():
    # Sep2Client.get_list normalizes a first-page 404/204 (the common
    # "no tariffs configured" case) to an empty list.
    client = _MockClient({"/tp": []})
    state = DiscoveredState()
    await _discover_tariffs_for_fsa(client, _fsa("/fsa/1", "/tp"), state)
    assert state.tariff_profiles == {}


@pytest.mark.asyncio
async def test_non_first_page_404_skipped():
    # A non-first-page 404 is NOT normalized by get_list and surfaces as a
    # Sep2ProtocolError; the walk skips it (mirrors DERProgram discovery).
    client = _MockClient({"/tp": Sep2ProtocolError("not found", status_code=404)})
    state = DiscoveredState()
    await _discover_tariffs_for_fsa(client, _fsa("/fsa/1", "/tp"), state)
    assert state.tariff_profiles == {}


@pytest.mark.asyncio
async def test_rate_component_without_href_skipped():
    tp = _tariff_profile("/tp/1", "/tp/1/rc")
    valid_rc = _rate_component("/tp/1/rc/1", "/tp/1/rc/1/tti")
    hrefless_rc = NS(href=None, time_tariff_interval_list_link=_link("/tp/1/rc/x/tti"))
    client = _MockClient(
        {
            "/tp": NS(poll_rate=None, tariff_profile=[tp]),
            "/tp/1/rc": NS(rate_component=[hrefless_rc, valid_rc]),
            "/tp/1/rc/1/tti": NS(subscribable=0, time_tariff_interval=[]),
        }
    )
    state = DiscoveredState()
    await _discover_tariffs_for_fsa(client, _fsa("/fsa/1", "/tp"), state)
    components = state.tariff_profiles["/tp/1"].rate_components
    assert [c.href for c in components] == ["/tp/1/rc/1"]


@pytest.mark.asyncio
async def test_profile_deduped_across_fsas():
    # The tariff tree is global: multiple FSAs point at the same /tp. A profile
    # already discovered is not re-walked, and its FSA attribution stays the
    # first one that referenced it.
    tp = _tariff_profile("/tp/1", "/tp/1/rc")
    client = _MockClient(
        {
            "/tp": NS(poll_rate=None, tariff_profile=[tp]),
            "/tp/1/rc": NS(rate_component=[]),
        }
    )
    state = DiscoveredState()
    await _discover_tariffs_for_fsa(client, _fsa("/fsa/1", "/tp"), state)
    await _discover_tariffs_for_fsa(client, _fsa("/fsa/2", "/tp"), state)
    assert set(state.tariff_profiles) == {"/tp/1"}
    assert state.tariff_profiles["/tp/1"].discovered_from_fsa_href == "/fsa/1"


@pytest.mark.asyncio
async def test_profile_without_rate_component_link():
    tp = NS(href="/tp/1", primacy=NS(value=1), rate_component_list_link=None)
    client = _MockClient({})
    profile = await _discover_tariff_profile(client, tp, "/tp/1", "/fsa/1")
    assert profile.rate_components == []
    assert profile.primacy == 1


@pytest.mark.asyncio
async def test_rate_component_without_intervals():
    tp = _tariff_profile("/tp/1", "/tp/1/rc")
    rc = _rate_component("/tp/1/rc/1", "/tp/1/rc/1/tti")
    client = _MockClient(
        {
            "/tp": NS(poll_rate=None, tariff_profile=[tp]),
            "/tp/1/rc": NS(rate_component=[rc]),
            "/tp/1/rc/1/tti": NS(subscribable=0, time_tariff_interval=[]),
        }
    )
    state = DiscoveredState()
    await _discover_tariffs_for_fsa(client, _fsa("/fsa/1", "/tp"), state)
    component = state.tariff_profiles["/tp/1"].rate_components[0]
    assert component.time_tariff_intervals == []
    assert component.tti_list_subscribable is False


_CSIPAUS_13_TTI_LIST = b"""<?xml version="1.0" encoding="UTF-8"?>
<TimeTariffIntervalList xmlns="urn:ieee:std:2030.5:ns"
    xmlns:csipaus="https://csipaus.org/ns/v1.3" href="/tp/1/rc/1/tti" all="1" results="1">
  <TimeTariffInterval href="/tp/1/rc/1/tti/1">
    <mRID>0123456789ABCDEF0123456789ABCDEF</mRID>
    <creationTime>1700000000</creationTime>
    <EventStatus><currentStatus>0</currentStatus><dateTime>1700000000</dateTime>
      <potentiallySuperseded>false</potentiallySuperseded></EventStatus>
    <interval><duration>3600</duration><start>1700000000</start></interval>
    <ConsumptionTariffIntervalListLink href="/tp/1/rc/1/tti/1/cti" all="1"/>
    <touTier>1</touTier>
    <csipaus:ConsumptionTariffIntervalListSummary>
      <csipaus:price>12</csipaus:price>
    </csipaus:ConsumptionTariffIntervalListSummary>
    <RateComponentLink href="/tp/1/rc/1"/>
  </TimeTariffInterval>
</TimeTariffIntervalList>"""


class _ParsingClient(_MockClient):
    """get_list parses a raw body into the model the walk asks for."""

    async def get_list(self, path: str, model_type: type) -> list[Any]:
        val = self._responses.get(path.split("?")[0])
        if isinstance(val, bytes):
            return [from_xml(val, model_type)]
        return await super().get_list(path, model_type)


@pytest.mark.asyncio
async def test_csipaus_13_intervals_are_discovered():
    """A CSIP-AUS 1.3 interval carries a RateComponentLink; the walk still finds it."""
    tp = _tariff_profile("/tp/1", "/tp/1/rc")
    rc = _rate_component("/tp/1/rc/1", "/tp/1/rc/1/tti")
    client = _ParsingClient(
        {
            "/tp": NS(poll_rate=900, tariff_profile=[tp]),
            "/tp/1/rc": NS(rate_component=[rc]),
            "/tp/1/rc/1/tti": _CSIPAUS_13_TTI_LIST,
        }
    )
    state = DiscoveredState()
    await _discover_tariffs_for_fsa(client, _fsa("/fsa/1", "/tp"), state)

    intervals = state.tariff_profiles["/tp/1"].rate_components[0].time_tariff_intervals
    assert [tti.href for tti in intervals] == ["/tp/1/rc/1/tti/1"]
    assert intervals[0].rate_component_link.href == "/tp/1/rc/1"


def _pricing_state(fsa_hrefs: list[str]) -> DiscoveredState:
    state = DiscoveredState()
    state.pricing_enabled = True
    state.end_devices = {"/edev/1": NS(fsa_list=[_fsa(h, "/tp") for h in fsa_hrefs])}
    state.tariff_profiles = {"/tp/old": NS(href="/tp/old", tp_list_href="/tp", rate_components=[])}
    return state


class _ObservingClient(_MockClient):
    """Record the profiles in ``state.tariff_profiles`` at each GET."""

    def __init__(self, responses: dict[str, Any], state: DiscoveredState) -> None:
        super().__init__(responses)
        self._state = state
        self.seen: list[set[str]] = []

    async def get_list(self, path: str, model_type: type) -> list[Any]:
        self.seen.append(set(self._state.tariff_profiles))
        return await super().get_list(path, model_type)


@pytest.mark.asyncio
async def test_refresh_tariffs_keeps_previous_profiles_until_walk_completes():
    state = _pricing_state(["/fsa/1"])
    tp = _tariff_profile("/tp/1", "/tp/1/rc")
    client = _ObservingClient(
        {
            "/tp": NS(poll_rate=None, tariff_profile=[tp]),
            "/tp/1/rc": NS(rate_component=[]),
        },
        state,
    )
    await refresh_tariffs(client, state)

    # A reader during the walk sees the previous tree, never an empty or partial one.
    assert client.seen == [{"/tp/old"}, {"/tp/old"}]
    assert set(state.tariff_profiles) == {"/tp/1"}


@pytest.mark.asyncio
async def test_refresh_tariffs_that_fails_keeps_previous_profiles():
    state = _pricing_state(["/fsa/1"])
    client = _MockClient({"/tp": Sep2ProtocolError("server error", status_code=500)})
    with pytest.raises(Sep2ProtocolError):
        await refresh_tariffs(client, state)
    assert set(state.tariff_profiles) == {"/tp/old"}


def _state_with_live_schedule() -> DiscoveredState:
    """Return pricing state whose last read listed /tp/1 > /tp/1/rc/1 > one interval."""
    state = _pricing_state(["/fsa/1"])
    rc_state = TariffRateComponentState(
        rate_component=_rate_component("/tp/1/rc/1", "/tp/1/rc/1/tti"),
        href="/tp/1/rc/1",
        time_tariff_intervals=[_tti("/tp/1/rc/1/tti/1")],
        tti_list_href="/tp/1/rc/1/tti",
    )
    state.tariff_profiles = {
        "/tp/1": TariffProfileState(
            profile=_tariff_profile("/tp/1", "/tp/1/rc"),
            href="/tp/1",
            primacy=1,
            rate_components=[rc_state],
            discovered_from_fsa_href="/fsa/1",
            tp_list_href="/tp",
        )
    }
    return state


def _intervals(state: DiscoveredState) -> list[str]:
    return [
        tti.href
        for tp_state in state.tariff_profiles.values()
        for rc_state in tp_state.rate_components
        for tti in rc_state.time_tariff_intervals
    ]


@pytest.mark.asyncio
async def test_refresh_tariffs_keeps_schedule_when_interval_list_read_fails():
    state = _state_with_live_schedule()
    client = _MockClient(
        {
            "/tp": NS(poll_rate=None, tariff_profile=[_tariff_profile("/tp/1", "/tp/1/rc")]),
            "/tp/1/rc": NS(rate_component=[_rate_component("/tp/1/rc/1", "/tp/1/rc/1/tti")]),
            "/tp/1/rc/1/tti": Sep2ProtocolError("server error", status_code=503),
        }
    )
    await refresh_tariffs(client, state)
    assert _intervals(state) == ["/tp/1/rc/1/tti/1"]


@pytest.mark.asyncio
async def test_refresh_tariffs_keeps_rate_components_when_their_list_read_fails():
    state = _state_with_live_schedule()
    client = _MockClient(
        {
            "/tp": NS(poll_rate=None, tariff_profile=[_tariff_profile("/tp/1", "/tp/1/rc")]),
            "/tp/1/rc": Sep2ProtocolError("server error", status_code=503),
        }
    )
    await refresh_tariffs(client, state)
    assert _intervals(state) == ["/tp/1/rc/1/tti/1"]


@pytest.mark.asyncio
async def test_refresh_tariffs_keeps_profiles_when_profile_list_read_fails():
    state = _state_with_live_schedule()
    client = _MockClient({"/tp": Sep2PayloadError("bad body", path="/tp", body_length=0)})
    await refresh_tariffs(client, state)
    assert _intervals(state) == ["/tp/1/rc/1/tti/1"]


class _FailSecondReadClient(_MockClient):
    """Fail every read of ``path`` after the first."""

    def __init__(self, responses: dict[str, Any], path: str) -> None:
        super().__init__(responses)
        self._path = path
        self.reads = 0

    async def get_list(self, path: str, model_type: type) -> list[Any]:
        if path.split("?")[0] == self._path:
            self.reads += 1
            if self.reads > 1:
                raise Sep2PayloadError("bad body", path=path, body_length=0)
        return await super().get_list(path, model_type)


@pytest.mark.asyncio
async def test_failed_second_read_of_shared_list_keeps_confirmed_removal():
    # Two FSAs link the same TariffProfileList. The first read shows /tp/1 was
    # removed; a failed second read must not bring it back.
    state = _state_with_live_schedule()
    state.end_devices = {"/edev/1": NS(fsa_list=[_fsa("/fsa/1", "/tp"), _fsa("/fsa/2", "/tp")])}
    client = _FailSecondReadClient({"/tp": NS(poll_rate=None, tariff_profile=[])}, "/tp")

    await refresh_tariffs(client, state)

    assert state.tariff_profiles == {}


@pytest.mark.asyncio
async def test_failed_list_read_keeps_only_profiles_from_that_list():
    state = _state_with_live_schedule()
    removed = state.tariff_profiles["/tp/1"]
    kept = TariffProfileState(
        profile=_tariff_profile("/tpb/1", "/tpb/1/rc"),
        href="/tpb/1",
        primacy=1,
        discovered_from_fsa_href="/fsa/2",
        tp_list_href="/tpb",
    )
    state.tariff_profiles = {"/tp/1": removed, "/tpb/1": kept}
    state.end_devices = {"/edev/1": NS(fsa_list=[_fsa("/fsa/1", "/tp"), _fsa("/fsa/2", "/tpb")])}
    client = _MockClient(
        {
            "/tp": NS(poll_rate=None, tariff_profile=[]),
            "/tpb": Sep2PayloadError("bad body", path="/tpb", body_length=0),
        }
    )

    await refresh_tariffs(client, state)

    assert state.tariff_profiles == {"/tpb/1": kept}
