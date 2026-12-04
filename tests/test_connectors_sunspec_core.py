"""Tests for ConnectorSunSpec.

Since pysunspec2 may not be available, these tests mock the SunSpec client
to verify Modbus register writes and adopt polling.
"""

from __future__ import annotations

import logging
import time
from unittest.mock import MagicMock, patch

import pytest

from py20305.connectors.base import (
    ConnectorTimeoutError,
    ConnectorValueError,
    ConnectorWriteError,
)
from py20305.connectors.control_errors import ModeNotSupportedError
from py20305.connectors.modes import ALL_ELEMENTS, translate_controls
from py20305.connectors.sunspec._ieee2030_5 import Controls
from py20305.models.csipaus import OpModGenLimW, OpModLoadLimW
from py20305.models.sep.sep import (
    DercontrolBase,
    DerunitRefType,
    FixedVarControlType,
    PowerOfTenMultiplierType,
    SignedPerCent,
    SignedPerCentControlType,
)


async def _apply_through_contract(core, base: DercontrolBase) -> None:
    """Apply each element ``base`` sets to ``core`` as the SunSpec connector does."""
    controls = Controls()
    methods = {e.method: e.element for e in ALL_ELEMENTS}
    for method, params in translate_controls(base, []):
        core_method, core_params = controls.translate(methods[method], params)
        await getattr(core, core_method)(core_params)


def _make_mock_target():
    """Build a mock SunSpec client device."""
    target = MagicMock()
    target.scan = MagicMock()

    def make_model(mid):
        """Create a mock model with common attributes."""
        model = MagicMock()
        model.read = MagicMock()

        # Curve/control support
        crv = MagicMock()
        crv.ActPt = MagicMock()
        crv.DeptRef = MagicMock()
        crv.Pri = MagicMock()
        crv.VRef = MagicMock()
        crv.VRefAutoEna = MagicMock()
        crv.VRefAutoTms = MagicMock()
        crv.RspTms = MagicMock()
        crv.write = MagicMock()

        pts = [MagicMock() for _ in range(10)]
        for pt in pts:
            pt.V = MagicMock()
            pt.Var = MagicMock()
            pt.W = MagicMock()
        crv.Pt = pts
        model.Crv = {1: crv}

        # Control
        ctl = MagicMock()
        ctl.write = MagicMock()
        model.Ctl = {1: ctl}

        # Adopt
        model.AdptCrvReq = MagicMock()
        model.AdptCrvRslt = MagicMock()
        model.AdptCrvRslt.value = 1  # success
        model.AdptCtlReq = MagicMock()
        model.AdptCtlRslt = MagicMock()
        model.AdptCtlRslt.value = 1

        # Enable points
        model.Ena = MagicMock()
        model.Ena.cvalue = 1
        model.PFWInjEna = MagicMock()
        model.PFWInjEna.cvalue = 1
        model.PFWAbsEna = MagicMock()
        model.PFWAbsEna.cvalue = 1

        # P limit
        model.WMaxLimPct = MagicMock()

        # Const Q
        model.VarSetPct = MagicMock()
        model.VarSetMod = MagicMock()
        model.VarSetPri = MagicMock()

        # Const PF
        model.PFWInj = MagicMock()
        model.PFWAbs = MagicMock()

        # Telemetry (model 701)
        for attr in ["W", "Var", "Hz", "LLV", "PF", "VA", "A", "ConnSt", "InvSt", "St", "Alrm"]:
            setattr(model, attr, MagicMock(cvalue=42))
        # Default to ACType / per-line points unpopulated -- MagicMock
        # auto-creates attributes on access which would otherwise make
        # ``_fetch_monitoring_sync`` think a 3-phase device is attached
        # to every fixture. Tests that want per-line data override these
        # specific attributes inline.
        model.ACType = MagicMock(value=None)
        for line in (1, 2, 3):
            for prefix in ("WL", "VarL", "VL", "PFL", "VAL", "AL"):
                setattr(model, f"{prefix}{line}", MagicMock(cvalue=None))
        for key in ("VL1L2", "VL2L3", "VL3L1"):
            setattr(model, key, MagicMock(cvalue=None))

        # Nameplate / settings (model 702) -- connector reads .value and scale factor points
        # Watt-rated points
        for attr in [
            "WMaxRtg",
            "WOvrExtRtg",
            "WUndExtRtg",
            "WChaRteMaxRtg",
            "WDisChaRteMaxRtg",
            "WMax",
            "WMaxOvrExt",
            "WMaxUndExt",
            "WChaRteMax",
            "WDisChaRteMax",
        ]:
            setattr(model, attr, MagicMock(value=5000, cvalue=5000))
        # VA-rated points
        for attr in ["VAMaxRtg", "VAChaRteMaxRtg", "VAMax", "VAChaRteMax"]:
            setattr(model, attr, MagicMock(value=6000, cvalue=6000))
        # Var-rated points
        for attr in ["VarMaxInjRtg", "VarMaxAbsRtg", "VarMaxInj", "VarMaxAbs"]:
            setattr(model, attr, MagicMock(value=3000, cvalue=3000))
        # Voltage-rated points
        for attr in ["VNomRtg", "VMaxRtg", "VMinRtg", "VNom", "VMax", "VMin"]:
            setattr(model, attr, MagicMock(value=240, cvalue=240))
        # Power factor points (displacement)
        for attr in ["WOvrExtRtgPF", "WUndExtRtgPF", "WOvrExtPF", "WUndExtPF"]:
            setattr(model, attr, MagicMock(value=950, cvalue=950))
        # Reactive susceptance
        model.ReactSusceptRtg = MagicMock(value=100, cvalue=100)
        # Direct integer points
        model.NorOpCatRtg = MagicMock(cvalue=1)
        model.AbnOpCatRtg = MagicMock(cvalue=2)
        model.CtrlModes = MagicMock(cvalue=0xFF)
        # Scale factor points
        model.W_SF = MagicMock(value=-1)
        model.VA_SF = MagicMock(value=-1)
        model.Var_SF = MagicMock(value=-1)
        model.V_SF = MagicMock(value=-1)
        model.PF_SF = MagicMock(value=-3)
        model.S_SF = MagicMock(value=-2)

        return model

    models = {}
    for mid in [701, 702, 704, 705, 706, 711, 712]:
        models[mid] = [make_model(mid)]
    target.models = models

    return target


@pytest.fixture
def sunspec_connector():
    """Create a ConnectorSunSpec with mocked pysunspec2."""
    mock_target = _make_mock_target()

    with patch.dict(
        "sys.modules",
        {
            "sunspec2": MagicMock(),
            "sunspec2.modbus": MagicMock(),
            "sunspec2.modbus.client": MagicMock(),
        },
    ):
        import sunspec2.modbus.client as mock_client

        mock_client.SunSpecModbusClientDeviceTCP = MagicMock(return_value=mock_target)

        from py20305.connectors.sunspec._modbus import SunSpecModbusConnector as ConnectorSunSpec

        connector = ConnectorSunSpec(host="127.0.0.1", port=8502)
        connector._target = mock_target
        return connector


class TestSunSpecFetch:
    @pytest.mark.asyncio
    async def test_fetch_monitoring(self, sunspec_connector):
        result = await sunspec_connector.fetch_monitoring()
        assert "W" in result
        assert result["W"] == 42

    @pytest.mark.asyncio
    async def test_fetch_monitoring_omits_actype_when_unpopulated(self, sunspec_connector):
        """ACType.value=None (the fixture default) must not surface ACType
        in the monitoring dict -- the MUP layer treats a missing key as
        "system readings only", and a None value would be even worse if
        it accidentally got pushed onto the wire."""
        result = await sunspec_connector.fetch_monitoring()
        assert "ACType" not in result

    @pytest.mark.asyncio
    async def test_fetch_monitoring_omits_per_line_when_unpopulated(self, sunspec_connector):
        """Per-line keys must NOT appear when the device hasn't populated
        the line points. A single-phase inverter that happens to expose
        the L2/L3 register block as None shouldn't trigger a per-line
        reading block."""
        result = await sunspec_connector.fetch_monitoring()
        for line in (1, 2, 3):
            for prefix in ("WL", "VarL", "VL", "PFL", "VAL", "AL"):
                assert f"{prefix}{line}" not in result

    @pytest.mark.asyncio
    async def test_fetch_monitoring_three_phase_emits_all_lines(self, sunspec_connector):
        """A three-phase device with populated L1/L2/L3 points emits
        ACType=2 and all eighteen per-line metric keys."""
        model = sunspec_connector._target.models[701][0]
        model.ACType = MagicMock(value=2)
        for line in (1, 2, 3):
            for prefix in ("WL", "VarL", "VL", "PFL", "VAL", "AL"):
                setattr(model, f"{prefix}{line}", MagicMock(cvalue=11 + line))
        result = await sunspec_connector.fetch_monitoring()
        assert result["ACType"] == 2
        for line in (1, 2, 3):
            for prefix in ("WL", "VarL", "VL", "PFL", "VAL", "AL"):
                key = f"{prefix}{line}"
                assert key in result, key
                assert result[key] == 11 + line

    @pytest.mark.asyncio
    async def test_fetch_monitoring_split_phase_omits_l3(self, sunspec_connector):
        """A split-phase device populates L1+L2 only; the L3 block must
        be dropped even though the SunSpec model defines those registers."""
        model = sunspec_connector._target.models[701][0]
        model.ACType = MagicMock(value=1)
        for line in (1, 2):
            for prefix in ("WL", "VarL", "VL", "PFL", "VAL", "AL"):
                setattr(model, f"{prefix}{line}", MagicMock(cvalue=20 + line))
        # L3 stays at the fixture default (cvalue=None).
        result = await sunspec_connector.fetch_monitoring()
        assert result["ACType"] == 1
        assert "WL1" in result
        assert "WL2" in result
        assert "WL3" not in result
        assert "VL3" not in result

    @pytest.mark.asyncio
    async def test_fetch_monitoring_omits_line_to_line_when_unpopulated(self, sunspec_connector):
        result = await sunspec_connector.fetch_monitoring()

        assert not {"VL1L2", "VL2L3", "VL3L1"} & result.keys()

    @pytest.mark.asyncio
    async def test_fetch_monitoring_line_to_line_does_not_create_a_line_block(
        self, sunspec_connector
    ):
        """Phase-to-phase voltages alone must not make a line look populated."""
        model = sunspec_connector._target.models[701][0]
        model.VL1L2 = MagicMock(cvalue=240.4)
        model.VL2L3 = MagicMock(cvalue=241.0)
        model.VL3L1 = MagicMock(cvalue=239.6)

        result = await sunspec_connector.fetch_monitoring()

        assert (result["VL1L2"], result["VL2L3"], result["VL3L1"]) == (240.4, 241.0, 239.6)
        assert "WL1" not in result
        assert "VL1" not in result

    @pytest.mark.asyncio
    async def test_fetch_monitoring_reads_state_of_energy_from_model_713(
        self, sunspec_connector
    ):
        storage = MagicMock()
        storage.WHAvail = MagicMock(cvalue=9800)
        sunspec_connector._target.models[713] = [storage]

        result = await sunspec_connector.fetch_monitoring()

        assert result["WHAvail"] == 9800

    @pytest.mark.asyncio
    async def test_fetch_monitoring_without_model_713_has_no_state_of_energy(
        self, sunspec_connector
    ):
        result = await sunspec_connector.fetch_monitoring()

        assert "WHAvail" not in result

    @pytest.mark.asyncio
    async def test_fetch_monitoring_survives_a_failed_model_713_read(self, sunspec_connector):
        storage = MagicMock()
        storage.read = MagicMock(side_effect=ConnectionError("timed out"))
        sunspec_connector._target.models[713] = [storage]

        result = await sunspec_connector.fetch_monitoring()

        assert "WHAvail" not in result
        assert result["W"] == 42

    @pytest.mark.asyncio
    async def test_a_failed_model_713_read_is_not_retried_until_the_interval_passes(
        self, sunspec_connector
    ):
        from py20305.connectors.sunspec import _modbus

        storage = MagicMock()
        storage.read = MagicMock(side_effect=ConnectionError("timed out"))
        storage.WHAvail = MagicMock(cvalue=9800)
        sunspec_connector._target.models[713] = [storage]
        clock = [1000.0]

        with patch.object(_modbus.time, "monotonic", side_effect=lambda: clock[0]):
            await sunspec_connector.fetch_monitoring()
            attempts = storage.read.call_count

            clock[0] += _modbus._STORAGE_RETRY_SECONDS - 1
            await sunspec_connector.fetch_monitoring()
            assert storage.read.call_count == attempts

            storage.read.side_effect = None
            clock[0] += 2
            result = await sunspec_connector.fetch_monitoring()

        assert storage.read.call_count > attempts
        assert result["WHAvail"] == 9800

    @staticmethod
    def _storage(**points: float | None) -> MagicMock:
        """Return a storage model whose points read as given; a point given as None is unset."""
        model = MagicMock()
        for name, value in points.items():
            setattr(model, name, MagicMock(cvalue=value))
        return model

    @pytest.mark.asyncio
    async def test_state_of_charge_is_read_from_model_713(self, sunspec_connector):
        sunspec_connector._target.models[713] = [self._storage(SoC=62.5, WHAvail=6200)]
        sunspec_connector._target.models[124] = [self._storage(ChaState=10.0)]

        result = await sunspec_connector.fetch_monitoring()

        assert result["SoC"] == 62.5
        # Model 124 is not read when model 713 gave a value.
        sunspec_connector._target.models[124][0].read.assert_not_called()

    @pytest.mark.asyncio
    async def test_state_of_charge_prefers_model_802_over_model_124(self, sunspec_connector):
        sunspec_connector._target.models[713] = [self._storage(SoC=None, WHAvail=None)]
        sunspec_connector._target.models[124] = [self._storage(ChaState=40.0)]
        sunspec_connector._target.models[802] = [self._storage(SoC=71.0)]

        assert (await sunspec_connector.fetch_monitoring())["SoC"] == 71.0
        # Model 124 is not read when model 802 gave a value.
        sunspec_connector._target.models[124][0].read.assert_not_called()

    @pytest.mark.asyncio
    async def test_energy_available_over_the_rating_is_preferred_to_model_124(
        self, sunspec_connector
    ):
        sunspec_connector._target.models[713] = [self._storage(SoC=None, WHAvail=2500, WHRtg=10000)]
        sunspec_connector._target.models[124] = [self._storage(ChaState=40.0)]

        assert (await sunspec_connector.fetch_monitoring())["SoC"] == 25.0
        sunspec_connector._target.models[124][0].read.assert_not_called()

    @pytest.mark.asyncio
    async def test_state_of_charge_falls_back_to_model_124_last(self, sunspec_connector):
        sunspec_connector._target.models[713] = [self._storage(SoC=None, WHAvail=None)]
        sunspec_connector._target.models[802] = [self._storage(SoC=None)]
        sunspec_connector._target.models[124] = [self._storage(ChaState=40.0)]

        assert (await sunspec_connector.fetch_monitoring())["SoC"] == 40.0

    @pytest.mark.asyncio
    async def test_state_of_charge_falls_back_to_energy_available_over_the_rating(
        self, sunspec_connector
    ):
        sunspec_connector._target.models[713] = [self._storage(SoC=None, WHAvail=2500, WHRtg=10000)]

        assert (await sunspec_connector.fetch_monitoring())["SoC"] == 25.0

    @pytest.mark.asyncio
    async def test_no_state_of_charge_without_a_source(self, sunspec_connector):
        result = await sunspec_connector.fetch_monitoring()
        assert "SoC" not in result
        assert sunspec_connector.last_state_of_charge is None

        sunspec_connector._target.models[713] = [self._storage(SoC=None, WHAvail=2500, WHRtg=0)]
        assert "SoC" not in await sunspec_connector.fetch_monitoring()

    @pytest.mark.asyncio
    async def test_a_state_of_charge_outside_0_to_100_is_not_used(self, sunspec_connector):
        sunspec_connector._target.models[713] = [self._storage(SoC=150.0, WHAvail=None)]
        sunspec_connector._target.models[802] = [self._storage(SoC=55.0)]

        assert (await sunspec_connector.fetch_monitoring())["SoC"] == 55.0

    @pytest.mark.asyncio
    async def test_a_failed_model_802_read_is_not_retried_until_the_interval_passes(
        self, sunspec_connector
    ):
        from py20305.connectors.sunspec import _modbus

        battery = self._storage(SoC=55.0)
        battery.read = MagicMock(side_effect=ConnectionError("timed out"))
        sunspec_connector._target.models[802] = [battery]
        clock = [1000.0]

        with patch.object(_modbus.time, "monotonic", side_effect=lambda: clock[0]):
            assert "SoC" not in await sunspec_connector.fetch_monitoring()
            attempts = battery.read.call_count

            clock[0] += _modbus._STORAGE_RETRY_SECONDS - 1
            await sunspec_connector.fetch_monitoring()
            assert battery.read.call_count == attempts

            battery.read.side_effect = None
            clock[0] += 2
            result = await sunspec_connector.fetch_monitoring()

        assert result["SoC"] == 55.0

    @pytest.mark.asyncio
    async def test_the_last_state_of_charge_is_kept_with_its_read_time(self, sunspec_connector):
        sunspec_connector._target.models[713] = [self._storage(SoC=62.5, WHAvail=None)]

        await sunspec_connector.fetch_monitoring()

        percent, when = sunspec_connector.last_state_of_charge
        assert percent == 62.5
        assert abs(when - time.time()) < 5

    def test_lock_rebinds_when_event_loop_changes(self, sunspec_connector):
        """A connector reused across event loops must NOT raise the
        "Lock bound to a different event loop" RuntimeError. Regression
        for session-scoped fixtures + per-test loops in the integration
        suite -- the lock now rebinds lazily to the running loop.
        """
        import asyncio

        async def acquire_once():
            await sunspec_connector.fetch_monitoring()

        loop_a = asyncio.new_event_loop()
        try:
            loop_a.run_until_complete(acquire_once())
            lock_a = sunspec_connector._lock
            loop_bound_a = sunspec_connector._lock_loop
        finally:
            loop_a.close()

        loop_b = asyncio.new_event_loop()
        try:
            loop_b.run_until_complete(acquire_once())  # must not raise
            lock_b = sunspec_connector._lock
            loop_bound_b = sunspec_connector._lock_loop
        finally:
            loop_b.close()

        assert lock_a is not lock_b
        assert loop_bound_a is loop_a
        assert loop_bound_b is loop_b

    @pytest.mark.asyncio
    async def test_fetch_nameplate(self, sunspec_connector):
        result = await sunspec_connector.fetch_nameplate()
        assert "WMaxRtg" in result

    @pytest.mark.asyncio
    async def test_fetch_nameplate_returns_value_multiplier_dicts(self, sunspec_connector):
        """Nameplate fields should be {value, multiplier} dicts (not pre-scaled scalars)."""
        result = await sunspec_connector.fetch_nameplate()
        wmax = result["WMaxRtg"]
        assert isinstance(wmax, dict), f"Expected dict, got {type(wmax)}"
        assert "value" in wmax and "multiplier" in wmax
        assert isinstance(wmax["value"], int)
        assert isinstance(wmax["multiplier"], int)

    @pytest.mark.asyncio
    async def test_fetch_nameplate_pf_fields_use_displacement(self, sunspec_connector):
        """Power factor fields should use displacement key, not value."""
        result = await sunspec_connector.fetch_nameplate()
        pf = result["WOvrExtRtgPF"]
        assert isinstance(pf, dict)
        assert "displacement" in pf and "multiplier" in pf
        assert "value" not in pf

    @pytest.mark.asyncio
    async def test_fetch_nameplate_direct_int_fields(self, sunspec_connector):
        """Category and modes fields should be plain integers from .cvalue."""
        result = await sunspec_connector.fetch_nameplate()
        assert isinstance(result["NorOpCatRtg"], int)
        assert isinstance(result["AbnOpCatRtg"], int)
        assert isinstance(result["CtrlModes"], int)

    @pytest.mark.asyncio
    async def test_fetch_nameplate_doe_modes_generation_and_load(self, sunspec_connector):
        """A device with 704 WMaxLimPct and declared charge-rate limiting (the
        fixture: WChaRteMax and WChaRteMaxRtg implemented) advertises
        opModGenLimW (bit 2) and opModLoadLimW (bit 3). The export and import
        limits apply at the connection point, which an inverter cannot measure.
        Only sent in CSIP-AUS mode (the DERCapability builder gates the element)."""
        result = await sunspec_connector.fetch_nameplate()
        assert result["DoeModesSupported"] == 0x0C

    @pytest.mark.asyncio
    async def test_doe_modes_are_generation_only_without_charge_rate_limiting(
        self, sunspec_connector
    ):
        """A PV inverter declares no charge rate (WChaRteMaxRtg 0), so it would
        decline opModLoadLimW and must not advertise it."""
        model_702 = sunspec_connector._target.models[702][0]
        model_702.WChaRteMaxRtg = MagicMock(value=0, cvalue=0)
        nameplate = await sunspec_connector.fetch_nameplate()
        configuration = await sunspec_connector.fetch_configuration()
        assert nameplate["DoeModesSupported"] == 0x04
        assert configuration["DoeModesEnabled"] == 0x04

    @pytest.mark.asyncio
    async def test_doe_modes_are_load_only_without_wmaxlimpct(self, sunspec_connector):
        """opModGenLimW lands on 704 WMaxLimPct. A device without that point
        would decline the limit, so it must not advertise it either."""
        model_704 = sunspec_connector._target.models[704][0]
        model_704.WMaxLimPct = MagicMock(value=None, cvalue=None)
        nameplate = await sunspec_connector.fetch_nameplate()
        assert nameplate["DoeModesSupported"] == 0x08

    @pytest.mark.asyncio
    async def test_doe_modes_are_empty_without_either_register(self, sunspec_connector):
        model_704 = sunspec_connector._target.models[704][0]
        model_704.WMaxLimPct = MagicMock(value=None, cvalue=None)
        model_702 = sunspec_connector._target.models[702][0]
        model_702.WChaRteMax = MagicMock(value=None, cvalue=None)
        nameplate = await sunspec_connector.fetch_nameplate()
        configuration = await sunspec_connector.fetch_configuration()
        assert nameplate["DoeModesSupported"] == 0
        assert configuration["DoeModesEnabled"] == 0

    @pytest.mark.asyncio
    async def test_fetch_nameplate_wmax_none_raises(self, sunspec_connector):
        """WMaxRtg=None must raise ConnectorConnectionError (required field)."""
        from py20305.connectors.base import ConnectorConnectionError

        model = sunspec_connector._target.models[702][0]
        model.WMaxRtg.value = None
        with pytest.raises(ConnectorConnectionError, match="WMaxRtg"):
            await sunspec_connector.fetch_nameplate()

    @pytest.mark.asyncio
    async def test_fetch_nameplate_wsf_none_raises(self, sunspec_connector):
        """W_SF=None must raise ConnectorConnectionError (scale factor required)."""
        from py20305.connectors.base import ConnectorConnectionError

        model = sunspec_connector._target.models[702][0]
        model.W_SF.value = None
        with pytest.raises(ConnectorConnectionError, match="W_SF"):
            await sunspec_connector.fetch_nameplate()

    @pytest.mark.asyncio
    async def test_fetch_nameplate_optional_none_excluded(self, sunspec_connector):
        """Optional fields with None .value should be silently omitted."""
        model = sunspec_connector._target.models[702][0]
        model.WOvrExtRtgPF.value = None
        result = await sunspec_connector.fetch_nameplate()
        assert "WOvrExtRtgPF" not in result
        # Required and other optional fields should still be present
        assert "WMaxRtg" in result
        assert "VAMaxRtg" in result

    @pytest.mark.asyncio
    async def test_fetch_status(self, sunspec_connector):
        result = await sunspec_connector.fetch_status()
        assert "alarmStatus" in result

    @pytest.mark.asyncio
    async def test_fetch_configuration(self, sunspec_connector):
        result = await sunspec_connector.fetch_configuration()
        assert "WMax" in result

    @pytest.mark.asyncio
    async def test_fetch_configuration_doe_modes_generation_and_load(self, sunspec_connector):
        """doeModesEnabled stays consistent with supported (0x0C here)."""
        result = await sunspec_connector.fetch_configuration()
        assert result["DoeModesEnabled"] == 0x0C

    @pytest.mark.asyncio
    async def test_fetch_configuration_returns_value_multiplier_dicts(self, sunspec_connector):
        """Configuration fields should be {value, multiplier} dicts."""
        result = await sunspec_connector.fetch_configuration()
        wmax = result["WMax"]
        assert isinstance(wmax, dict)
        assert "value" in wmax and "multiplier" in wmax

    @pytest.mark.asyncio
    async def test_fetch_configuration_none_value_excluded(self, sunspec_connector):
        """Fields with None .value should be omitted from configuration dict."""
        model = sunspec_connector._target.models[702][0]
        model.WMax.value = None
        model.WOvrExtPF.value = None
        result = await sunspec_connector.fetch_configuration()
        assert "WMax" not in result
        assert "WOvrExtPF" not in result
        assert "VAMax" in result


class TestSunSpecUpdate:
    @pytest.mark.asyncio
    async def test_update_qv(self, sunspec_connector):
        params = {
            "qv_mode_enable": 1,
            "qv_vref": 240,
            "qv_vref_auto_ena": 1,
            "qv_vref_olrt": 300,
            "qv_olrt": 500,
            "qv_curve_v_pts": [92, 98, 102, 108],
            "qv_curve_q_pts": [44, 0, 0, -44],
        }
        await sunspec_connector.update_qv(params)
        # Verify curve was written
        model = sunspec_connector._target.models[705][0]
        model.Crv[1].write.assert_called()

    @pytest.mark.asyncio
    async def test_update_pv(self, sunspec_connector):
        params = {
            "pv_mode_enable": 1,
            "pv_olrt": 100,
            "pv_curve_v_pts": [106, 110],
            "pv_curve_p_pts": [100, 0],
        }
        await sunspec_connector.update_pv(params)
        model = sunspec_connector._target.models[706][0]
        # Verify W (not Var) is used - bug fix
        crv = model.Crv[1]
        crv.Pt[0].W.cvalue.__eq__(100)

    @pytest.mark.asyncio
    async def test_update_p_lim(self, sunspec_connector):
        params = {"p_lim_mode_enable": 1, "p_lim_w": 50}
        await sunspec_connector.update_p_lim(params)
        model = sunspec_connector._target.models[704][0]
        model.write.assert_called()

    @pytest.mark.asyncio
    async def test_update_pf(self, sunspec_connector):
        params = {
            "pf_mode_enable": 1,
            "pf_dbof": 0.5,
            "pf_dbuf": 0.5,
            "pf_kof": 0.04,
            "pf_kuf": 0.04,
            "pf_olrt": 10,
            "pf_min": None,
        }
        await sunspec_connector.update_pf(params)

    @pytest.mark.asyncio
    async def test_update_pf_fractional_cvalues_not_truncated(self, sunspec_connector):
        """Fractional engineering values must reach pysunspec2 verbatim.

        Regression: int() casts in _update_pf_sync truncated sub-integer
        IEEE 2030.5 engineering values (pf_dbof=0.036, pf_kof=0.5) to zero.
        """
        params = {
            "pf_mode_enable": 1,
            "pf_dbof": 0.036,
            "pf_dbuf": 0.036,
            "pf_kof": 0.5,
            "pf_kuf": 0.5,
            "pf_olrt": 3.0,
            "pf_pmin_w": 1250,  # 25% of the 5000 W rating
        }
        await sunspec_connector.update_pf(params)
        model = sunspec_connector._target.models[711][0]
        ctl = model.Ctl[1]
        assert ctl.DbOf.cvalue == 0.036
        assert ctl.DbUf.cvalue == 0.036
        assert ctl.KOf.cvalue == 0.5
        assert ctl.KUf.cvalue == 0.5
        assert ctl.RspTms.cvalue == 3.0
        assert ctl.PMin.cvalue == 25

    @pytest.mark.asyncio
    async def test_update_qv_fractional_curve_points_not_truncated(self, sunspec_connector):
        """Volt-Var curve V points (pu) must reach Crv[1].Pt[*] unrounded.

        Regression: int(v) in _update_qv_sync truncated pu V points
        (0.95 -> 0). An EMS-realistic Volt-Var curve with xMultiplier=-2
        produces float V points like 0.92, 0.98, 1.02, 1.08.
        """
        params = {
            "qv_mode_enable": 1,
            "qv_vref": 100.5,
            "qv_vref_auto_ena": 0,
            "qv_vref_olrt": 30.0,
            "qv_olrt": 3.5,
            "qv_curve_v_pts": [0.92, 0.98, 1.02, 1.08],
            "qv_curve_q_pts": [0.44, 0.0, 0.0, -0.44],
        }
        await sunspec_connector.update_qv(params)
        model = sunspec_connector._target.models[705][0]
        crv = model.Crv[1]
        assert crv.VRef.cvalue == 100.5
        assert crv.RspTms.cvalue == 3.5
        assert crv.VRefAutoTms.cvalue == 30.0
        for i, expected_v in enumerate([0.92, 0.98, 1.02, 1.08]):
            assert crv.Pt[i].V.cvalue == expected_v
        for i, expected_q in enumerate([0.44, 0.0, 0.0, -0.44]):
            assert crv.Pt[i].Var.cvalue == expected_q

    @pytest.mark.asyncio
    async def test_update_pv_fractional_curve_points_not_truncated(self, sunspec_connector):
        """Volt-Watt curve V points (pu) must reach Crv[1].Pt[*] unrounded."""
        params = {
            "pv_mode_enable": 1,
            "pv_olrt": 1.2,
            "pv_curve_v_pts": [1.06, 1.10],
            "pv_curve_p_pts": [1.0, 0.0],
        }
        await sunspec_connector.update_pv(params)
        model = sunspec_connector._target.models[706][0]
        crv = model.Crv[1]
        assert crv.RspTms.cvalue == 1.2
        assert crv.Pt[0].V.cvalue == 1.06
        assert crv.Pt[0].W.cvalue == 1.0
        assert crv.Pt[1].V.cvalue == 1.10
        assert crv.Pt[1].W.cvalue == 0.0

    @pytest.mark.asyncio
    async def test_update_qp_fractional_curve_points_not_truncated(self, sunspec_connector):
        """Watt-Var curve W/Var points (pu) must reach Crv[1].Pt[*] unrounded."""
        params = {
            "qp_mode_enable": 1,
            "qp_curve_p_pts": [0.0, 0.5, 1.0],
            "qp_curve_q_pts": [0.0, 0.3, 0.44],
        }
        await sunspec_connector.update_qp(params)
        model = sunspec_connector._target.models[712][0]
        crv = model.Crv[1]
        for i, (expected_p, expected_q) in enumerate(
            zip([0.0, 0.5, 1.0], [0.0, 0.3, 0.44], strict=True)
        ):
            assert crv.Pt[i].W.cvalue == expected_p
            assert crv.Pt[i].Var.cvalue == expected_q

    @pytest.mark.asyncio
    async def test_update_pv_curve_exceeds_device_npt_raises(self, sunspec_connector):
        """A volt-watt curve (model 706) with more points than the device's
        curve block holds must raise a clear ConnectorWriteError, not the
        opaque IndexError the per-point write loop would otherwise throw
        (device NPt=2, control sends 3)."""
        model = sunspec_connector._target.models[706][0]
        model.Crv[1].Pt = [MagicMock(), MagicMock()]  # device holds 2 points
        params = {
            "pv_mode_enable": 1,
            "pv_curve_v_pts": [1.02, 1.06, 1.10],
            "pv_curve_p_pts": [1.0, 0.5, 0.0],
        }
        with pytest.raises(ConnectorWriteError, match="holds only 2"):
            await sunspec_connector.update_pv(params)

    @pytest.mark.asyncio
    async def test_update_qv_curve_exceeds_device_npt_raises(self, sunspec_connector):
        """Volt-Var (model 705): same over-capacity guard."""
        model = sunspec_connector._target.models[705][0]
        model.Crv[1].Pt = [MagicMock(), MagicMock()]
        params = {
            "qv_mode_enable": 1,
            "qv_curve_v_pts": [0.92, 0.98, 1.08],
            "qv_curve_q_pts": [0.44, 0.0, -0.44],
        }
        with pytest.raises(ConnectorWriteError, match="holds only 2"):
            await sunspec_connector.update_qv(params)

    @pytest.mark.asyncio
    async def test_update_qp_curve_exceeds_device_npt_raises(self, sunspec_connector):
        """Watt-Var (model 712): same over-capacity guard."""
        model = sunspec_connector._target.models[712][0]
        model.Crv[1].Pt = [MagicMock(), MagicMock()]
        params = {
            "qp_mode_enable": 1,
            "qp_curve_p_pts": [0.0, 0.5, 1.0],
            "qp_curve_q_pts": [0.0, 0.3, 0.44],
        }
        with pytest.raises(ConnectorWriteError, match="holds only 2"):
            await sunspec_connector.update_qp(params)

    @pytest.mark.asyncio
    async def test_update_p_lim_fractional_pct_not_truncated(self, sunspec_connector):
        """opModMaxLimW yields a fractional percent (e.g. 62.5%) that must
        not be int()-cast to 62 before reaching WMaxLimPct.cvalue."""
        params = {"p_lim_mode_enable": 1, "p_lim_w": 62.5}
        await sunspec_connector.update_p_lim(params)
        model = sunspec_connector._target.models[704][0]
        assert model.WMaxLimPct.cvalue == 62.5

    @pytest.mark.asyncio
    async def test_update_const_q(self, sunspec_connector):
        # ref_type 2 = IEEE %setMaxVar -> SunSpec VarSetMod 1 (VAR_MAX_PCT).
        params = {"const_q_mode_enable": 1, "const_q_pct": 44, "ref_type": 2}
        await sunspec_connector.update_const_q(params)
        model = sunspec_connector._target.models[704][0]
        assert model.VarSetPct.cvalue == 44
        assert model.VarSetMod.value == 1

    @pytest.mark.asyncio
    async def test_update_const_q_unsupported_ref_type_is_declined(
        self, sunspec_connector, caplog
    ):
        """An unmapped DERUnitRefType must not silently apply the percent
        against a default (wrong) base. It is declined, so the server is told the
        control is not supported, and no enable is raised."""
        import logging

        model = sunspec_connector._target.models[704][0]
        model.write.reset_mock()
        with caplog.at_level(logging.WARNING), pytest.raises(ModeNotSupportedError):
            # ref_type 5 (%setMaxChargeRateW) has no var-mode equivalent.
            await sunspec_connector.update_const_q(
                {"const_q_mode_enable": 1, "const_q_pct": 44, "ref_type": 5}
            )
        model.write.assert_not_called()
        model.VarSetEna.write.assert_not_called()
        assert any("DERUnitRefType" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_update_const_q_set_max_w_maps_to_w_max_pct(self, sunspec_connector):
        """IEEE %setMaxW (DERUnitRefType 1) is SunSpec 704 VarSetMod 0, W_MAX_PCT."""
        params = {"const_q_mode_enable": 1, "const_q_pct": 44, "ref_type": 1}
        await sunspec_connector.update_const_q(params)
        model = sunspec_connector._target.models[704][0]
        assert model.VarSetPct.cvalue == 44
        assert model.VarSetMod.value == 0
        model.write.assert_called()

    @pytest.mark.asyncio
    async def test_update_const_q_zero_set_max_w_is_applied(self, sunspec_connector):
        await sunspec_connector.update_const_q(
            {"const_q_mode_enable": 1, "const_q_pct": 0, "ref_type": 1}
        )
        model = sunspec_connector._target.models[704][0]
        assert model.VarSetMod.value == 0

    @pytest.mark.asyncio
    async def test_update_const_q_negative_set_max_w_is_declined(self, sunspec_connector, caplog):
        """For %setMaxW a negative value is a percent of setMaxChargeRateW
        (IEEE 2030.5-2023, DERUnitRefType). No VarSetMod has that base, so the
        control is declined and nothing is written or enabled."""
        model = sunspec_connector._target.models[704][0]
        model.write.reset_mock()
        model.VarSetEna.write.reset_mock()
        with caplog.at_level(logging.WARNING), pytest.raises(
            ModeNotSupportedError, match="setMaxChargeRateW"
        ):
            await sunspec_connector.update_const_q(
                {"const_q_mode_enable": 1, "const_q_pct": -20, "ref_type": 1}
            )
        model.write.assert_not_called()
        model.VarSetEna.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_const_q_negative_set_max_var_is_still_applied(self, sunspec_connector):
        """The negative-value rule belongs to %setMaxW; %setMaxVar keeps its sign."""
        await sunspec_connector.update_const_q(
            {"const_q_mode_enable": 1, "const_q_pct": -20, "ref_type": 2}
        )
        model = sunspec_connector._target.models[704][0]
        assert model.VarSetPct.cvalue == -20
        assert model.VarSetMod.value == 1

    @pytest.mark.asyncio
    async def test_update_fixed_w_enabled(self, sunspec_connector):
        # WSet is a percent of WMax (50.0 == 50%), written straight to
        # WSetPct.cvalue -- no *100 (that drove 50% to 5000% on the wire).
        # WSetMod=0 is SunSpec 704's W_MAX_PCT (percent) mode.
        params = {"WSetEna": 1, "WSetMod": 0, "WSet": 50.0}
        await sunspec_connector.update_fixed_w(params)
        model = sunspec_connector._target.models[704][0]
        # ``WSetMod`` is an enum16; idiomatic pysunspec2 writes via
        # ``.value`` (not ``.cvalue``) for enums.
        assert model.WSetMod.value == 0
        assert model.WSetPct.cvalue == 50.0
        model.write.assert_called()

    @pytest.mark.asyncio
    async def test_update_const_q_fractional_pct_not_truncated(self, sunspec_connector):
        """``const_q_pct`` is always int today (per ``OpModFixedVar.value``
        being IEEE PerCent), but the same ``int()``-on-cvalue pattern that
        bit ``_update_pf_sync`` would re-introduce silent zero truncation
        if a fractional ever flows through. Locks the contract."""
        params = {"const_q_mode_enable": 1, "const_q_pct": 44.5, "ref_type": 3}
        await sunspec_connector.update_const_q(params)
        model = sunspec_connector._target.models[704][0]
        assert model.VarSetPct.cvalue == 44.5  # NOT 44

    @pytest.mark.asyncio
    async def test_update_fixed_w_disabled(self, sunspec_connector):
        params = {"WSetEna": 0}
        await sunspec_connector.update_fixed_w(params)
        model = sunspec_connector._target.models[704][0]
        # When disabled, write() should not be called after the enable point
        model.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_target_w_enabled(self, sunspec_connector):
        # opModTargetW carries absolute watts (scaled value * 10**multiplier
        # from the IEEE 2030.5 ActivePower struct). WSetMod=1 selects 704's
        # WATTS branch so the inverter reads the setpoint from WSet, not
        # WSetPct.
        params = {"mode_enable": 1, "watts": 2000}
        await sunspec_connector.update_target_w(params)
        model = sunspec_connector._target.models[704][0]
        assert model.WSetMod.value == 1
        assert model.WSet.cvalue == 2000
        model.write.assert_called()

    @pytest.mark.asyncio
    async def test_update_target_w_disabled(self, sunspec_connector):
        # mode_enable=0 only flips WSetEna (via _update_enable). The sync
        # worker must early-return before the WSetMod / WSet writes so a
        # stale setpoint from a prior call cannot leak through.
        params = {"mode_enable": 0}
        await sunspec_connector.update_target_w(params)
        model = sunspec_connector._target.models[704][0]
        model.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_target_w_missing_watts_does_not_enable(self, sunspec_connector):
        # mode_enable=1 with no watts key is a malformed payload. The sync
        # worker must skip the WHOLE update -- including the WSetEna write --
        # so the inverter is never left with WSetEna=1 sitting on top of a
        # stale WSet from a previous call. Asserts on both the model write
        # and the enable-point write that `_update_enable` would do.
        params = {"mode_enable": 1}
        await sunspec_connector.update_target_w(params)
        model = sunspec_connector._target.models[704][0]
        model.write.assert_not_called()
        # _update_enable writes via point.write(); when we skip it,
        # WSetEna.write must not be called either.
        model.WSetEna.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_target_w_fractional_watts_not_truncated(self, sunspec_connector):
        # The translator can emit a float (value * 10**multiplier with a
        # negative multiplier). int() casts elsewhere in this file have
        # caused silent truncation regressions before; lock the contract.
        params = {"mode_enable": 1, "watts": 1234.5}
        await sunspec_connector.update_target_w(params)
        model = sunspec_connector._target.models[704][0]
        assert model.WSet.cvalue == 1234.5  # NOT 1234

    @pytest.mark.asyncio
    async def test_update_const_pf_inject(self, sunspec_connector):
        params = {
            "inj": {"mode": True, "pf": 0.95, "excitation": False},
            "abs": {"mode": False},
        }
        await sunspec_connector.update_const_pf(params)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("side", ["inj", "abs"])
    @pytest.mark.parametrize(("excitation", "ext"), [(False, 0), (True, 1)])
    async def test_excitation_maps_to_ext_the_same_way_on_both_sides(
        self, sunspec_connector, side, excitation, ext
    ):
        """IEEE 2030.5 excitation true is absorbing (under-excited); model 704
        Ext is 0 over-excited, 1 under-excited, whichever way active power flows."""
        params = {"inj": {"mode": False}, "abs": {"mode": False}}
        params[side] = {"mode": True, "pf": 0.9, "excitation": excitation}
        await sunspec_connector.update_const_pf(params)
        model = sunspec_connector._target.models[704][0]
        group = model.PFWInj if side == "inj" else model.PFWAbs
        assert group.Ext.cvalue == ext


class TestSunSpecConstPFRange:
    """A power factor displacement above unity is invalid event data, not a
    value to be clamped. IEEE 2030.5 requires 0.0..1.0 inclusive (sep2_schema_2023.xsd
    opModFixedPFInjectW / setMinPFOverExcited). Model 704's PF point is a
    scaled uint16, so an out-of-range displacement encodes cleanly and the
    device silently discards or reverts it -- which the aggregator cannot
    see, because only the enable point is read back. Refuse the write so the
    event is reported as rejected instead of started."""

    @pytest.mark.asyncio
    async def test_inject_above_unity_refused(self, sunspec_connector):
        model = sunspec_connector._target.models[704][0]
        model.PFWInj.PF.cvalue = 0.9  # a prior, legitimate setpoint

        with pytest.raises(ConnectorValueError, match=r"1\.1"):
            await sunspec_connector.update_const_pf(
                {"inj": {"mode": True, "pf": 1.1, "excitation": False}, "abs": {"mode": False}}
            )

        # Nothing reached the device, and the previous setpoint is untouched.
        assert model.PFWInj.PF.cvalue == 0.9
        model.write.assert_not_called()
        # The guard runs before _update_enable, so the enable bit must not have
        # been raised for a write that never happens.
        model.PFWInjEna.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_absorb_above_unity_refused(self, sunspec_connector):
        model = sunspec_connector._target.models[704][0]
        model.PFWAbs.PF.cvalue = 0.9

        with pytest.raises(ConnectorValueError, match=r"1\.1"):
            await sunspec_connector.update_const_pf(
                {"inj": {"mode": False}, "abs": {"mode": True, "pf": 1.1, "excitation": True}}
            )

        assert model.PFWAbs.PF.cvalue == 0.9
        model.write.assert_not_called()
        model.PFWAbsEna.write.assert_not_called()

    @pytest.mark.parametrize("pf", [-0.5, -1.0, -1.5])
    @pytest.mark.asyncio
    async def test_negative_displacement_refused(self, sunspec_connector, pf):
        """Any negative displacement is refused, not just one below -1.

        The reactive direction rides on ``excitation``, not on the sign, so a
        negative is invalid input. -0.5 and -1.0 are the cases a [-1.0, 1.0] bound
        would have admitted: model 704's PF points are unsigned, so those reach
        the encoder and fail there -- after the mode-enable point was written,
        stranding the lever over a stale setpoint. That is the failure this guard
        exists to prevent, so it must catch them before any write.
        """
        model = sunspec_connector._target.models[704][0]
        model.PFWInj.PF.cvalue = 0.9  # a prior, legitimate setpoint

        with pytest.raises(ConnectorValueError):
            await sunspec_connector.update_const_pf(
                {"inj": {"mode": True, "pf": pf, "excitation": False}, "abs": {"mode": False}}
            )

        assert model.PFWInj.PF.cvalue == 0.9
        model.write.assert_not_called()
        model.PFWInjEna.write.assert_not_called()

    @pytest.mark.parametrize(
        "pf",
        [
            pytest.param(10**400, id="int-too-large-for-float"),
            pytest.param(float("nan"), id="nan"),
            pytest.param(float("inf"), id="inf"),
            pytest.param(True, id="bool"),
            pytest.param("0.9", id="string"),
        ],
    )
    @pytest.mark.asyncio
    async def test_unusable_displacement_refused(self, sunspec_connector, pf):
        """Every unusable value reports 253, not an untyped failure.

        The model layer types the displacement as a bare ``int``, so a
        non-conformant head-end can send something the profile's UInt16 could
        never hold. Unguarded, ``float(10**400)`` raises OverflowError, which is
        untyped and would be reported as 251 -- losing exactly the distinction
        this validation adds.
        """
        model = sunspec_connector._target.models[704][0]

        with pytest.raises(ConnectorValueError):
            await sunspec_connector.update_const_pf(
                {"inj": {"mode": True, "pf": pf, "excitation": False}, "abs": {"mode": False}}
            )

        model.write.assert_not_called()
        model.PFWInjEna.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_unity_is_accepted(self, sunspec_connector):
        # 1.0 is the inclusive bound, not an off-by-one rejection.
        model = sunspec_connector._target.models[704][0]
        await sunspec_connector.update_const_pf(
            {"inj": {"mode": True, "pf": 1.0, "excitation": False}, "abs": {"mode": False}}
        )
        assert model.PFWInj.PF.cvalue == 1.0
        model.write.assert_called()

    @pytest.mark.asyncio
    async def test_in_range_still_writes(self, sunspec_connector):
        model = sunspec_connector._target.models[704][0]
        await sunspec_connector.update_const_pf(
            {"inj": {"mode": True, "pf": 0.95, "excitation": False}, "abs": {"mode": False}}
        )
        assert model.PFWInj.PF.cvalue == 0.95
        model.write.assert_called()


class TestSunSpecPLimPercentRange:
    """opModMaxLimW is a PerCent (UInt16, hundredths, 0-10000), so the
    percent the translator derives is 0-100. A value outside that is invalid
    event data: nothing upstream bounds it (the generated model types it as a
    bare int and inbound XML is not schema-validated), and WMaxLimPct is an
    unsigned register -- a negative dies inside pysunspec2's encoder *after*
    the enable bit was raised, and a value above 100 encodes cleanly as a
    nonsense limit.

    Note the deliberate contrast with opModMaxLimWInject on its fallback route,
    which clamps a derived percent above 100 (see TestSunSpecPLimWattsFallback):
    there the input is valid watts and only the conversion overflows the
    register, so reducing it still yields a limit. Here the input itself is
    outside the range the profile declares."""

    @pytest.mark.asyncio
    async def test_negative_percent_refused(self, sunspec_connector):
        model = sunspec_connector._target.models[704][0]

        with pytest.raises(ConnectorValueError, match="-5"):
            await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": -5})

        model.write.assert_not_called()
        model.WMaxLimPctEna.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_percent_above_100_refused(self, sunspec_connector):
        model = sunspec_connector._target.models[704][0]

        with pytest.raises(ConnectorValueError, match="200"):
            await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 200})

        model.write.assert_not_called()
        model.WMaxLimPctEna.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_bad_percent_does_not_disturb_an_active_limit(self, sunspec_connector):
        """A rejected value must not clobber a limit already in force."""
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 60})
        model = sunspec_connector._target.models[704][0]

        with pytest.raises(ConnectorValueError):
            await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 150})

        assert model.WMaxLimPct.cvalue == 60

    @pytest.mark.asyncio
    async def test_bounds_are_inclusive(self, sunspec_connector):
        model = sunspec_connector._target.models[704][0]
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 100})
        assert model.WMaxLimPct.cvalue == 100
        # 0% is a legitimate full curtailment, not a missing value.
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 0})
        assert model.WMaxLimPct.cvalue == 0

    @pytest.mark.asyncio
    async def test_disable_ignores_the_percent(self, sunspec_connector):
        """Clearing the lever carries no meaningful value; a stale or absent
        percent must not turn a teardown into a rejection."""
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 0, "p_lim_w": 999})
        model = sunspec_connector._target.models[704][0]
        assert model.WMaxLimPctEna.cvalue == 0


class TestSunSpecPLimWattsRegisters:
    """opModMaxLimWInject / opModMaxLimWAbsorb are UnsignedActivePowerControlType
    -- absolute watts -- so each maps straight onto the matching model 702 rate
    setting rather than onto the percent-typed 704 WMaxLimPct.

    Direction matters and is easy to invert: inject limits *generation*, which
    is the discharge direction (WDisChaRteMax); absorb limits *absorption*,
    which is the charge direction (WChaRteMax)."""

    @pytest.mark.asyncio
    async def test_inject_writes_discharge_rate_in_watts(self, sunspec_connector):
        """Inject is the discharge direction, and the value reaches the register
        as raw watts -- no percent conversion, no re-scaling (the SunSpec
        multiplier is applied upstream in the translation layer)."""
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        model_702 = sunspec_connector._target.models[702][0]
        assert model_702.WDisChaRteMax.cvalue == 4000
        model_702.write.assert_called()

    @pytest.mark.asyncio
    async def test_absorb_writes_charge_rate_in_watts(self, sunspec_connector):
        """Absorb is the charge direction."""
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 1, "p_lim_watts": 2500})
        model_702 = sunspec_connector._target.models[702][0]
        assert model_702.WChaRteMax.cvalue == 2500
        model_702.write.assert_called()

    @pytest.mark.asyncio
    async def test_directions_are_not_crossed(self, sunspec_connector):
        """Guard against the two controls being wired to each other's register:
        inverting them would cap a battery's discharge when the head-end asked
        to cap its charging."""
        model_702 = sunspec_connector._target.models[702][0]
        model_702.WDisChaRteMax.cvalue = None  # type: ignore[assignment]
        model_702.WChaRteMax.cvalue = None  # type: ignore[assignment]

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        assert model_702.WDisChaRteMax.cvalue == 4000
        assert model_702.WChaRteMax.cvalue is None

        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 1, "p_lim_watts": 2500})
        assert model_702.WChaRteMax.cvalue == 2500
        # The inject limit is untouched by an absorb update.
        assert model_702.WDisChaRteMax.cvalue == 4000

    @pytest.mark.asyncio
    async def test_inject_also_writes_wmax(self, sunspec_connector):
        """Some PV systems implement no charge/discharge rate points and honour
        only WMax, so an inject limit goes to both registers."""
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        model_702 = sunspec_connector._target.models[702][0]
        assert model_702.WDisChaRteMax.cvalue == 4000
        assert model_702.WMax.cvalue == 4000

    @pytest.mark.asyncio
    async def test_inject_wmax_mirror_is_clamped_to_the_rating(self, sunspec_connector):
        """A limit above nameplate is a valid request that simply does not bind,
        but a WMax above WMaxRtg is meaningless and a device may reject the
        write -- which would take WDisChaRteMax down with it."""
        model_702 = sunspec_connector._target.models[702][0]
        model_702.WMaxRtg.cvalue = 5000
        # 6000 W encodes fine at W_SF=-1; only the WMax mirror is clamped.
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 6000})
        assert model_702.WDisChaRteMax.cvalue == 6000
        assert model_702.WMax.cvalue == 5000

    @pytest.mark.asyncio
    async def test_wmax_mirror_skipped_when_wmax_unimplemented(self, sunspec_connector):
        """WMax is optional in model 702, exactly like the rate settings, so a
        device may implement WDisChaRteMax and not WMax. Writing it unguarded
        would hand that device a register it never advertised -- and a rejection
        would fail the whole model write, taking WDisChaRteMax with it."""
        model_702 = sunspec_connector._target.models[702][0]
        model_702.WMax = MagicMock(value=None, cvalue=None)

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})

        assert model_702.WDisChaRteMax.cvalue == 4000
        assert model_702.WMax.cvalue is None

    @pytest.mark.asyncio
    async def test_wmax_restored_when_inject_clears(self, sunspec_connector):
        """The connector lowered WMax on its own initiative, so it puts it back.
        Leaving it lowered would size a later opModMaxLimW to an event that has
        ended, since WMax is the base WMaxLimPct is a percent of."""
        model_702 = sunspec_connector._target.models[702][0]
        assert model_702.WMax.cvalue == 5000  # the device's own value

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        assert model_702.WMax.cvalue == 4000

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})
        assert model_702.WMax.cvalue == 5000
        # The rate setting returns to its rating, the value for no limit.
        assert model_702.WDisChaRteMax.cvalue == 5000

    @pytest.mark.asyncio
    async def test_wmax_baseline_captured_once_per_event(self, sunspec_connector):
        """A second inject update within one event must not record what the
        first one wrote, or the restore would put back a connector-authored
        value instead of the device's."""
        model_702 = sunspec_connector._target.models[702][0]

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 3000})
        assert model_702.WMax.cvalue == 3000

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})
        assert model_702.WMax.cvalue == 5000

    @pytest.mark.asyncio
    async def test_wmax_baseline_rearmed_for_the_next_event(self, sunspec_connector):
        """After a restore the next event captures afresh, rather than treating
        the first event's baseline as permanent."""
        model_702 = sunspec_connector._target.models[702][0]

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})
        model_702.WMax.cvalue = 4500  # operator adjusts between events

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 2000})
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})
        assert model_702.WMax.cvalue == 4500

    @pytest.mark.asyncio
    async def test_clear_leaves_wmax_alone_when_nothing_was_mirrored(self, sunspec_connector):
        """No mirror, nothing to restore: a teardown that never lowered WMax
        must not write WMax."""
        model_702 = sunspec_connector._target.models[702][0]
        model_702.WMax.cvalue = 4321

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})

        assert model_702.WMax.cvalue == 4321

    @pytest.mark.asyncio
    async def test_a_discharge_clear_with_no_limit_recorded_leaves_the_setting(
        self, sunspec_connector
    ):
        """Every event end clears every mode. With no inject limit of this
        process in force, the register holds the installer's setting, or a
        value a restart left, and the clear must not raise it to the rating."""
        model_702 = sunspec_connector._target.models[702][0]
        model_702.WDisChaRteMax.cvalue = 1500
        model_702.WDisChaRteMaxRtg.cvalue = 5000

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})

        assert model_702.WDisChaRteMax.cvalue == 1500

    @pytest.mark.asyncio
    async def test_clear_returns_the_discharge_rate_to_the_devices_own_setting(
        self, sunspec_connector
    ):
        """WDisChaRteMax is the installer's setMaxDischargeRateW. The clear
        writes back the value from before the first limit, not the nameplate
        and not an earlier limit."""
        model_702 = sunspec_connector._target.models[702][0]
        model_702.WDisChaRteMax.cvalue = 3000
        model_702.WDisChaRteMaxRtg.cvalue = 5000

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 2000})
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 1000})
        assert model_702.WDisChaRteMax.cvalue == 1000
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})

        assert model_702.WDisChaRteMax.cvalue == 3000

    @pytest.mark.asyncio
    async def test_a_discharge_clear_with_nothing_captured_lifts_a_zero_setting_to_the_rating(
        self, sunspec_connector
    ):
        """A 0 W setting with nothing captured is a 0 W limit a restart left
        behind. Keeping it would stop the device discharging for good."""
        model_702 = sunspec_connector._target.models[702][0]
        model_702.WDisChaRteMax.cvalue = 0
        model_702.WDisChaRteMaxRtg.cvalue = 5000

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})

        assert model_702.WDisChaRteMax.cvalue == 5000

    @pytest.mark.asyncio
    async def test_a_discharge_rate_restore_that_fails_is_repeated_by_the_next_clear(
        self, sunspec_connector
    ):
        model_702 = sunspec_connector._target.models[702][0]
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 2000})
        model_702.WDisChaRteMax.cvalue = 2000
        model_702.write.side_effect = ConnectorWriteError("write refused")

        with pytest.raises(ConnectorWriteError):
            await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})

        # The device did not take the refused write.
        model_702.write.side_effect = None
        model_702.WDisChaRteMax.cvalue = 2000
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})

        assert model_702.WDisChaRteMax.cvalue == 5000

    @pytest.mark.asyncio
    async def test_absorb_does_not_touch_wmax(self, sunspec_connector):
        """The mirror is inject-only: WMax caps generation, so an absorption
        limit has no business lowering it."""
        model_702 = sunspec_connector._target.models[702][0]
        model_702.WMax.cvalue = 5000
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 1, "p_lim_watts": 2500})
        assert model_702.WChaRteMax.cvalue == 2500
        assert model_702.WMax.cvalue == 5000

    @pytest.mark.asyncio
    async def test_watts_limits_do_not_touch_wmaxlimpct(self, sunspec_connector):
        """Neither watts-typed control may reach the percent register any more --
        that is opModMaxLimW's alone, so the two can no longer contend."""
        model_704 = sunspec_connector._target.models[704][0]
        model_704.write.reset_mock()
        model_704.WMaxLimPctEna.write.reset_mock()

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 1, "p_lim_watts": 2500})

        model_704.write.assert_not_called()
        model_704.WMaxLimPctEna.write.assert_not_called()

    @staticmethod
    def _effective_cap_watts(sunspec_connector):
        """The watts the device holds from WMaxLimPct, a percent of the WMax register."""
        model_702 = sunspec_connector._target.models[702][0]
        model_704 = sunspec_connector._target.models[704][0]
        return model_704.WMaxLimPct.cvalue / 100 * model_702.WMax.cvalue

    @pytest.mark.asyncio
    async def test_any_alone_is_a_percent_of_the_devices_wmax(self, sunspec_connector):
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 60})

        model_704 = sunspec_connector._target.models[704][0]
        assert model_704.WMaxLimPct.cvalue == 60
        assert model_704.WMaxLimPctEna.cvalue == 1
        assert self._effective_cap_watts(sunspec_connector) == pytest.approx(3000)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("inject_first", [True, False], ids=["inject_first", "percent_first"])
    async def test_a_percent_limit_is_a_percent_of_the_devices_own_wmax_under_an_inject_limit(
        self, sunspec_connector, inject_first
    ):
        """opModMaxLimW is a percent of setMaxW (IEEE 2030.5-2023). The device's
        WMax is 5000 W, so 60% is 3000 W however an inject limit of 4000 W,
        which the connector mirrors onto WMax, arrives. The two do not compound:
        the cap is the lower of 3000 W and 4000 W, in either order."""
        inject = {"p_lim_mode_enable": 1, "p_lim_watts": 4000}
        percent = {"p_lim_mode_enable": 1, "p_lim_w": 60}
        if inject_first:
            await sunspec_connector.update_p_lim_inj(inject)
            await sunspec_connector.update_p_lim(percent)
        else:
            await sunspec_connector.update_p_lim(percent)
            await sunspec_connector.update_p_lim_inj(inject)

        model_702 = sunspec_connector._target.models[702][0]
        assert model_702.WMax.cvalue == 4000
        assert self._effective_cap_watts(sunspec_connector) == pytest.approx(3000)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("inject_first", [True, False], ids=["inject_first", "percent_first"])
    async def test_an_inject_limit_below_the_percent_limit_is_the_cap(
        self, sunspec_connector, inject_first
    ):
        """60% of 5000 W is 3000 W, and an inject limit of 2000 W is lower."""
        inject = {"p_lim_mode_enable": 1, "p_lim_watts": 2000}
        percent = {"p_lim_mode_enable": 1, "p_lim_w": 60}
        if inject_first:
            await sunspec_connector.update_p_lim_inj(inject)
            await sunspec_connector.update_p_lim(percent)
        else:
            await sunspec_connector.update_p_lim(percent)
            await sunspec_connector.update_p_lim_inj(inject)

        assert self._effective_cap_watts(sunspec_connector) == pytest.approx(2000)

    @pytest.mark.asyncio
    async def test_a_changed_inject_limit_keeps_the_percent_limit_at_the_same_watts(
        self, sunspec_connector
    ):
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 60})
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4500})

        model_702 = sunspec_connector._target.models[702][0]
        assert model_702.WMax.cvalue == 4500
        assert self._effective_cap_watts(sunspec_connector) == pytest.approx(3000)

    @pytest.mark.asyncio
    async def test_clearing_the_inject_limit_returns_the_percent_limit_to_the_devices_wmax(
        self, sunspec_connector
    ):
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 60})
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})

        model_704 = sunspec_connector._target.models[704][0]
        model_702 = sunspec_connector._target.models[702][0]
        assert model_702.WMax.cvalue == 5000
        assert model_704.WMaxLimPct.cvalue == 60
        assert model_704.WMaxLimPctEna.cvalue == 1

    @pytest.mark.asyncio
    async def test_a_refused_percent_limit_is_not_replayed_by_a_later_inject_limit(
        self, sunspec_connector
    ):
        """The device holds 60% (3000 W). A 20% update the device refuses must not
        stay recorded, or the next inject update rewrites WMaxLimPct with it."""
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 60})
        model_704 = sunspec_connector._target.models[704][0]

        model_704.write.side_effect = ConnectorWriteError("write refused")
        with pytest.raises(ConnectorWriteError):
            await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 20})
        model_704.write.side_effect = None

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})

        assert self._effective_cap_watts(sunspec_connector) == pytest.approx(3000)

    @pytest.mark.asyncio
    async def test_a_refused_percent_clear_is_not_recorded(self, sunspec_connector):
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 60})
        model_704 = sunspec_connector._target.models[704][0]

        model_704.WMaxLimPctEna.write.side_effect = ConnectorWriteError("write refused")
        with pytest.raises(ConnectorWriteError):
            await sunspec_connector.update_p_lim({"p_lim_mode_enable": 0})
        model_704.WMaxLimPctEna.write.side_effect = None

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})

        assert model_704.WMaxLimPctEna.cvalue == 1
        assert self._effective_cap_watts(sunspec_connector) == pytest.approx(3000)

    @staticmethod
    def _watch_device_cap(sunspec_connector, start_pct, start_wmax):
        """Record the cap in watts the device holds after each model 702 and 704 write."""
        model_702 = sunspec_connector._target.models[702][0]
        model_704 = sunspec_connector._target.models[704][0]
        device = {"pct": start_pct, "wmax": start_wmax}
        caps: list[float] = []

        def wrote_704():
            device["pct"] = model_704.WMaxLimPct.cvalue
            caps.append(device["pct"] / 100 * device["wmax"])

        def wrote_702():
            device["wmax"] = model_702.WMax.cvalue
            caps.append(device["pct"] / 100 * device["wmax"])

        model_704.write.side_effect = wrote_704
        model_702.write.side_effect = wrote_702
        return caps

    @pytest.mark.asyncio
    async def test_raising_the_inject_limit_never_loosens_the_percent_limit(
        self, sunspec_connector
    ):
        """60% of the device's 5000 W is 3000 W. Raising the mirror from 4000 W to
        4500 W must not leave the old 75% in force over the higher WMax, which
        would hold 3375 W until the percent is rewritten."""
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 60})
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        caps = self._watch_device_cap(sunspec_connector, 75, 4000)

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4500})

        assert caps
        assert max(caps) <= 3000 + 1e-6
        assert self._effective_cap_watts(sunspec_connector) == pytest.approx(3000)

    @pytest.mark.asyncio
    async def test_restoring_wmax_never_loosens_the_percent_limit(self, sunspec_connector):
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 60})
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        caps = self._watch_device_cap(sunspec_connector, 75, 4000)

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})

        assert caps
        assert max(caps) <= 3000 + 1e-6
        assert self._effective_cap_watts(sunspec_connector) == pytest.approx(3000)

    @pytest.mark.asyncio
    async def test_raising_the_inject_limit_never_loosens_an_active_generation_limit(
        self, sunspec_connector
    ):
        """opModGenLimW is held in watts: 3000 W of the 5000 W WMax, or 75% of the
        4000 W mirror, and the same ordering applies when the mirror rises."""
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 1, "gen_lim_w": 3000})
        model_704 = sunspec_connector._target.models[704][0]
        caps = self._watch_device_cap(sunspec_connector, model_704.WMaxLimPct.cvalue, 4000)

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4500})

        assert caps
        assert max(caps) <= 3000 + 1e-6

    @pytest.mark.asyncio
    async def test_a_percent_limit_cleared_under_an_inject_limit_does_not_touch_the_mirror(
        self, sunspec_connector
    ):
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 60})
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 0})

        model_704 = sunspec_connector._target.models[704][0]
        model_702 = sunspec_connector._target.models[702][0]
        assert model_704.WMaxLimPctEna.cvalue == 0
        assert model_702.WMax.cvalue == 4000

    @pytest.mark.asyncio
    async def test_scale_factor_bounds_the_writable_range(self, sunspec_connector):
        """The register is a uint16 scaled by W_SF, so the encodable maximum
        depends on the device. Fixture W_SF=-1 -> raw = watts*10, so 6553.5 W is
        the ceiling. Above it the write is refused rather than left to die
        inside pysunspec2's encoder partway through."""
        model_702 = sunspec_connector._target.models[702][0]
        model_702.write.reset_mock()

        with pytest.raises(ConnectorValueError, match="7000"):
            await sunspec_connector.update_p_lim_inj(
                {"p_lim_mode_enable": 1, "p_lim_watts": 7000}
            )

        model_702.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_negative_watts_refused(self, sunspec_connector):
        """The registers are unsigned; a negative limit has nothing faithful to
        write and must not reach the encoder."""
        model_702 = sunspec_connector._target.models[702][0]
        model_702.write.reset_mock()

        with pytest.raises(ConnectorValueError, match="-100"):
            await sunspec_connector.update_p_lim_abs(
                {"p_lim_mode_enable": 1, "p_lim_watts": -100}
            )

        model_702.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_refusal_does_not_disturb_an_active_limit(self, sunspec_connector):
        """A rejected value must not clobber a limit already in force."""
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        model_702 = sunspec_connector._target.models[702][0]

        with pytest.raises(ConnectorValueError):
            await sunspec_connector.update_p_lim_inj(
                {"p_lim_mode_enable": 1, "p_lim_watts": 99000}
            )

        assert model_702.WDisChaRteMax.cvalue == 4000

    @pytest.mark.asyncio
    async def test_clearing_returns_both_rate_settings_to_their_ratings(
        self, sunspec_connector
    ):
        """The rate settings have no enable bit. Each goes to its rating when
        its last limit clears. The mirrored WMax -- which the connector lowered
        on its own initiative -- is put back."""
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 1, "p_lim_watts": 2500})
        model_702 = sunspec_connector._target.models[702][0]

        model_704 = sunspec_connector._target.models[704][0]
        model_704.write.reset_mock()
        model_704.WMaxLimPctEna.write.reset_mock()

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 0})

        assert model_702.WDisChaRteMax.cvalue == 5000  # the rating
        assert model_702.WChaRteMax.cvalue == 5000  # the rating
        assert model_702.WMax.cvalue == 5000  # the mirror
        # Nor may the teardown reach into model 704: on the direct route that
        # register belongs to opModMaxLimW alone.
        model_704.write.assert_not_called()
        model_704.WMaxLimPctEna.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_clearing_inject_leaves_an_active_any_alone(self, sunspec_connector):
        """Clearing inject on the direct route must not disturb an opModMaxLimW
        limit in force -- the two no longer share a register."""
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 60})

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})

        model_704 = sunspec_connector._target.models[704][0]
        assert model_704.WMaxLimPct.cvalue == 60
        assert model_704.WMaxLimPctEna.cvalue == 1

    @pytest.mark.asyncio
    async def test_enabled_without_value_is_a_teardown_and_warns(
        self, sunspec_connector, caplog
    ):
        """An enabled-but-valueless update carries no limit to apply, so it is
        treated as a teardown: the rate setting returns to its rating and the
        mirrored WMax goes back. Leaving either lowered with no limit in force
        would also contradict the fallback route, which drops its cap in
        exactly this case."""
        import logging

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        model_702 = sunspec_connector._target.models[702][0]

        with caplog.at_level(logging.WARNING):
            await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1})

        assert model_702.WDisChaRteMax.cvalue == 5000
        assert model_702.WMax.cvalue == 5000
        assert any("carried no value" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_zero_watts_is_a_limit_not_a_missing_value(self, sunspec_connector):
        """0 W is a legitimate full curtailment and must be written, not treated
        as an absent value."""
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 0})
        model_702 = sunspec_connector._target.models[702][0]
        assert model_702.WDisChaRteMax.cvalue == 0
        model_702.write.assert_called()


class TestSunSpecPLimWattsFallback:
    """Neither model 702 rate setting carries an IEEE 1547 standards tag, so a
    device need not implement either.

    Inject falls back to the older indirect route -- watts converted to a
    percent of WMax, merged into 704 WMaxLimPct -- so no deployment loses
    inject-limit enforcement. Absorb has no fallback: model 704 has no
    absorb-direction limit, so it is declined. Both declines raise, so the
    server is told the control is not supported."""

    @staticmethod
    def _drop_register(sunspec_connector, name):
        """Make the device report *name* as unimplemented."""
        model_702 = sunspec_connector._target.models[702][0]
        setattr(model_702, name, MagicMock(value=None, cvalue=None))
        return model_702

    @pytest.mark.asyncio
    async def test_negative_watts_refused_before_the_route_is_chosen(self, sunspec_connector):
        """The fallback divides the watts into a percent, where a negative would
        clamp to 0% -- a full curtailment nobody asked for. It must be refused
        on this route too, not only where the register bounds it."""
        self._drop_register(sunspec_connector, "WDisChaRteMax")
        model_704 = sunspec_connector._target.models[704][0]
        model_704.write.reset_mock()

        with pytest.raises(ConnectorValueError, match="-100"):
            await sunspec_connector.update_p_lim_inj(
                {"p_lim_mode_enable": 1, "p_lim_watts": -100}
            )

        model_704.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_non_numeric_watts_refused_on_the_fallback(self, sunspec_connector):
        """A non-number must raise ConnectorValueError (Table 31 status 253),
        not an untyped exception from the arithmetic (which reports 251)."""
        self._drop_register(sunspec_connector, "WDisChaRteMax")

        with pytest.raises(ConnectorValueError):
            await sunspec_connector.update_p_lim_inj(
                {"p_lim_mode_enable": 1, "p_lim_watts": "4000"}
            )

    @pytest.mark.asyncio
    async def test_inject_falls_back_to_wmaxlimpct(self, sunspec_connector):
        """Without WDisChaRteMax, inject converts to a percent of WMax (fixture
        WMax=5000), so 4000 W -> 80% on WMaxLimPct."""
        self._drop_register(sunspec_connector, "WDisChaRteMax")
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        model_704 = sunspec_connector._target.models[704][0]
        assert model_704.WMaxLimPct.cvalue == 80
        assert model_704.WMaxLimPctEna.cvalue == 1

    @pytest.mark.asyncio
    async def test_fallback_merges_with_any_taking_the_minimum(self, sunspec_connector):
        """On the fallback route both controls share WMaxLimPct again, so the
        more restrictive of the two wins and neither clobbers the other."""
        self._drop_register(sunspec_connector, "WDisChaRteMax")
        # inj 4000 W / WMax 5000 -> 80%; any 60% is more restrictive.
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 60})
        model_704 = sunspec_connector._target.models[704][0]
        assert model_704.WMaxLimPct.cvalue == 60

    @pytest.mark.asyncio
    async def test_clearing_fallback_inject_keeps_an_active_any(self, sunspec_connector):
        """Clearing opModMaxLimWInject while opModMaxLimW remains active must
        keep the cap on, at the remaining value, rather than tearing down a
        register the other control is still using."""
        self._drop_register(sunspec_connector, "WDisChaRteMax")
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 60})
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})
        model_704 = sunspec_connector._target.models[704][0]
        assert model_704.WMaxLimPct.cvalue == 60
        assert model_704.WMaxLimPctEna.cvalue == 1

    @pytest.mark.asyncio
    async def test_clearing_inject_never_writes_a_discharge_rate_the_device_lacks(
        self, sunspec_connector
    ):
        """A device that does not declare discharge-rate limiting is not written
        to when the limit clears. Its WMax is not mirrored either, so nothing
        reaches model 702."""
        model_702 = self._drop_register(sunspec_connector, "WDisChaRteMax")
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        model_702.write.reset_mock()

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})

        model_702.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_clearing_inject_on_a_zero_discharge_rating_writes_nothing_to_model_702(
        self, sunspec_connector
    ):
        model_702 = sunspec_connector._target.models[702][0]
        model_702.WDisChaRteMaxRtg = MagicMock(value=0, cvalue=0)
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        model_702.write.reset_mock()

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})

        model_702.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_clearing_fallback_inject_drives_the_enable_low(self, sunspec_connector):
        """The fallback route raises a lever this connector owns, so unlike the
        model 702 path a teardown must still drive WMaxLimPctEna low rather than
        leave the cap outliving its event."""
        self._drop_register(sunspec_connector, "WDisChaRteMax")
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        model_704 = sunspec_connector._target.models[704][0]
        assert model_704.WMaxLimPctEna.cvalue == 1

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})
        assert model_704.WMaxLimPctEna.cvalue == 0

    @pytest.mark.asyncio
    async def test_fallback_clamps_rather_than_refusing(self, sunspec_connector, caplog):
        """A watt limit above WMax is a valid request whose *derived* percent
        overflows, so it clamps to 100 and is applied -- the deliberate contrast
        with opModMaxLimW, where the input itself is out of range."""
        import logging

        self._drop_register(sunspec_connector, "WDisChaRteMax")
        with caplog.at_level(logging.WARNING):
            await sunspec_connector.update_p_lim_inj(
                {"p_lim_mode_enable": 1, "p_lim_watts": 6000}
            )
        model_704 = sunspec_connector._target.models[704][0]
        assert model_704.WMaxLimPct.cvalue == 100
        assert any("clamping to 100" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_fallback_uses_wmaxrtg_when_wmax_unavailable(self, sunspec_connector):
        """When the settable WMax is unimplemented (None), the percent base
        falls back to the nameplate rating WMaxRtg. WMaxRtg=8000, so 2000 W
        -> 25% (not 40%, which 5000 would give)."""
        model_702 = self._drop_register(sunspec_connector, "WDisChaRteMax")
        model_702.WMax.cvalue = None
        model_702.WMaxRtg.cvalue = 8000
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 2000})
        model_704 = sunspec_connector._target.models[704][0]
        assert model_704.WMaxLimPct.cvalue == 25

    @pytest.mark.asyncio
    @pytest.mark.parametrize("missing", [None, 0])
    async def test_fallback_declined_when_neither_wmax_available(
        self, sunspec_connector, caplog, missing
    ):
        """If neither WMax nor WMaxRtg is usable, the watts cannot be turned into
        a percent. The control is declined, so the server is told it is not
        supported, rather than a cap fabricated or the dispatch reported as
        applied."""
        import logging

        model_702 = self._drop_register(sunspec_connector, "WDisChaRteMax")
        model_702.WMax.cvalue = missing
        model_702.WMaxRtg.cvalue = missing
        model_704 = sunspec_connector._target.models[704][0]
        model_704.write.reset_mock()
        with caplog.at_level(logging.WARNING), pytest.raises(
            ModeNotSupportedError, match="opModMaxLimWInject"
        ):
            await sunspec_connector.update_p_lim_inj(
                {"p_lim_mode_enable": 1, "p_lim_watts": 4000}
            )
        model_704.write.assert_not_called()
        model_704.WMaxLimPctEna.write.assert_not_called()
        assert any("WMaxRtg" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_absorb_without_register_is_declined_and_writes_nothing(
        self, sunspec_connector, caplog
    ):
        """Model 704 has no absorb-direction limit, so there is nowhere to fall
        back to. The control is declined so the server is told it is not
        supported, and the gap is logged for the operator."""
        import logging

        model_702 = self._drop_register(sunspec_connector, "WChaRteMax")
        model_704 = sunspec_connector._target.models[704][0]
        model_702.write.reset_mock()
        model_704.write.reset_mock()
        with caplog.at_level(logging.WARNING), pytest.raises(
            ModeNotSupportedError, match="opModMaxLimWAbsorb"
        ):
            await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 1, "p_lim_watts": 2500})
        model_702.write.assert_not_called()
        model_704.write.assert_not_called()
        assert any("opModMaxLimWAbsorb" in rec.message for rec in caplog.records)

    @pytest.mark.asyncio
    async def test_absorb_decline_is_logged_once_and_raised_every_time(
        self, sunspec_connector, caplog
    ):
        """A head-end re-sends the control each event and needs the refusal each
        time, while the operator needs the log line once."""
        import logging

        self._drop_register(sunspec_connector, "WChaRteMax")
        with caplog.at_level(logging.WARNING):
            for _ in range(2):
                with pytest.raises(ModeNotSupportedError):
                    await sunspec_connector.update_p_lim_abs(
                        {"p_lim_mode_enable": 1, "p_lim_watts": 2500}
                    )
            # Clearing a limit that was never applied is not an error.
            await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 0})
        assert sum("opModMaxLimWAbsorb" in r.message for r in caplog.records) == 1

    @pytest.mark.parametrize(
        ("profile", "status"),
        [("E2023", 251), ("E2018", 252)],
    )
    def test_a_declined_control_is_answered_not_supported(self, profile, status):
        """The refusal maps to Table 31 status 251, which a 2018 server gets as 252."""
        from py20305.events.response import response_code_for_dispatch_error
        from py20305.server_profile import Edition, ServerProfile

        error = ModeNotSupportedError("opModMaxLimWAbsorb not applied: no capability")
        code = response_code_for_dispatch_error(error)
        wire = ServerProfile(base=getattr(Edition, profile)).wire_response_code(code.value)
        assert wire == status


class TestSunSpecPLimMerge:
    """opModMaxLimW ("any") owns the 704 WMaxLimPct register. The merge with
    the inject slot survives for the fallback route, where a device lacking
    model 702 WDisChaRteMax puts both controls back on that one register (see
    TestSunSpecPLimWattsFallback)."""

    @pytest.mark.asyncio
    async def test_any_alone_writes_register(self, sunspec_connector):
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 75})
        model = sunspec_connector._target.models[704][0]
        assert model.WMaxLimPct.cvalue == 75

    @pytest.mark.asyncio
    async def test_clearing_all_inject_slots_disables_register(self, sunspec_connector):
        """When every inject-direction slot is cleared, the enable bit
        gets driven low instead of leaving a stale cap in place."""
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 60})
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 0})
        model = sunspec_connector._target.models[704][0]
        # The fixture's _update_enable readback sees the value we set.
        assert model.WMaxLimPctEna.cvalue == 0


class TestSunSpecGenLim:
    """CSIP-AUS opModGenLimW is a watts limit on the DER's own generation. For a
    pure generator CSIP-AUS reads it the same way as opModMaxLimW, the most
    restrictive of the two winning, so it is converted to a percent of WMax and
    joins the 704 WMaxLimPct merge (fixture WMax and WMaxRtg are 5000 W)."""

    @staticmethod
    def _models(sunspec_connector):
        models = sunspec_connector._target.models
        return models[702][0], models[704][0]

    @pytest.mark.asyncio
    async def test_gen_lim_writes_a_percent_of_wmax(self, sunspec_connector):
        _, model_704 = self._models(sunspec_connector)
        await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 1, "gen_lim_w": 2000})
        assert model_704.WMaxLimPct.cvalue == 40
        assert model_704.WMaxLimPctEna.cvalue == 1
        model_704.write.assert_called()

    @pytest.mark.asyncio
    async def test_a_translated_control_reaches_the_register(self, sunspec_connector):
        """The parameter names the translator emits are the ones the connector
        reads, so a CSIP-AUS control actually lands rather than enabling a mode
        with no value."""
        _, model_704 = self._models(sunspec_connector)
        elem = OpModGenLimW(value=3, multiplier=PowerOfTenMultiplierType(value=3))
        await _apply_through_contract(sunspec_connector, DercontrolBase(other_element=[elem]))
        assert model_704.WMaxLimPct.cvalue == 60

    @pytest.mark.asyncio
    async def test_the_more_restrictive_of_gen_lim_and_max_lim_wins(self, sunspec_connector):
        _, model_704 = self._models(sunspec_connector)
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 60})
        await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 1, "gen_lim_w": 4000})
        assert model_704.WMaxLimPct.cvalue == 60
        await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 1, "gen_lim_w": 1000})
        assert model_704.WMaxLimPct.cvalue == 20

    @pytest.mark.asyncio
    async def test_a_max_lim_cannot_loosen_an_active_gen_lim(self, sunspec_connector):
        _, model_704 = self._models(sunspec_connector)
        await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 1, "gen_lim_w": 1000})
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 90})
        assert model_704.WMaxLimPct.cvalue == 20

    @pytest.mark.asyncio
    async def test_clearing_gen_lim_keeps_an_active_max_lim(self, sunspec_connector):
        _, model_704 = self._models(sunspec_connector)
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 60})
        await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 1, "gen_lim_w": 2000})
        await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 0})
        assert model_704.WMaxLimPct.cvalue == 60
        assert model_704.WMaxLimPctEna.cvalue == 1

    @pytest.mark.asyncio
    async def test_clearing_the_only_limit_disables_the_register(self, sunspec_connector):
        _, model_704 = self._models(sunspec_connector)
        await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 1, "gen_lim_w": 2000})
        await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 0})
        assert model_704.WMaxLimPctEna.cvalue == 0

    @pytest.mark.asyncio
    async def test_clearing_an_unset_gen_lim_leaves_the_register_alone(self, sunspec_connector):
        """Event-end withdrawal sends a clear for every mode an event set, and a
        comms-loss clear sends one for every mode. Neither may rewrite a register
        that opModMaxLimW alone is holding."""
        _, model_704 = self._models(sunspec_connector)
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 60})
        model_704.write.reset_mock()
        await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 0})
        model_704.write.assert_not_called()
        assert model_704.WMaxLimPct.cvalue == 60

    @pytest.mark.asyncio
    async def test_gen_lim_follows_wmax_lowered_by_an_inject_limit(self, sunspec_connector):
        """WMaxLimPct is a percent of WMax, and an inject limit mirrors itself
        onto WMax. The percent is worked out again, so the watts stay put."""
        model_702, model_704 = self._models(sunspec_connector)
        await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 1, "gen_lim_w": 2000})
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        assert model_702.WMax.cvalue == 4000
        assert model_704.WMaxLimPct.cvalue == 50

    @pytest.mark.asyncio
    async def test_gen_lim_holds_when_an_inject_limit_restores_wmax(self, sunspec_connector):
        """The direction that overruns. Set while an inject limit has WMax at
        4000 W, 2000 W is 50%; left at 50% once WMax returns to 5000 W, the
        device would be allowed 2500 W."""
        model_702, model_704 = self._models(sunspec_connector)
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 1, "gen_lim_w": 2000})
        assert model_704.WMaxLimPct.cvalue == 50
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})
        assert model_702.WMax.cvalue == 5000
        assert model_704.WMaxLimPct.cvalue == 40
        assert model_704.WMaxLimPctEna.cvalue == 1

    @pytest.mark.asyncio
    async def test_gen_lim_is_declined_without_wmaxlimpct(self, sunspec_connector):
        _, model_704 = self._models(sunspec_connector)
        model_704.WMaxLimPct = MagicMock(value=None, cvalue=None)
        model_704.WMaxLimPctEna.cvalue = 0

        with pytest.raises(ModeNotSupportedError, match="opModGenLimW"):
            await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 1, "gen_lim_w": 2000})

        model_704.write.assert_not_called()
        assert model_704.WMaxLimPctEna.cvalue == 0

    @pytest.mark.asyncio
    async def test_gen_lim_is_declined_without_a_wmax_to_scale_by(self, sunspec_connector):
        """No WMax and no WMaxRtg leaves no way to turn watts into the percent
        the register takes. Reporting that beats posting success for a limit
        nothing holds."""
        model_702, model_704 = self._models(sunspec_connector)
        model_702.WMax = MagicMock(value=None, cvalue=None)
        model_702.WMaxRtg = MagicMock(value=None, cvalue=None)

        with pytest.raises(ModeNotSupportedError, match="opModGenLimW"):
            await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 1, "gen_lim_w": 2000})

        model_704.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_enabled_gen_lim_without_a_value_keeps_the_active_limit(
        self, sunspec_connector
    ):
        """A malformed payload is not a clear. Treating it as one would loosen
        the device from the limit it is holding."""
        _, model_704 = self._models(sunspec_connector)
        await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 1, "gen_lim_w": 2000})
        model_704.write.reset_mock()
        await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 1})
        model_704.write.assert_not_called()
        assert model_704.WMaxLimPct.cvalue == 40
        assert model_704.WMaxLimPctEna.cvalue == 1

    @pytest.mark.asyncio
    async def test_a_failed_refresh_is_retried_by_the_next_inject_clear(
        self, sunspec_connector
    ):
        """WMax is restored before the generation limit is re-expressed. If that
        second write fails, the restore must still be pending, so the retried
        clear re-expresses the limit rather than skipping it and leaving the
        looser percent on the device."""
        model_702, model_704 = self._models(sunspec_connector)
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 1, "gen_lim_w": 2000})
        assert model_704.WMaxLimPct.cvalue == 50

        model_704.write.side_effect = OSError("link dropped")
        with pytest.raises(OSError):
            await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})
        # Record what reaches the device: the failed write above already left
        # 40 in the point's in-memory value, so the point alone proves nothing.
        written: list[float] = []
        model_704.write.side_effect = lambda: written.append(model_704.WMaxLimPct.cvalue)

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 0})
        assert model_702.WMax.cvalue == 5000
        assert written and written[-1] == 40

    @pytest.mark.asyncio
    async def test_a_declined_gen_lim_is_not_applied_later_by_an_inject_limit(
        self, sunspec_connector
    ):
        """A limit the server was told is not supported must not be remembered.
        Remembered, the WMax hook re-enters it on the next inject limit, which
        then fails as opModGenLimW after model 702 was already written, and the
        stale slot blocks an unrelated opModMaxLimW clear."""
        _, model_704 = self._models(sunspec_connector)
        model_704.WMaxLimPct = MagicMock(value=None, cvalue=None)
        with pytest.raises(ModeNotSupportedError):
            await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 1, "gen_lim_w": 2000})

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 0})
        model_704.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_gen_lim_whose_write_failed_is_not_applied_later(self, sunspec_connector):
        """The server was told the limit failed, so a later inject limit must
        not put it on the device."""
        _, model_704 = self._models(sunspec_connector)
        model_704.write.side_effect = OSError("link dropped")
        with pytest.raises(OSError):
            await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 1, "gen_lim_w": 2000})

        written: list[float] = []
        model_704.write.side_effect = lambda: written.append(model_704.WMaxLimPct.cvalue)
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        assert written == []

    @pytest.mark.asyncio
    async def test_a_failed_update_keeps_the_limit_still_on_the_device(self, sunspec_connector):
        """An update that does not reach the device leaves the earlier limit in
        force there, and that is the one later re-expressed: 2000 W against the
        4000 W WMax an inject limit sets is 50%, where the failed 1000 W would
        be 25%."""
        _, model_704 = self._models(sunspec_connector)
        await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 1, "gen_lim_w": 2000})
        model_704.write.side_effect = OSError("link dropped")
        with pytest.raises(OSError):
            await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 1, "gen_lim_w": 1000})

        written: list[float] = []
        model_704.write.side_effect = lambda: written.append(model_704.WMaxLimPct.cvalue)
        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        assert written and written[-1] == 50

    @pytest.mark.asyncio
    async def test_a_clear_lowers_an_enable_left_up_by_a_failed_write(self, sunspec_connector):
        """The enable point is written before the value. When the value write
        fails, the enable stays up with nothing recorded, so the clear has to
        run anyway rather than finding nothing to do. Once it has, a second
        clear writes nothing."""
        _, model_704 = self._models(sunspec_connector)
        model_704.WMaxLimPctEna.cvalue = 0
        model_704.write.side_effect = OSError("link dropped")
        with pytest.raises(OSError):
            await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 1, "gen_lim_w": 2000})
        assert model_704.WMaxLimPctEna.cvalue == 1
        model_704.write.side_effect = None

        await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 0})
        assert model_704.WMaxLimPctEna.cvalue == 0

        model_704.WMaxLimPctEna.write.reset_mock()
        await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 0})
        model_704.WMaxLimPctEna.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_negative_gen_lim_is_refused(self, sunspec_connector):
        """A negative would become a negative percent, which the register
        clamps to a full curtailment nobody asked for."""
        _, model_704 = self._models(sunspec_connector)
        with pytest.raises(ConnectorValueError):
            await sunspec_connector.update_gen_lim({"gen_lim_mode_enable": 1, "gen_lim_w": -100})
        model_704.write.assert_not_called()


class TestSunSpecLoadLim:
    """CSIP-AUS opModLoadLimW is the maximum charge rate in watts, model 702
    WChaRteMax. opModMaxLimWAbsorb lands there too; the lower of the two active
    limits is written. Clearing one hands the register to the other while it is
    active, and any clear with none active writes the rating. The fixture's
    WChaRteMax and WChaRteMaxRtg are 5000 W."""

    @staticmethod
    def _model_702(sunspec_connector):
        return sunspec_connector._target.models[702][0]

    @pytest.mark.asyncio
    async def test_load_lim_writes_the_charge_rate_in_watts(self, sunspec_connector):
        model_702 = self._model_702(sunspec_connector)
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": 2000})
        assert model_702.WChaRteMax.cvalue == 2000
        model_702.write.assert_called()

    @pytest.mark.asyncio
    async def test_a_translated_control_reaches_the_register(self, sunspec_connector):
        model_702 = self._model_702(sunspec_connector)
        elem = OpModLoadLimW(value=3, multiplier=PowerOfTenMultiplierType(value=3))
        await _apply_through_contract(sunspec_connector, DercontrolBase(other_element=[elem]))
        assert model_702.WChaRteMax.cvalue == 3000

    @pytest.mark.asyncio
    async def test_the_lower_of_load_lim_and_absorb_lim_is_written(self, sunspec_connector):
        model_702 = self._model_702(sunspec_connector)
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 1, "p_lim_watts": 3000})
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": 2000})
        assert model_702.WChaRteMax.cvalue == 2000
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": 4000})
        assert model_702.WChaRteMax.cvalue == 3000

    @pytest.mark.asyncio
    async def test_an_absorb_lim_cannot_loosen_an_active_load_lim(self, sunspec_connector):
        model_702 = self._model_702(sunspec_connector)
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": 1500})
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 1, "p_lim_watts": 4500})
        assert model_702.WChaRteMax.cvalue == 1500

    @pytest.mark.asyncio
    async def test_clearing_load_lim_writes_an_active_absorb_lim(self, sunspec_connector):
        model_702 = self._model_702(sunspec_connector)
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 1, "p_lim_watts": 3000})
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": 1000})
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 0})
        assert model_702.WChaRteMax.cvalue == 3000

    @pytest.mark.asyncio
    async def test_clearing_absorb_lim_writes_an_active_load_lim(self, sunspec_connector):
        model_702 = self._model_702(sunspec_connector)
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": 2500})
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 1, "p_lim_watts": 1000})
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 0})
        assert model_702.WChaRteMax.cvalue == 2500

    @pytest.mark.asyncio
    async def test_clearing_the_last_charge_limit_restores_the_devices_own_setting(
        self, sunspec_connector
    ):
        """A default without a charge limit is a default with none, so the
        ended event's value must not stay in force. The register goes back to
        the installer's setMaxChargeRateW from before the event, not to the
        nameplate."""
        model_702 = self._model_702(sunspec_connector)
        model_702.WChaRteMax.cvalue = 3000
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": 0})
        assert model_702.WChaRteMax.cvalue == 0
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 0})
        assert model_702.WChaRteMax.cvalue == 3000

    @pytest.mark.asyncio
    async def test_a_charge_clear_with_nothing_captured_lifts_a_zero_setting_to_the_rating(
        self, sunspec_connector
    ):
        """A 0 W setting with nothing captured is a 0 W limit a restart left
        behind. Keeping it would leave the battery unable to charge."""
        model_702 = self._model_702(sunspec_connector)
        model_702.WChaRteMax.cvalue = 0
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 0})
        assert model_702.WChaRteMax.cvalue == 5000

    @pytest.mark.asyncio
    async def test_clearing_the_absorb_limit_alone_writes_the_rating(self, sunspec_connector):
        model_702 = self._model_702(sunspec_connector)
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 1, "p_lim_watts": 1000})
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 0})
        assert model_702.WChaRteMax.cvalue == 5000

    @pytest.mark.asyncio
    async def test_the_rating_follows_only_the_last_clear(self, sunspec_connector):
        model_702 = self._model_702(sunspec_connector)
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": 2000})
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 1, "p_lim_watts": 1000})
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 0})
        assert model_702.WChaRteMax.cvalue == 1000
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 0})
        assert model_702.WChaRteMax.cvalue == 5000

    @pytest.mark.asyncio
    async def test_a_failed_clear_is_retried_by_the_next_clear(self, sunspec_connector):
        model_702 = self._model_702(sunspec_connector)
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": 2000})
        model_702.write.side_effect = OSError("link dropped")
        with pytest.raises(OSError):
            await sunspec_connector.update_load_lim({"load_lim_mode_enable": 0})

        written: list[float] = []
        model_702.write.side_effect = lambda: written.append(model_702.WChaRteMax.cvalue)
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 0})
        assert written == [5000]

    @pytest.mark.asyncio
    async def test_a_restart_during_an_event_does_not_strand_the_battery(
        self, sunspec_connector
    ):
        """A restart empties the record while a 0 W limit is on the device. The
        event's clear finds nothing recorded and must still put the register
        back, and a later event must not end at 0 W either."""
        model_702 = self._model_702(sunspec_connector)
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": 0})
        assert model_702.WChaRteMax.cvalue == 0

        # The restart: nothing held in memory survives it.
        sunspec_connector._charge_limits = {"abs": None, "load": None}
        sunspec_connector._charge_baseline = None
        sunspec_connector._charge_cleared_to = None
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 0})
        assert model_702.WChaRteMax.cvalue == 5000

        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": 2000})
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 0})
        assert model_702.WChaRteMax.cvalue == 5000

    @pytest.mark.asyncio
    async def test_a_charge_clear_with_no_limit_recorded_leaves_the_setting(
        self, sunspec_connector
    ):
        """Every event end clears every mode. A device the installer set below
        nameplate keeps that setting when no charge limit was ever applied."""
        model_702 = self._model_702(sunspec_connector)
        model_702.WChaRteMax.cvalue = 3000
        model_702.write.reset_mock()
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 0})
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 0})
        assert model_702.WChaRteMax.cvalue == 3000
        model_702.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_charge_clear_after_an_earlier_clear_leaves_a_later_setting(
        self, sunspec_connector
    ):
        """Once a limit has cleared, a later clear with no limit in force does
        not write the captured value over a setting changed since."""
        model_702 = self._model_702(sunspec_connector)
        model_702.WChaRteMax.cvalue = 4000
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": 2000})
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 0})
        assert model_702.WChaRteMax.cvalue == 4000
        model_702.WChaRteMax.cvalue = 3500  # the installer changes the setting
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 0})
        assert model_702.WChaRteMax.cvalue == 3500

    @pytest.mark.asyncio
    async def test_a_clear_writes_nothing_without_charge_rate_limiting(self, sunspec_connector):
        """A PV inverter answers the dispatcher's clears without a write: it
        declares no charge rate, so there is no register to set."""
        model_702 = self._model_702(sunspec_connector)
        model_702.WChaRteMaxRtg = MagicMock(value=0, cvalue=0)
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 0})
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 0})
        model_702.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_enabled_load_lim_without_a_value_keeps_the_active_limit(
        self, sunspec_connector
    ):
        model_702 = self._model_702(sunspec_connector)
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 1, "p_lim_watts": 3000})
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": 1000})
        model_702.write.reset_mock()
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1})
        model_702.write.assert_not_called()
        assert model_702.WChaRteMax.cvalue == 1000

    @pytest.mark.asyncio
    async def test_a_failed_update_keeps_the_limit_still_on_the_device(self, sunspec_connector):
        """1000 W did not reach the device, so 2000 W is what holds there, and
        it is what a later absorb limit is compared with."""
        model_702 = self._model_702(sunspec_connector)
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": 2000})
        model_702.write.side_effect = OSError("link dropped")
        with pytest.raises(OSError):
            await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": 1000})

        written: list[float] = []
        model_702.write.side_effect = lambda: written.append(model_702.WChaRteMax.cvalue)
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 1, "p_lim_watts": 3000})
        assert written == [2000]

    @pytest.mark.asyncio
    async def test_a_load_lim_above_the_rating_is_written_as_the_rating(self, sunspec_connector):
        """A limit above what the device can charge at does not bind; it is not
        an error. 10 kW against the fixture's 5 kW rating at W_SF=-1 would
        encode to 100000, outside the register, so writing it as asked fails a
        control the device already satisfies (the LOA-02 precondition sends
        10 kW)."""
        model_702 = self._model_702(sunspec_connector)
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": 10000})
        assert model_702.WChaRteMax.cvalue == 5000

    @pytest.mark.asyncio
    async def test_an_absorb_lim_above_the_rating_is_written_as_the_rating(
        self, sunspec_connector
    ):
        model_702 = self._model_702(sunspec_connector)
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 1, "p_lim_watts": 10000})
        assert model_702.WChaRteMax.cvalue == 5000

    @pytest.mark.asyncio
    async def test_a_clamped_limit_loses_to_a_lower_one_and_returns_to_the_rating(
        self, sunspec_connector
    ):
        """A 10 kW load limit held to the 5 kW rating loses to a 4 kW absorb
        limit, and once the absorb limit clears the register returns to the
        rating."""
        model_702 = self._model_702(sunspec_connector)
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": 10000})
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 1, "p_lim_watts": 4000})
        assert model_702.WChaRteMax.cvalue == 4000
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 0})
        assert model_702.WChaRteMax.cvalue == 5000

    @pytest.mark.asyncio
    async def test_a_failed_clear_keeps_the_limit_and_can_be_retried(self, sunspec_connector):
        """The device still holds 1000 W after a clear whose write failed, so the
        record does too, and the retried clear hands the register to the absorb
        limit."""
        model_702 = self._model_702(sunspec_connector)
        await sunspec_connector.update_p_lim_abs({"p_lim_mode_enable": 1, "p_lim_watts": 3000})
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": 1000})
        model_702.write.side_effect = OSError("link dropped")
        with pytest.raises(OSError):
            await sunspec_connector.update_load_lim({"load_lim_mode_enable": 0})

        written: list[float] = []
        model_702.write.side_effect = lambda: written.append(model_702.WChaRteMax.cvalue)
        await sunspec_connector.update_load_lim({"load_lim_mode_enable": 0})
        assert written == [3000]

    def test_an_unencodable_charge_limit_is_refused_typed(self, sunspec_connector):
        """A value held to the rating fits the register when the rating does. A
        rating that does not fit at W_SF -1 still gets a typed refusal, and the
        record is not changed."""
        model_702 = self._model_702(sunspec_connector)
        model_702.WChaRteMaxRtg = MagicMock(value=1, cvalue=100000)
        with pytest.raises(ConnectorValueError):
            sunspec_connector._set_charge_limit("load", 10000, model_702)
        assert sunspec_connector._charge_limits["load"] is None
        model_702.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_load_lim_is_declined_without_wcharte_max(self, sunspec_connector):
        model_702 = self._model_702(sunspec_connector)
        model_702.WChaRteMax = MagicMock(value=None, cvalue=None)
        with pytest.raises(ModeNotSupportedError, match="opModLoadLimW"):
            await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": 2000})
        model_702.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_load_lim_is_declined_without_a_charge_rate_rating(self, sunspec_connector):
        """A device mapping WChaRteMax without supporting it reads the register
        as a number; the zero rating is what says it cannot limit charge."""
        model_702 = self._model_702(sunspec_connector)
        model_702.WChaRteMaxRtg = MagicMock(value=0, cvalue=0)
        with pytest.raises(ModeNotSupportedError, match="opModLoadLimW"):
            await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": 2000})
        model_702.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_negative_load_lim_is_refused(self, sunspec_connector):
        model_702 = self._model_702(sunspec_connector)
        with pytest.raises(ConnectorValueError):
            await sunspec_connector.update_load_lim({"load_lim_mode_enable": 1, "load_lim_w": -100})
        model_702.write.assert_not_called()


class TestSunSpecScanReadiness:
    """Verify the post-scan readiness check retries when WMaxRtg is None."""

    def test_scan_retries_when_nameplate_not_ready(self):
        """Scan succeeds but WMaxRtg is None on first read; retry succeeds."""
        mock_target = _make_mock_target()
        model702 = mock_target.models[702][0]

        # First read returns None, second returns a real value
        read_count = 0
        original_value = model702.WMaxRtg.value

        def side_effect():
            nonlocal read_count
            read_count += 1
            if read_count <= 1:
                model702.WMaxRtg.value = None
            else:
                model702.WMaxRtg.value = original_value

        model702.read.side_effect = side_effect

        with patch.dict(
            "sys.modules",
            {
                "sunspec2": MagicMock(),
                "sunspec2.modbus": MagicMock(),
                "sunspec2.modbus.client": MagicMock(),
            },
        ):
            import sunspec2.modbus.client as mock_client

            mock_client.SunSpecModbusClientDeviceTCP = MagicMock(return_value=mock_target)

            from py20305.connectors.sunspec._modbus import (
                SunSpecModbusConnector as ConnectorSunSpec,
            )

            connector = ConnectorSunSpec(host="127.0.0.1", port=8502, scan_retry_delay=0.0)
            assert connector._target is mock_target

    def test_scan_raises_after_all_retries_fail(self):
        """All scan attempts fail → ConnectorConnectionError raised."""
        from py20305.connectors.base import ConnectorConnectionError

        mock_target = _make_mock_target()
        mock_target.scan.side_effect = Exception("connection refused")

        with patch.dict(
            "sys.modules",
            {
                "sunspec2": MagicMock(),
                "sunspec2.modbus": MagicMock(),
                "sunspec2.modbus.client": MagicMock(),
            },
        ):
            import sunspec2.modbus.client as mock_client

            mock_client.SunSpecModbusClientDeviceTCP = MagicMock(return_value=mock_target)

            from py20305.connectors.sunspec._modbus import (
                SunSpecModbusConnector as ConnectorSunSpec,
            )

            with pytest.raises(ConnectorConnectionError, match="failed after"):
                ConnectorSunSpec(host="127.0.0.1", port=8502, scan_retry_delay=0.0)

    def test_readiness_check_verifies_model_702(self):
        """Scan succeeds but model 702 WMaxRtg stays None → retries and fails."""
        from py20305.connectors.base import ConnectorConnectionError

        mock_target = _make_mock_target()
        model702 = mock_target.models[702][0]
        model702.WMaxRtg.value = None

        with patch.dict(
            "sys.modules",
            {
                "sunspec2": MagicMock(),
                "sunspec2.modbus": MagicMock(),
                "sunspec2.modbus.client": MagicMock(),
            },
        ):
            import sunspec2.modbus.client as mock_client

            mock_client.SunSpecModbusClientDeviceTCP = MagicMock(return_value=mock_target)

            from py20305.connectors.sunspec._modbus import (
                SunSpecModbusConnector as ConnectorSunSpec,
            )

            with pytest.raises(ConnectorConnectionError, match="WMaxRtg"):
                ConnectorSunSpec(host="127.0.0.1", port=8502, scan_retry_delay=0.0)

    def test_readiness_check_verifies_w_sf(self):
        """Scan succeeds but W_SF stays None → retries and fails."""
        from py20305.connectors.base import ConnectorConnectionError

        mock_target = _make_mock_target()
        model702 = mock_target.models[702][0]
        model702.W_SF.value = None

        with patch.dict(
            "sys.modules",
            {
                "sunspec2": MagicMock(),
                "sunspec2.modbus": MagicMock(),
                "sunspec2.modbus.client": MagicMock(),
            },
        ):
            import sunspec2.modbus.client as mock_client

            mock_client.SunSpecModbusClientDeviceTCP = MagicMock(return_value=mock_target)

            from py20305.connectors.sunspec._modbus import (
                SunSpecModbusConnector as ConnectorSunSpec,
            )

            with pytest.raises(ConnectorConnectionError, match="W_SF"):
                ConnectorSunSpec(host="127.0.0.1", port=8502, scan_retry_delay=0.0)


class TestSunSpecScanFailFast:
    """Permanent Modbus exceptions (codes 1-4) bail out of the scan retry
    loop after one attempt -- no back-off sleep, no second/third try.

    Root cause: with multiple devices returning Modbus
    exception 4 (server failure / model not present), the per-cycle
    3 x retry_delay back-off was saturating the asyncio event loop
    the API server runs on, queuing GET / behind 22 s of dead time.
    """

    @pytest.mark.parametrize(
        "msg",
        [
            # TCP read format (pysunspec2 modbus.py:682) -- the format
            # produced by reads against TCP Modbus servers.
            "Modbus exception 1: addr: 40000 count: 70",  # ILLEGAL FUNCTION
            "Modbus exception 2: addr: 40070 count: 123",  # ILLEGAL DATA ADDRESS
            "Modbus exception 3: addr: 40225 count: 52",  # ILLEGAL DATA VALUE
            "Modbus exception 4: addr: 41068 count: 9",  # SLAVE DEVICE FAILURE
            # RTU read format (modbus.py:313) -- no addr/count suffix.
            # Real-world surface for serial deployments (e.g. Wago PFC200).
            "Modbus exception 1",
            "Modbus exception 4",
            # Write format (modbus.py:412/472/784/837) -- colon BEFORE the
            # digit. Reads don't emit this today, but the classifier is
            # also reused by future write-fail-fast and the format is on
            # the same exception class.
            "Modbus exception: 2",
            "Modbus exception: 4",
        ],
    )
    def test_permanent_modbus_error_does_not_retry(self, msg: str):
        """Codes 1-4 raise after the first attempt -- no retry, no sleep."""
        from py20305.connectors.base import ConnectorConnectionError

        mock_target = _make_mock_target()
        mock_target.scan.side_effect = Exception(msg)

        with patch.dict(
            "sys.modules",
            {
                "sunspec2": MagicMock(),
                "sunspec2.modbus": MagicMock(),
                "sunspec2.modbus.client": MagicMock(),
            },
        ):
            import sunspec2.modbus.client as mock_client

            mock_client.SunSpecModbusClientDeviceTCP = MagicMock(return_value=mock_target)

            from py20305.connectors.sunspec._modbus import (
                SunSpecModbusConnector as ConnectorSunSpec,
            )

            with pytest.raises(ConnectorConnectionError, match="failed after"):
                # retry_delay=10s would make a 3-attempt run take 20s
                # if we DID retry. Test will hang/time-out under regression.
                ConnectorSunSpec(host="127.0.0.1", port=8502, scan_retries=3, scan_retry_delay=10.0)

        # Permanent error path: exactly ONE scan attempt, no retries.
        assert mock_target.scan.call_count == 1, (
            f"Permanent Modbus error must fail-fast on first attempt, but scan() "
            f"was called {mock_target.scan.call_count} times"
        )

    def test_transient_error_still_retries(self):
        """Non-Modbus-protocol errors (e.g. connection refused) keep the
        existing 3-attempt back-off behavior."""
        from py20305.connectors.base import ConnectorConnectionError

        mock_target = _make_mock_target()
        mock_target.scan.side_effect = Exception("connection refused")

        with patch.dict(
            "sys.modules",
            {
                "sunspec2": MagicMock(),
                "sunspec2.modbus": MagicMock(),
                "sunspec2.modbus.client": MagicMock(),
            },
        ):
            import sunspec2.modbus.client as mock_client

            mock_client.SunSpecModbusClientDeviceTCP = MagicMock(return_value=mock_target)

            from py20305.connectors.sunspec._modbus import (
                SunSpecModbusConnector as ConnectorSunSpec,
            )

            with pytest.raises(ConnectorConnectionError, match="failed after"):
                ConnectorSunSpec(host="127.0.0.1", port=8502, scan_retries=3, scan_retry_delay=0.0)

        # Transient error path: all 3 attempts consumed.
        assert mock_target.scan.call_count == 3, (
            f"Transient errors must retry up to scan_retries; got "
            f"{mock_target.scan.call_count} attempts"
        )

    @pytest.mark.parametrize(
        "msg",
        [
            "Modbus exception 5: ack",  # ACKNOWLEDGE
            "Modbus exception 6: slave busy",  # SLAVE DEVICE BUSY
            "Modbus exception 8: memory parity",  # MEMORY PARITY ERROR
            "Modbus exception 11: gateway target failed",  # GATEWAY TARGET FAILED
        ],
    )
    def test_modbus_codes_5_through_11_are_transient(self, msg: str):
        """Codes 5/6/8/11 (server busy, gateway issues, parity) are transient
        -- the existing 3-attempt back-off still applies."""
        from py20305.connectors.base import ConnectorConnectionError

        mock_target = _make_mock_target()
        mock_target.scan.side_effect = Exception(msg)

        with patch.dict(
            "sys.modules",
            {
                "sunspec2": MagicMock(),
                "sunspec2.modbus": MagicMock(),
                "sunspec2.modbus.client": MagicMock(),
            },
        ):
            import sunspec2.modbus.client as mock_client

            mock_client.SunSpecModbusClientDeviceTCP = MagicMock(return_value=mock_target)

            from py20305.connectors.sunspec._modbus import (
                SunSpecModbusConnector as ConnectorSunSpec,
            )

            with pytest.raises(ConnectorConnectionError):
                ConnectorSunSpec(host="127.0.0.1", port=8502, scan_retries=3, scan_retry_delay=0.0)

        assert mock_target.scan.call_count == 3, (
            f"Transient Modbus exception {msg!r} must retry up to scan_retries; "
            f"got {mock_target.scan.call_count} attempts"
        )

    def test_helper_classifies_permanent_vs_transient(self):
        """``_is_permanent_modbus_error`` must classify exception codes
        per the MODBUS Application Protocol spec across every format
        pysunspec2 emits."""
        from py20305.connectors.sunspec._modbus import _is_permanent_modbus_error

        # Permanent (1-4) across all three pysunspec2 emit formats:
        # TCP read (with addr/count), RTU read (bare), write (colon-digit).
        for code in (1, 2, 3, 4):
            assert _is_permanent_modbus_error(
                Exception(f"Modbus exception {code}: addr: 40000 count: 1")
            ), f"code {code} must be classified permanent (TCP read format)"
            assert _is_permanent_modbus_error(Exception(f"Modbus exception {code}")), (
                f"code {code} must be classified permanent (RTU read format)"
            )
            assert _is_permanent_modbus_error(Exception(f"Modbus exception: {code}")), (
                f"code {code} must be classified permanent (write format)"
            )

        # Transient (5/6/8/10/11) across the same three formats.
        for code in (5, 6, 8, 10, 11):
            assert not _is_permanent_modbus_error(Exception(f"Modbus exception {code}: ...")), (
                f"code {code} must be classified transient (TCP read format)"
            )
            assert not _is_permanent_modbus_error(Exception(f"Modbus exception {code}")), (
                f"code {code} must be classified transient (RTU read format)"
            )
            assert not _is_permanent_modbus_error(Exception(f"Modbus exception: {code}")), (
                f"code {code} must be classified transient (write format)"
            )

        # Non-Modbus errors are NOT permanent (must retry like network issues)
        assert not _is_permanent_modbus_error(Exception("connection refused"))
        assert not _is_permanent_modbus_error(TimeoutError("read timed out"))
        assert not _is_permanent_modbus_error(OSError("broken pipe"))

    def test_pysunspec2_exception_formats_match_classifier(self):
        """Lock the contract against pysunspec2's actual emit strings.

        ``sunspec2.modbus.modbus.ModbusClientException`` is what every
        transport raises on protocol exceptions. As of pysunspec2 1.3.5
        it uses three distinct format strings depending on call site:

          * TCP read  (modbus.py:682):  "Modbus exception N: addr: A count: C"
          * RTU read  (modbus.py:313):  "Modbus exception N"
          * TCP/RTU write
            (modbus.py:412/472/784/837): "Modbus exception: N"

        If a future pysunspec2 release reformats any of these (or adds a
        fourth call site that takes a different shape), the classifier
        silently stops mitigating the stall on that path. Constructing
        the exception with each format directly verifies the regex
        survives the round-trip through the real exception class.
        """
        from sunspec2.modbus.modbus import ModbusClientException  # type: ignore[import-untyped]

        from py20305.connectors.sunspec._modbus import _is_permanent_modbus_error

        for code in (1, 2, 3, 4):
            tcp_read = ModbusClientException(f"Modbus exception {code}: addr: 40070 count: 123")
            rtu_read = ModbusClientException(f"Modbus exception {code}")
            write_path = ModbusClientException(f"Modbus exception: {code}")

            for fmt_name, exc in [
                ("TCP read", tcp_read),
                ("RTU read", rtu_read),
                ("write", write_path),
            ]:
                assert _is_permanent_modbus_error(exc), (
                    f"pysunspec2 {fmt_name} format for code {code} no longer "
                    f"matches _MODBUS_EXCEPTION_RE: {str(exc)!r}"
                )


class TestSunSpecGetModelFailFast:
    """``_get_model`` must skip the reconnect-and-retry on permanent Modbus
    errors -- same fail-fast contract as scan-time, applied to the per-cycle
    read path. Without this, a server that loses a model block at runtime
    (firmware update, register-map change) would burn a TCP reconnect on
    every fetch (narrow-scoped to avoid the stall)."""

    @pytest.mark.parametrize(
        "msg",
        [
            "Modbus exception 4: addr: 40000 count: 1",  # TCP read
            "Modbus exception 4",  # RTU read
            "Modbus exception: 4",  # write path
        ],
    )
    def test_get_model_skips_reconnect_on_permanent_error(self, sunspec_connector, msg: str):
        """Permanent Modbus error → no reconnect, no retry, raise immediately.

        Parametrized across the three pysunspec2 emit formats so an RTU
        deployment surfacing the bare ``"Modbus exception 4"`` form
        also fails fast.
        """
        from py20305.connectors.base import ConnectorConnectionError

        model = sunspec_connector._target.models[701][0]
        model.read = MagicMock(side_effect=Exception(msg))

        with pytest.raises(ConnectorConnectionError, match="Permanent Modbus error"):
            sunspec_connector._get_model(701)

        # Critical: no reconnect attempted on permanent errors. A reconnect
        # per cycle per misconfigured device is exactly the loop-saturating
        # behavior the mitigation is about.
        sunspec_connector._target.disconnect.assert_not_called()
        sunspec_connector._target.connect.assert_not_called()
        # Read called exactly once -- no second-attempt after reconnect.
        assert model.read.call_count == 1

    def test_get_model_still_reconnects_on_transient_error(self, sunspec_connector):
        """Non-permanent errors keep the existing reconnect+retry behavior
        (regression guard for ``test_get_model_reconnects_on_read_failure``)."""
        model = sunspec_connector._target.models[701][0]
        call_count = 0

        def read_side_effect():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise BrokenPipeError("Broken pipe")

        model.read = MagicMock(side_effect=read_side_effect)

        result = sunspec_connector._get_model(701)
        assert result is model
        assert call_count == 2
        sunspec_connector._target.disconnect.assert_called_once()
        sunspec_connector._target.connect.assert_called_once()


class TestSunSpecReconnect:
    """Verify automatic reconnection on broken pipe / connection errors."""

    def test_get_model_reconnects_on_read_failure(self, sunspec_connector):
        """First read raises (broken pipe), reconnect succeeds, retry read works."""
        model = sunspec_connector._target.models[701][0]
        call_count = 0

        def read_side_effect():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise BrokenPipeError("Broken pipe")

        model.read = MagicMock(side_effect=read_side_effect)

        result = sunspec_connector._get_model(701)
        assert result is model
        assert call_count == 2
        sunspec_connector._target.disconnect.assert_called_once()
        sunspec_connector._target.connect.assert_called_once()

    def test_get_model_raises_after_reconnect_failure(self, sunspec_connector):
        """Read fails, reconnect fails → ConnectorConnectionError raised."""
        from py20305.connectors.base import ConnectorConnectionError

        model = sunspec_connector._target.models[701][0]
        model.read = MagicMock(side_effect=BrokenPipeError("Broken pipe"))
        sunspec_connector._target.connect.side_effect = Exception("Connection refused")

        with pytest.raises(ConnectorConnectionError, match="reconnection failed"):
            sunspec_connector._get_model(701)

    def test_get_model_raises_after_retry_read_failure(self, sunspec_connector):
        """Read fails, reconnect succeeds, retry read also fails → raises."""
        from py20305.connectors.base import ConnectorConnectionError

        model = sunspec_connector._target.models[701][0]
        model.read = MagicMock(side_effect=BrokenPipeError("Broken pipe"))

        with pytest.raises(ConnectorConnectionError, match="after reconnect"):
            sunspec_connector._get_model(701)


class TestSunSpecAdoptTimeout:
    def test_adopt_curve_timeout(self, sunspec_connector):
        model = sunspec_connector._target.models[705][0]
        model.AdptCrvRslt.value = 0  # stays in-progress

        with pytest.raises(ConnectorTimeoutError, match="timed out"):
            sunspec_connector._adopt_curve(model, timeout=1)

    def test_adopt_curve_failure(self, sunspec_connector):
        model = sunspec_connector._target.models[705][0]
        model.AdptCrvRslt.value = 2  # failure

        with pytest.raises(ConnectorWriteError, match="failed"):
            sunspec_connector._adopt_curve(model, timeout=1)

    def test_adopt_curve_success(self, sunspec_connector):
        model = sunspec_connector._target.models[705][0]
        model.AdptCrvRslt.value = 1
        assert sunspec_connector._adopt_curve(model) is True


class TestSunSpecTransport:
    """Verify transport selection dispatches to the correct pysunspec2 client."""

    def _make_connector(self, mock_client: MagicMock, **kwargs: object):
        """Import and instantiate ConnectorSunSpec inside the mock context."""
        from py20305.connectors.sunspec._modbus import SunSpecModbusConnector as ConnectorSunSpec

        return ConnectorSunSpec(**kwargs, scan_retry_delay=0.0)  # type: ignore[arg-type]

    @pytest.fixture(autouse=True)
    def _sunspec_modules(self):
        """Patch sunspec2 modules and expose mock client classes."""
        self.mock_target = _make_mock_target()
        with patch.dict(
            "sys.modules",
            {
                "sunspec2": MagicMock(),
                "sunspec2.modbus": MagicMock(),
                "sunspec2.modbus.client": MagicMock(),
            },
        ):
            import sunspec2.modbus.client as mock_client

            mock_client.SunSpecModbusClientDeviceTCP = MagicMock(
                return_value=self.mock_target,
            )
            mock_client.SunSpecModbusClientDeviceRTU = MagicMock(
                return_value=self.mock_target,
            )
            self.mock_client = mock_client
            yield

    def test_tcp_is_default(self):
        """No transport arg defaults to TCP client (backward compat)."""
        self._make_connector(self.mock_client, host="10.0.0.1", port=502)
        self.mock_client.SunSpecModbusClientDeviceTCP.assert_called_once_with(
            slave_id=1,
            ipaddr="10.0.0.1",
            ipport=502,
            timeout=5,
        )
        self.mock_client.SunSpecModbusClientDeviceRTU.assert_not_called()

    def test_tcp_explicit(self):
        """Explicit transport='tcp' uses TCP client."""
        self._make_connector(
            self.mock_client,
            transport="tcp",
            host="10.0.0.1",
            port=502,
        )
        self.mock_client.SunSpecModbusClientDeviceTCP.assert_called_once_with(
            slave_id=1,
            ipaddr="10.0.0.1",
            ipport=502,
            timeout=5,
        )

    def test_rtu_transport(self):
        """RTU transport uses SunSpecModbusClientDeviceRTU with mapped params."""
        self._make_connector(
            self.mock_client,
            transport="rtu",
            serial_port="/dev/ttyUSB0",
            baudrate=19200,
            parity="E",
            unit_id=3,
        )
        self.mock_client.SunSpecModbusClientDeviceRTU.assert_called_once_with(
            slave_id=3,
            name="/dev/ttyUSB0",
            baudrate=19200,
            parity="E",
            timeout=5,
        )
        self.mock_client.SunSpecModbusClientDeviceTCP.assert_not_called()

    def test_tcp_tls_transport(self):
        """TCP/TLS transport uses TCP client with tls=True and cert paths."""
        self._make_connector(
            self.mock_client,
            transport="tcp+tls",
            host="inverter.local",
            port=8502,
            ca_path="/certs/ca.pem",
            cert_path="/certs/cert.pem",
            key_path="/certs/key.pem",
        )
        self.mock_client.SunSpecModbusClientDeviceTCP.assert_called_once_with(
            slave_id=1,
            ipaddr="inverter.local",
            ipport=8502,
            timeout=5,
            tls=True,
            cafile="/certs/ca.pem",
            certfile="/certs/cert.pem",
            keyfile="/certs/key.pem",
            insecure_skip_tls_verify=False,
        )

    def test_tcp_tls_insecure(self):
        """insecure=True maps to insecure_skip_tls_verify=True."""
        self._make_connector(
            self.mock_client,
            transport="tcp+tls",
            host="inverter.local",
            port=8502,
            insecure=True,
        )
        call_kwargs = self.mock_client.SunSpecModbusClientDeviceTCP.call_args[1]
        assert call_kwargs["tls"] is True
        assert call_kwargs["insecure_skip_tls_verify"] is True

    def test_invalid_transport_raises(self):
        """Unknown transport value raises ValueError."""
        with pytest.raises(ValueError, match="Unknown transport 'udp'"):
            self._make_connector(self.mock_client, transport="udp")

    def test_rtu_ignores_host_port(self):
        """RTU transport with host/port still uses RTU client, not TCP."""
        self._make_connector(
            self.mock_client,
            transport="rtu",
            host="10.0.0.1",
            port=502,
            serial_port="/dev/ttyS0",
        )
        self.mock_client.SunSpecModbusClientDeviceRTU.assert_called_once()
        self.mock_client.SunSpecModbusClientDeviceTCP.assert_not_called()


class TestConstQEndToEnd:
    """End-to-end (translator -> connector) coverage for opModFixedVar.

    The watts/percent and percent-scaling bugs shipped because the translator
    and connector were only tested in isolation, with mismatched unit
    conventions that cancelled out per-layer. This drives the real chain:
    a 2030.5 opModFixedVar -> the element conversion -> update_const_q -> register.
    """

    @pytest.mark.asyncio
    async def test_opmodfixedvar_5300_writes_53_percent(self, sunspec_connector):
        # opModFixedVar.value is IEEE PerCent (hundredths): 5300 = 53%.
        base = DercontrolBase(
            op_mod_fixed_var=FixedVarControlType(
                ref_type=DerunitRefType(value=2),
                value=SignedPerCent(value=5300),
            )
        )
        await _apply_through_contract(sunspec_connector, base)
        model = sunspec_connector._target.models[704][0]
        # 53%, not 5300% (the latter overflowed the int16 VarSetPct register).
        assert model.VarSetPct.cvalue == 53.0


class TestConstQSetMaxWEndToEnd:
    """opModFixedVar with refType %setMaxW, from the 2030.5 element to the register."""

    @pytest.mark.asyncio
    async def test_a_positive_set_max_w_setpoint_is_written_as_w_max_pct(self, sunspec_connector):
        base = DercontrolBase(
            op_mod_fixed_var=FixedVarControlType(
                ref_type=DerunitRefType(value=1), value=SignedPerCent(value=5300)
            )
        )
        await _apply_through_contract(sunspec_connector, base)
        model = sunspec_connector._target.models[704][0]
        assert model.VarSetMod.value == 0
        assert model.VarSetPct.cvalue == 53.0

    @pytest.mark.asyncio
    async def test_a_negative_set_max_w_setpoint_is_declined(self, sunspec_connector):
        base = DercontrolBase(
            op_mod_fixed_var=FixedVarControlType(
                ref_type=DerunitRefType(value=1), value=SignedPerCent(value=-2000)
            )
        )
        model = sunspec_connector._target.models[704][0]
        model.write.reset_mock()
        with pytest.raises(ModeNotSupportedError):
            await _apply_through_contract(sunspec_connector, base)
        model.write.assert_not_called()

    def test_a_setpoint_without_a_reference_type_is_not_given_one(self):
        """refType is required by the schema; a missing one must not read as %setMaxW."""
        _method, params = Controls().translate(
            "opModFixedVar", {"enabled": True, "value": {"value": 5300}}
        )
        assert params["ref_type"] is None


class TestFixedWEndToEnd:
    """End-to-end (translator -> connector) coverage for opModFixedW.

    Same percent-scale class as const_q: the translator emits a percent and the
    connector must write it straight to WSetPct.cvalue. The previous *100 drove
    a 50% setpoint to 5000% on the wire."""

    @pytest.mark.asyncio
    async def test_opmodfixedw_5000_writes_50_percent(self, sunspec_connector):
        # opModFixedW.value is IEEE SignedPerCent (hundredths): 5000 = 50%.
        base = DercontrolBase(op_mod_fixed_w=SignedPerCentControlType(value=5000))
        await _apply_through_contract(sunspec_connector, base)
        model = sunspec_connector._target.models[704][0]
        assert model.WSetPct.cvalue == 50.0  # 50%, not 5000%
        assert model.WSetMod.value == 0  # W_MAX_PCT (percent of WMax)


class TestRateSettingCapabilityDetection:
    """A device that maps a rate setting without supporting it.

    The register reads back as a number -- typically 0 -- rather than as
    unimplemented, so a check for "is the value None" concludes the device can
    be limited that way. It cannot: the write comes back as a Modbus exception
    and the limit is never applied, where the percent-of-WMax fallback would
    have worked. The nameplate is the honest signal, since a device that limits
    discharge publishes a non-zero maximum discharge rate to say so.
    """

    @staticmethod
    def _present_but_unsupported(model_702, direction="dis"):
        """Shape a real device reports when it maps the register, unsupported."""
        setting = "WDisChaRteMax" if direction == "dis" else "WChaRteMax"
        rating = setting + "Rtg"
        setattr(model_702, setting, MagicMock(value=0, cvalue=0))
        setattr(model_702, rating, MagicMock(value=0, cvalue=0))

    @pytest.mark.asyncio
    async def test_inject_falls_back_when_the_rating_is_zero(self, sunspec_connector):
        model_702 = sunspec_connector._target.models[702][0]
        self._present_but_unsupported(model_702)

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 3000})

        # The rate setting is left alone and the limit goes the percent route:
        # 3000 W of this device's 5000 W WMax is 60%.
        assert model_702.WDisChaRteMax.cvalue == 0
        model_704 = sunspec_connector._target.models[704][0]
        assert model_704.WMaxLimPct.cvalue == 60

    @pytest.mark.asyncio
    async def test_absorb_is_declined_when_the_rating_is_zero(self, sunspec_connector):
        """Absorb has no fallback: nothing is written and the control is declined."""
        model_702 = sunspec_connector._target.models[702][0]
        self._present_but_unsupported(model_702, direction="cha")

        with pytest.raises(ModeNotSupportedError, match="opModMaxLimWAbsorb"):
            await sunspec_connector.update_p_lim_abs(
                {"p_lim_mode_enable": 1, "p_lim_watts": 3000}
            )

        assert model_702.WChaRteMax.cvalue == 0

    @pytest.mark.asyncio
    async def test_a_rated_device_still_takes_the_direct_route(self, sunspec_connector):
        """The fix must not cost a capable device its rate setting."""
        model_702 = sunspec_connector._target.models[702][0]

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})

        assert model_702.WDisChaRteMax.cvalue == 4000

    @pytest.mark.asyncio
    async def test_a_zero_setting_on_a_rated_device_is_still_direct(self, sunspec_connector):
        """Zero is a legitimate setting on a device that can hold it.

        Reading the *setting* rather than the rating would misread a device
        currently limited to zero as one that cannot be limited at all.
        """
        model_702 = sunspec_connector._target.models[702][0]
        model_702.WDisChaRteMax = MagicMock(value=0, cvalue=0)

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 4000})

        assert model_702.WDisChaRteMax.cvalue == 4000

    @pytest.mark.asyncio
    async def test_an_unimplemented_rating_falls_back(self, sunspec_connector):
        """A rating the device does not implement declares no capability.

        The fallback is the route every device took before rate settings were
        used at all, so erring towards it leaves such a device working exactly
        as it used to.
        """
        model_702 = sunspec_connector._target.models[702][0]
        model_702.WDisChaRteMaxRtg = MagicMock(value=None, cvalue=None)

        await sunspec_connector.update_p_lim_inj({"p_lim_mode_enable": 1, "p_lim_watts": 3000})

        model_704 = sunspec_connector._target.models[704][0]
        assert model_704.WMaxLimPct.cvalue == 60


class TestUnimplementedControlRegisters:
    """Model 704 setpoints a device does not implement.

    Almost every one is optional, so a device can implement the model and none
    of the registers. Writing anyway fails in two different ways -- accepted
    silently where the scale factor happens to be implemented, or raising out of
    pysunspec2 where it is not -- and the raising case lands after the enable
    beside it has gone up. Both are avoided by asking first.
    """

    @staticmethod
    def _unimplement(model, *names):
        for name in names:
            parent = model
            attr = name
            if "." in name:
                head, attr = name.split(".", 1)
                parent = getattr(model, head)
            setattr(parent, attr, MagicMock(value=None, cvalue=None))

    @pytest.mark.asyncio
    async def test_p_lim_is_declined(self, sunspec_connector):
        model_704 = sunspec_connector._target.models[704][0]
        self._unimplement(model_704, "WMaxLimPct")

        with pytest.raises(ModeNotSupportedError):
            await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 80})

        model_704.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_p_lim_does_not_raise_the_enable_it_cannot_back(self, sunspec_connector):
        """The ordering that matters.

        An enable raised over a register that was never written leaves the
        device advertising a limit nothing is holding.
        """
        model_704 = sunspec_connector._target.models[704][0]
        self._unimplement(model_704, "WMaxLimPct")
        model_704.WMaxLimPctEna.cvalue = 0

        with pytest.raises(ModeNotSupportedError):
            await sunspec_connector.update_p_lim({"p_lim_mode_enable": 1, "p_lim_w": 80})

        assert model_704.WMaxLimPctEna.cvalue == 0

    @pytest.mark.asyncio
    async def test_const_q_is_declined(self, sunspec_connector):
        model_704 = sunspec_connector._target.models[704][0]
        self._unimplement(model_704, "VarSetPct")

        with pytest.raises(ModeNotSupportedError):
            await sunspec_connector.update_const_q(
                {"const_q_mode_enable": 1, "const_q_pct": 30, "ref_type": 2}
            )

        model_704.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_fixed_w_is_declined(self, sunspec_connector):
        model_704 = sunspec_connector._target.models[704][0]
        self._unimplement(model_704, "WSetPct")

        with pytest.raises(ModeNotSupportedError):
            await sunspec_connector.update_fixed_w({"WSetEna": 1, "WSetMod": 0, "WSet": 50})

        model_704.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_const_pf_is_declined(self, sunspec_connector):
        model_704 = sunspec_connector._target.models[704][0]
        self._unimplement(model_704, "PFWInj.PF")

        with pytest.raises(ModeNotSupportedError):
            await sunspec_connector.update_const_pf(
                {"inj": {"mode": 1, "pf": 0.95, "excitation": 0}}
            )

        model_704.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_disable_still_reaches_the_device(self, sunspec_connector):
        """Lowering an enable is safe whether or not the setpoint exists.

        Refusing to disable a control because its setpoint is unimplemented
        would leave a device stuck in whatever state it was already in.
        """
        model_704 = sunspec_connector._target.models[704][0]
        self._unimplement(model_704, "WMaxLimPct")

        await sunspec_connector.update_p_lim({"p_lim_mode_enable": 0})

        assert model_704.WMaxLimPctEna.cvalue == 0

    @pytest.mark.asyncio
    async def test_the_gap_is_reported_once_per_device(self, sunspec_connector, caplog):
        """A head-end re-sends a control every event.

        An operator needs to see the gap, not a line per dispatch.
        """
        model_704 = sunspec_connector._target.models[704][0]
        self._unimplement(model_704, "WMaxLimPct")

        with caplog.at_level(logging.WARNING):
            for _ in range(3):
                # Every dispatch is refused -- a head-end re-sending the control
                # each event needs NOT_SUPPORTED each event, or the second looks
                # like it succeeded.
                with pytest.raises(ModeNotSupportedError):
                    await sunspec_connector.update_p_lim(
                        {"p_lim_mode_enable": 1, "p_lim_w": 80}
                    )

        # The operator-facing log is what is deduplicated, not the refusal.
        assert sum("opModMaxLimW not applied" in r.message for r in caplog.records) == 1


class TestTargetWPrefersAnImplementedForm:
    """opModTargetW has two registers it can land on."""

    @pytest.mark.asyncio
    async def test_absolute_watts_when_the_device_implements_wset(self, sunspec_connector):
        model_704 = sunspec_connector._target.models[704][0]

        await sunspec_connector.update_target_w({"mode_enable": 1, "watts": 3000})

        assert model_704.WSetMod.value == 1  # WATTS
        assert model_704.WSet.cvalue == 3000

    @pytest.mark.asyncio
    async def test_falls_back_to_the_percent_form(self, sunspec_connector):
        """A device implementing only WSetPct can still hold the setpoint.

        Declining outright would give up a control this device can honour.
        """
        model_704 = sunspec_connector._target.models[704][0]
        model_704.WSet = MagicMock(value=None, cvalue=None)

        await sunspec_connector.update_target_w({"mode_enable": 1, "watts": 3000})

        assert model_704.WSetMod.value == 0  # W_MAX_PCT
        # 3000 W of this device's 5000 W WMax.
        assert model_704.WSetPct.cvalue == 60

    @pytest.mark.asyncio
    async def test_declined_when_neither_form_is_implemented(self, sunspec_connector):
        model_704 = sunspec_connector._target.models[704][0]
        model_704.WSet = MagicMock(value=None, cvalue=None)
        model_704.WSetPct = MagicMock(value=None, cvalue=None)
        model_704.WSetEna.cvalue = 0

        with pytest.raises(ModeNotSupportedError):
            await sunspec_connector.update_target_w({"mode_enable": 1, "watts": 3000})

        model_704.write.assert_not_called()
        assert model_704.WSetEna.cvalue == 0

class TestFallbackDiagnosticsNameTheRightControl:
    @pytest.mark.asyncio
    async def test_a_rerouted_inject_limit_is_reported_as_inject(
        self, sunspec_connector, caplog
    ):
        """The two controls share WMaxLimPct but are not the same control.

        Inject arrives here having been rerouted off model 702. Reporting it
        under the other control's name would misdirect the operator, and the
        shared dedup key would let whichever came first silence the other.
        """
        model_702 = sunspec_connector._target.models[702][0]
        model_702.WDisChaRteMaxRtg = MagicMock(value=0, cvalue=0)
        model_704 = sunspec_connector._target.models[704][0]
        model_704.WMaxLimPct = MagicMock(value=None, cvalue=None)

        with caplog.at_level(logging.WARNING), pytest.raises(ModeNotSupportedError):
            await sunspec_connector.update_p_lim_inj(
                {"p_lim_mode_enable": 1, "p_lim_watts": 3000}
            )

        assert any("opModMaxLimWInject not applied" in r.message for r in caplog.records)


class TestTargetWPercentFallbackNeedsABase:
    @pytest.mark.asyncio
    async def test_no_enable_is_raised_when_the_percent_cannot_be_formed(
        self, sunspec_connector
    ):
        """A device with no usable percent base declines the control.

        WMaxRtg of zero clears the readiness check, which rejects only None, so
        the conversion can still fail. Discovering that after the enable had
        gone up would leave WSetEna raised over a WSetPct that was never
        written -- the exact state this guard exists to prevent.
        """
        model_704 = sunspec_connector._target.models[704][0]
        model_704.WSet = MagicMock(value=None, cvalue=None)
        model_704.WSetEna.cvalue = 0
        model_702 = sunspec_connector._target.models[702][0]
        model_702.WMax = MagicMock(value=0, cvalue=0)
        model_702.WMaxRtg = MagicMock(value=0, cvalue=0)

        with pytest.raises(ModeNotSupportedError, match="opModTargetW"):
            await sunspec_connector.update_target_w({"mode_enable": 1, "watts": 3000})

        assert model_704.WSetEna.cvalue == 0
        model_704.write.assert_not_called()


@pytest.fixture
def no_adoption_wait(monkeypatch):
    """Skip the one-second poll between adoption checks."""
    from py20305.connectors.sunspec import _modbus

    monkeypatch.setattr(_modbus.time, "sleep", lambda _seconds: None)


@pytest.mark.usefixtures("no_adoption_wait")
class TestCurveReferenceAndReferenceVoltage:
    """The curve's own reference, reference voltage and time constant reach the
    device as the curve states them, rather than as fixed values."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("dept_ref", [0, 1, 2, 3])
    async def test_volt_var_writes_the_requested_curve_reference(
        self, sunspec_connector, dept_ref
    ):
        await sunspec_connector.update_qv(
            {
                "qv_mode_enable": 1,
                "qv_curve_v_pts": [0.95, 1.05],
                "qv_curve_q_pts": [0.44, -0.44],
                "qv_deptref": dept_ref,
            }
        )

        crv = sunspec_connector._target.models[705][0].Crv[1]
        assert crv.DeptRef.value == dept_ref

    @pytest.mark.asyncio
    @pytest.mark.parametrize("dept_ref", [0, 1])
    async def test_volt_watt_writes_the_requested_curve_reference(
        self, sunspec_connector, dept_ref
    ):
        await sunspec_connector.update_pv(
            {
                "pv_mode_enable": 1,
                "pv_curve_v_pts": [1.06, 1.10],
                "pv_curve_p_pts": [1.0, 0.0],
                "pv_deptref": dept_ref,
            }
        )

        crv = sunspec_connector._target.models[706][0].Crv[1]
        assert crv.DeptRef.value == dept_ref

    @pytest.mark.asyncio
    @pytest.mark.parametrize("dept_ref", [0, 1, 2, 3])
    async def test_watt_var_writes_the_requested_curve_reference(
        self, sunspec_connector, dept_ref
    ):
        await sunspec_connector.update_qp(
            {
                "qp_mode_enable": 1,
                "qp_curve_p_pts": [0.0, 1.0],
                "qp_curve_q_pts": [0.0, 0.44],
                "qp_deptref": dept_ref,
            }
        )

        crv = sunspec_connector._target.models[712][0].Crv[1]
        assert crv.DeptRef.value == dept_ref

    @pytest.mark.asyncio
    async def test_a_curve_through_the_adapter_in_percent_of_setmaxvar_writes_var_max_pct(
        self, sunspec_connector
    ):
        """End to end from the IEEE 2030.5 curve: yRefType 2 (%setMaxVar) is
        VAR_MAX_PCT (1), where a fixed VA_MAX_PCT (3) used to be written."""
        curve = {
            "CurveData": [{"xvalue": 95, "yvalue": 44}, {"xvalue": 105, "yvalue": -44}],
            "xMultiplier": 0,
            "yMultiplier": 0,
            "yRefType": 2,
        }
        method, params = Controls().translate("opModVoltVar", {"enabled": True, "value": curve})

        await getattr(sunspec_connector, method)(params)

        crv = sunspec_connector._target.models[705][0].Crv[1]
        assert crv.DeptRef.value == 1

    @pytest.mark.asyncio
    async def test_a_volt_var_curve_without_vref_writes_100_percent_of_nominal(
        self, sunspec_connector
    ):
        """No vRef leaves the curve points unadjusted (IEEE 2030.5-2023
        opModVoltVar multiplies them by vRef / 10000 only when it is present), so
        VRef is 100% of nominal and not the 0 that would collapse the curve."""
        await sunspec_connector.update_qv(
            {
                "qv_mode_enable": 1,
                "qv_vref": None,
                "qv_curve_v_pts": [0.95, 1.05],
                "qv_curve_q_pts": [0.44, -0.44],
            }
        )

        crv = sunspec_connector._target.models[705][0].Crv[1]
        assert crv.VRef.cvalue == 100.0

    @pytest.mark.asyncio
    async def test_a_volt_var_curve_with_vref_writes_it(self, sunspec_connector):
        await sunspec_connector.update_qv(
            {
                "qv_mode_enable": 1,
                "qv_vref": 102.0,
                "qv_curve_v_pts": [0.95, 1.05],
                "qv_curve_q_pts": [0.44, -0.44],
            }
        )

        crv = sunspec_connector._target.models[705][0].Crv[1]
        assert crv.VRef.cvalue == 102.0

    @pytest.mark.asyncio
    async def test_the_time_constant_reaches_the_register_in_whole_seconds(
        self, sunspec_connector
    ):
        """A time constant of 6000 hundredths of a second, which the adapter turns
        into 60.0 s, is 60 in a register that counts seconds."""
        curve = {
            "CurveData": [{"xvalue": 95, "yvalue": 44}, {"xvalue": 105, "yvalue": -44}],
            "xMultiplier": 0,
            "yMultiplier": 0,
            "yRefType": 2,
            "autonomousVRefEnable": True,
            "autonomousVRefTimeConstant": 6000,
        }
        method, params = Controls().translate("opModVoltVar", {"enabled": True, "value": curve})

        await getattr(sunspec_connector, method)(params)

        crv = sunspec_connector._target.models[705][0].Crv[1]
        assert crv.VRefAutoTms.cvalue == 60

    @pytest.mark.asyncio
    @pytest.mark.parametrize("seconds", [65535.4, 70000.0, -0.4])
    async def test_a_time_constant_that_overflows_the_register_is_refused_before_any_write(
        self, sunspec_connector, seconds
    ):
        model = sunspec_connector._target.models[705][0]
        with pytest.raises(ConnectorValueError, match="autonomousVRefTimeConstant"):
            await sunspec_connector.update_qv(
                {
                    "qv_mode_enable": 1,
                    "qv_vref_olrt": seconds,
                    "qv_curve_v_pts": [0.95, 1.05],
                    "qv_curve_q_pts": [0.44, -0.44],
                }
            )

        model.Crv[1].write.assert_not_called()
        model.Ena.write.assert_not_called()


@pytest.mark.usefixtures("no_adoption_wait")
class TestEnableFollowsTheCurve:
    """A curve or droop function is enabled only after its curve is written and
    adopted, so a failed write cannot leave it enabled on the previous curve."""

    @staticmethod
    def _curve_params(method):
        return {
            "update_qv": {
                "qv_mode_enable": 1,
                "qv_curve_v_pts": [0.95, 1.05],
                "qv_curve_q_pts": [0.44, -0.44],
            },
            "update_pv": {
                "pv_mode_enable": 1,
                "pv_curve_v_pts": [1.06, 1.10],
                "pv_curve_p_pts": [1.0, 0.0],
            },
            "update_qp": {
                "qp_mode_enable": 1,
                "qp_curve_p_pts": [0.0, 1.0],
                "qp_curve_q_pts": [0.0, 0.44],
            },
            "update_pf": {
                "pf_mode_enable": 1,
                "pf_dbof": 0.036,
                "pf_dbuf": 0.036,
                "pf_kof": 0.5,
                "pf_kuf": 0.5,
                "pf_olrt": 3.0,
            },
        }[method]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "model_id"),
        [("update_qv", 705), ("update_pv", 706), ("update_qp", 712), ("update_pf", 711)],
    )
    async def test_a_failed_curve_write_does_not_raise_the_enable(
        self, sunspec_connector, method, model_id
    ):
        model = sunspec_connector._target.models[model_id][0]
        block = model.Ctl[1] if method == "update_pf" else model.Crv[1]
        block.write.side_effect = ConnectorWriteError("write refused")

        with pytest.raises(ConnectorWriteError):
            await getattr(sunspec_connector, method)(self._curve_params(method))

        model.Ena.write.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "model_id"),
        [("update_qv", 705), ("update_pv", 706), ("update_qp", 712), ("update_pf", 711)],
    )
    async def test_a_failed_adoption_does_not_raise_the_enable(
        self, sunspec_connector, method, model_id
    ):
        model = sunspec_connector._target.models[model_id][0]
        model.AdptCrvRslt.value = 2  # the device refused the curve
        model.AdptCtlRslt.value = 2  # the device refused the control

        with pytest.raises(ConnectorWriteError):
            await getattr(sunspec_connector, method)(self._curve_params(method))

        model.Ena.write.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "model_id"),
        [("update_qv", 705), ("update_pv", 706), ("update_qp", 712), ("update_pf", 711)],
    )
    async def test_the_enable_is_raised_after_the_curve_is_adopted(
        self, sunspec_connector, method, model_id
    ):
        model = sunspec_connector._target.models[model_id][0]
        order: list[str] = []
        block = model.Ctl[1] if method == "update_pf" else model.Crv[1]
        block.write.side_effect = lambda: order.append("write")
        model.Ena.write.side_effect = lambda: order.append("enable")
        adopt = model.AdptCtlReq if method == "update_pf" else model.AdptCrvReq
        adopt.write.side_effect = lambda: order.append("adopt")

        await getattr(sunspec_connector, method)(self._curve_params(method))

        assert order == ["write", "adopt", "enable"]
        assert model.Ena.cvalue == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "model_id", "key"),
        [
            ("update_qv", 705, "qv_mode_enable"),
            ("update_pv", 706, "pv_mode_enable"),
            ("update_qp", 712, "qp_mode_enable"),
            ("update_pf", 711, "pf_mode_enable"),
        ],
    )
    async def test_disabling_lowers_the_enable_without_writing_a_curve(
        self, sunspec_connector, method, model_id, key
    ):
        model = sunspec_connector._target.models[model_id][0]
        block = model.Ctl[1] if method == "update_pf" else model.Crv[1]

        await getattr(sunspec_connector, method)({key: 0})

        assert model.Ena.cvalue == 0
        model.Ena.write.assert_called_once()
        block.write.assert_not_called()


@pytest.mark.usefixtures("no_adoption_wait")
class TestDroopMinimumPower:
    """opModFreqDroop pMin is watts in IEEE 2030.5 and an int16 percent of the
    rating in model 711 PMin."""

    @staticmethod
    def _droop(**extra):
        return {
            "pf_mode_enable": 1,
            "pf_dbof": 0.036,
            "pf_dbuf": 0.036,
            "pf_kof": 0.5,
            "pf_kuf": 0.5,
            "pf_olrt": 3.0,
        } | extra

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("watts", "percent"),
        [(1250, 25), (0, 0), (-2500, -50), (5000, 100), (-5000, -100), (1251, 25)],
    )
    async def test_pmin_is_written_as_a_percent_of_the_rating(
        self, sunspec_connector, watts, percent
    ):
        """The fixture rating is 5000 W."""
        await sunspec_connector.update_pf(self._droop(pf_pmin_w=watts))

        ctl = sunspec_connector._target.models[711][0].Ctl[1]
        assert ctl.PMin.cvalue == percent

    @pytest.mark.asyncio
    async def test_a_droop_without_pmin_leaves_pmin_alone(self, sunspec_connector):
        ctl = sunspec_connector._target.models[711][0].Ctl[1]
        ctl.PMin.cvalue = 7

        await sunspec_connector.update_pf(self._droop())

        assert ctl.PMin.cvalue == 7

    @pytest.mark.asyncio
    @pytest.mark.parametrize("watts", [5020, -5020, 5100, -5100])
    async def test_a_pmin_beyond_the_rating_is_refused_before_any_write(
        self, sunspec_connector, watts
    ):
        model = sunspec_connector._target.models[711][0]
        with pytest.raises(ConnectorValueError, match="pMin"):
            await sunspec_connector.update_pf(self._droop(pf_pmin_w=watts))

        model.Ctl[1].write.assert_not_called()
        model.Ena.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_device_without_pmin_declines_the_droop(self, sunspec_connector):
        model = sunspec_connector._target.models[711][0]
        model.Ctl[1].PMin = MagicMock(value=None, cvalue=None)

        with pytest.raises(ModeNotSupportedError, match="opModFreqDroop"):
            await sunspec_connector.update_pf(self._droop(pf_pmin_w=1250))

        model.Ctl[1].write.assert_not_called()
        model.Ena.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_device_without_a_rating_declines_the_droop(self, sunspec_connector):
        model = sunspec_connector._target.models[711][0]
        sunspec_connector._target.models[702][0].WMaxRtg = MagicMock(value=0, cvalue=0)

        with pytest.raises(ModeNotSupportedError, match="opModFreqDroop"):
            await sunspec_connector.update_pf(self._droop(pf_pmin_w=1250))

        model.Ena.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_pmin_through_the_adapter_is_a_percent_of_the_rating(self, sunspec_connector):
        droop = {
            "dBOF": 36,
            "dBUF": 36,
            "kOF": 40,
            "kUF": 40,
            "openLoopTms": 500,
            "pMin": {"value": 25, "multiplier": 2},
        }
        method, params = Controls().translate("opModFreqDroop", {"enabled": True, "value": droop})

        await getattr(sunspec_connector, method)(params)

        ctl = sunspec_connector._target.models[711][0].Ctl[1]
        assert ctl.PMin.cvalue == 50  # 2500 W of 5000 W
