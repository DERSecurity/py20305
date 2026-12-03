"""Tests for the SunSpec connector's IEEE 2030.5-2023 setpoints and limits.

Covers opModTargetVar and opModDeltaVar on model 704 ``VarSet``, opModDeltaW on
model 704 ``WSet``, opModMaxLimPctWAbsorb on model 702 ``WChaRteMax``, and the
var and VA limits on the model 702 ``VarMaxInj``, ``VarMaxAbs``, ``VAMax`` and
``VAChaRteMax`` settings.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from py20305.connectors.base import ConnectorValueError
from py20305.connectors.control_errors import ModeNotSupportedError
from py20305.connectors.modes import ALL_ELEMENTS, translate_controls
from py20305.connectors.sunspec import _ieee2030_5 as convert
from py20305.events.response import ResponseCode, response_code_for_dispatch_error
from py20305.models.sep.sep import (
    ActivePowerDeltaControlType,
    DercontrolBase,
    DerunitRefType,
    PerCent,
    PerCentControlType,
    PowerOfTenMultiplierType,
    ReactivePowerControlType,
    UnsignedFixedVarControlType,
    UnsignedReactivePowerControlType,
)

# -- A fake SunSpec device ----------------------------------------------------------


class _Point:
    """A SunSpec point whose engineering value is stored as given."""

    def __init__(self, value: Any = None) -> None:
        self.value = value

    @property
    def cvalue(self) -> Any:
        return self.value

    @cvalue.setter
    def cvalue(self, value: Any) -> None:
        self.value = value

    def read(self) -> None:
        pass

    def write(self) -> None:
        pass


class _Model:
    """A SunSpec model that records the value of each named point at every write."""

    def __init__(self, **points: Any) -> None:
        self._names = list(points)
        for name, value in points.items():
            setattr(self, name, _Point(value))
        self.writes: list[dict[str, Any]] = []
        self.refuse_writes = False

    def read(self) -> None:
        pass

    def write(self) -> None:
        if self.refuse_writes:
            raise OSError("the device refused the write")
        self.writes.append({name: getattr(self, name).value for name in self._names})


def _model_702(**overrides: Any) -> _Model:
    points: dict[str, Any] = {
        "W_SF": 0,
        "VA_SF": 0,
        "Var_SF": 0,
        "WMaxRtg": 10000,
        "WMax": 8000,
        "WChaRteMaxRtg": 5000,
        "WChaRteMax": 5000,
        "WDisChaRteMaxRtg": 5000,
        "WDisChaRteMax": 5000,
        "VAMaxRtg": 12000,
        "VAMax": 10000,
        "VAChaRteMaxRtg": 6000,
        "VAChaRteMax": 6000,
        "VarMaxInjRtg": 5000,
        "VarMaxInj": 4000,
        "VarMaxAbsRtg": 5000,
        "VarMaxAbs": 4500,
    }
    points.update(overrides)
    return _Model(**points)


def _model_704(**overrides: Any) -> _Model:
    points: dict[str, Any] = {
        "VarSetEna": 0,
        "VarSetMod": 0,
        "VarSet": 0,
        "VarSetPri": 0,
        "VarSetPct": 0,
        "VarSet_SF": 0,
        "WSetEna": 0,
        "WSetMod": 0,
        "WSet": 0,
        "WSetPct": 0,
        "WSet_SF": 0,
    }
    points.update(overrides)
    return _Model(**points)


def _core(models: dict[int, Any]) -> Any:
    """Return the SunSpec Modbus core over a device with ``models``."""
    with patch.dict(
        "sys.modules",
        {
            "sunspec2": MagicMock(),
            "sunspec2.modbus": MagicMock(),
            "sunspec2.modbus.client": MagicMock(),
        },
    ):
        from py20305.connectors.sunspec._modbus import SunSpecModbusConnector

        core = SunSpecModbusConnector(host="127.0.0.1", port=8502)
    core._target = MagicMock()
    core._target.models = {mid: [model] for mid, model in models.items()}
    return core


@pytest.fixture(autouse=True)
def _no_readback_wait():
    with patch("py20305.connectors.sunspec._modbus.time.sleep"):
        yield


async def _apply(core: Any, element: str, enabled: bool, value: Any = None) -> None:
    """Apply one element's call to ``core`` as the SunSpec connector does."""
    method, params = convert.Controls().translate(element, {"enabled": enabled, "value": value})
    await getattr(core, method)(params)


class _Connector:
    """Apply elements through one translator, as the connector keeps it."""

    def __init__(self, core: Any) -> None:
        self.core = core
        self.controls = convert.Controls()

    async def apply(self, element: str, enabled: bool, value: Any = None) -> None:
        method, params = self.controls.translate(element, {"enabled": enabled, "value": value})
        await getattr(self.core, method)(params)


# -- opModTargetVar -----------------------------------------------------------------


async def test_target_var_writes_vars_in_the_vars_mode_and_then_enables() -> None:
    m704 = _model_704(VarSet_SF=-1)
    core = _core({704: m704})

    await _apply(core, "opModTargetVar", True, {"value": -150, "multiplier": 1})

    # Written before the enable: the setpoint carries no raised enable.
    assert m704.writes == [
        {**m704.writes[0], "VarSetMod": 4, "VarSet": -1500, "VarSetPri": 1, "VarSetEna": 0}
    ]
    assert m704.VarSetEna.value == 1


async def test_withdrawing_target_var_lowers_the_reactive_power_enable() -> None:
    m704 = _model_704(VarSetEna=1)
    core = _core({704: m704})

    await _apply(core, "opModTargetVar", False)

    assert m704.VarSetEna.value == 0
    assert m704.writes == []


async def test_target_var_is_not_supported_on_a_device_without_var_set() -> None:
    m704 = _model_704(VarSet=None)
    core = _core({704: m704})

    with pytest.raises(ModeNotSupportedError) as raised:
        await _apply(core, "opModTargetVar", True, {"value": 100, "multiplier": 0})

    assert response_code_for_dispatch_error(raised.value) == ResponseCode.NOT_SUPPORTED
    assert m704.writes == []
    assert m704.VarSetEna.value == 0


async def test_withdrawing_target_var_over_a_fixed_var_default_writes_the_default_again() -> None:
    # The processor applies the default control first, then withdraws the
    # ended event's mode; both use the one model 704 reactive power setpoint.
    m704 = _model_704()
    connector = _Connector(_core({704: m704}))
    await connector.apply("opModTargetVar", True, {"value": 1500, "multiplier": 0})
    await connector.apply("opModFixedVar", True, {"refType": 2, "value": 2500})

    await connector.apply("opModTargetVar", False)

    assert m704.VarSetEna.value == 1
    assert (m704.VarSetMod.value, m704.VarSetPct.value) == (1, 25)


async def test_withdrawing_the_last_control_on_the_reactive_setpoint_lowers_its_enable() -> None:
    m704 = _model_704()
    connector = _Connector(_core({704: m704}))
    await connector.apply("opModFixedVar", True, {"refType": 2, "value": 2500})
    await connector.apply("opModTargetVar", True, {"value": 1500, "multiplier": 0})

    await connector.apply("opModTargetVar", False)
    assert (m704.VarSetEna.value, m704.VarSetPct.value) == (1, 25)
    await connector.apply("opModFixedVar", False)

    assert m704.VarSetEna.value == 0


async def test_withdrawing_delta_w_over_a_fixed_w_default_writes_the_default_again() -> None:
    m701 = _Model(W=2000, Var=0)
    m704 = _model_704()
    connector = _Connector(_core({701: m701, 702: _model_702(), 704: m704}))
    await connector.apply("opModDeltaW", True, {"value": 500, "multiplier": 0})
    await connector.apply("opModFixedW", True, 4000)  # 40.00% of setMaxW

    await connector.apply("opModDeltaW", False)

    assert m704.WSetEna.value == 1
    assert (m704.WSetMod.value, m704.WSetPct.value) == (0, 40)


async def test_target_w_writes_the_setpoint_before_raising_the_enable() -> None:
    m704 = _model_704()
    core = _core({702: _model_702(), 704: m704})

    await _apply(core, "opModTargetW", True, {"value": 3000, "multiplier": 0})

    assert [(w["WSetMod"], w["WSet"], w["WSetEna"]) for w in m704.writes] == [(1, 3000, 0)]
    assert m704.WSetEna.value == 1


async def test_target_w_that_does_not_fit_the_register_is_refused_before_any_write() -> None:
    m704 = _model_704(WSet_SF=-3)
    core = _core({702: _model_702(), 704: m704})

    with pytest.raises(ConnectorValueError):
        await _apply(core, "opModTargetW", True, {"value": 30000, "multiplier": 3})

    assert m704.writes == []
    assert m704.WSetEna.value == 0


@pytest.mark.parametrize(
    ("element", "models"),
    [
        pytest.param("opModTargetVar", {702}, id="target-var-without-704"),
        pytest.param("opModDeltaVar", {701, 702}, id="delta-var-without-704"),
        pytest.param("opModDeltaW", {702, 704}, id="delta-w-without-701"),
    ],
)
async def test_a_setpoint_control_on_a_device_without_its_model_is_declined(
    element: str, models: set[int]
) -> None:
    available = {701: _Model(W=2000, Var=0), 702: _model_702(), 704: _model_704()}
    core = _core({mid: available[mid] for mid in models})

    with pytest.raises(ModeNotSupportedError) as raised:
        await _apply(core, element, True, {"value": 500, "multiplier": 0})

    assert response_code_for_dispatch_error(raised.value) == ResponseCode.NOT_SUPPORTED


@pytest.mark.parametrize("element", ["opModTargetVar", "opModDeltaVar", "opModDeltaW"])
async def test_withdrawing_a_setpoint_control_on_a_device_without_model_704_is_a_no_op(
    element: str,
) -> None:
    core = _core({701: _Model(W=2000, Var=0), 702: _model_702()})

    await _apply(core, element, False)


async def test_target_var_that_does_not_fit_the_register_is_refused_before_any_write() -> None:
    m704 = _model_704(VarSet_SF=-3)
    core = _core({704: m704})

    with pytest.raises(ConnectorValueError):
        await _apply(core, "opModTargetVar", True, {"value": 30000, "multiplier": 3})

    assert m704.writes == []
    assert m704.VarSetEna.value == 0


# -- opModDeltaW and opModDeltaVar ----------------------------------------------------


async def test_delta_w_sets_the_active_power_reading_at_the_start_plus_the_change() -> None:
    m701 = _Model(W=2000, Var=0)
    m704 = _model_704()
    core = _core({701: m701, 702: _model_702(), 704: m704})

    await _apply(core, "opModDeltaW", True, {"value": 5, "multiplier": 2})

    assert m704.WSetMod.value == 1  # WATTS
    assert m704.WSet.value == 2500
    assert m704.WSetEna.value == 1


async def test_delta_w_applied_again_does_not_add_the_change_twice() -> None:
    m701 = _Model(W=2000, Var=0)
    m704 = _model_704()
    core = _core({701: m701, 702: _model_702(), 704: m704})
    await _apply(core, "opModDeltaW", True, {"value": 500, "multiplier": 0})
    m701.W.value = 2500  # the DER now follows the setpoint

    await _apply(core, "opModDeltaW", True, {"value": 500, "multiplier": 0})

    assert m704.WSet.value == 2500


async def test_a_new_delta_starts_from_a_new_reading() -> None:
    m701 = _Model(W=2000, Var=0)
    m704 = _model_704()
    core = _core({701: m701, 702: _model_702(), 704: m704})
    await _apply(core, "opModDeltaW", True, {"value": 500, "multiplier": 0})
    m701.W.value = 2500

    await _apply(core, "opModDeltaW", True, {"value": -1000, "multiplier": 0})

    assert m704.WSet.value == 1500


async def test_withdrawing_delta_w_lowers_the_enable_and_forgets_the_starting_reading() -> None:
    m701 = _Model(W=2000, Var=0)
    m704 = _model_704()
    core = _core({701: m701, 702: _model_702(), 704: m704})
    await _apply(core, "opModDeltaW", True, {"value": 500, "multiplier": 0})

    await _apply(core, "opModDeltaW", False)
    assert m704.WSetEna.value == 0
    m701.W.value = 3000
    await _apply(core, "opModDeltaW", True, {"value": 500, "multiplier": 0})

    assert m704.WSet.value == 3500


async def test_a_delta_retried_after_a_failed_readback_does_not_add_the_change_twice() -> None:
    m701 = _Model(W=2000, Var=0)
    m704 = _model_704()
    core = _core({701: m701, 702: _model_702(), 704: m704})
    # The device takes the setpoint and enable, but the enable readback fails.
    with (
        patch.object(core, "_update_enable", side_effect=OSError("readback failed")),
        pytest.raises(OSError),
    ):
        await _apply(core, "opModDeltaW", True, {"value": 500, "multiplier": 0})
    m701.W.value = 2500  # the DER followed the setpoint that was written

    await _apply(core, "opModDeltaW", True, {"value": 500, "multiplier": 0})

    assert m704.WSet.value == 2500


async def test_a_failed_delta_withdrawal_keeps_the_starting_reading() -> None:
    m701 = _Model(W=2000, Var=0)
    m704 = _model_704()
    core = _core({701: m701, 702: _model_702(), 704: m704})
    await _apply(core, "opModDeltaW", True, {"value": 500, "multiplier": 0})
    with (
        patch.object(core, "_update_enable", side_effect=OSError("write failed")),
        pytest.raises(OSError),
    ):
        await _apply(core, "opModDeltaW", False)
    m701.W.value = 2500

    await _apply(core, "opModDeltaW", True, {"value": 500, "multiplier": 0})

    assert m704.WSet.value == 2500


@pytest.mark.parametrize(
    ("bidirectional", "expected"),
    [
        pytest.param(0, 200, id="may-cross"),
        pytest.param(1, 200, id="shall-cross"),
        pytest.param(2, 0, id="shall-not-cross-stops-at-zero"),
    ],
)
async def test_delta_var_follows_the_bidirectional_attribute(
    bidirectional: int, expected: int
) -> None:
    m701 = _Model(W=2000, Var=-300)
    m704 = _model_704()
    core = _core({701: m701, 704: m704})

    await _apply(
        core,
        "opModDeltaVar",
        True,
        {"value": 500, "multiplier": 0, "bidirectional": bidirectional},
    )

    assert m704.VarSetMod.value == 4  # VARS
    assert m704.VarSet.value == expected
    assert m704.VarSetEna.value == 1


async def test_delta_var_without_a_reactive_power_reading_is_not_supported() -> None:
    m701 = _Model(W=2000, Var=None)
    m704 = _model_704()
    core = _core({701: m701, 704: m704})

    with pytest.raises(ModeNotSupportedError):
        await _apply(core, "opModDeltaVar", True, {"value": 500, "multiplier": 0})

    assert m704.writes == []


# -- opModMaxLimPctWAbsorb ------------------------------------------------------------


async def test_percent_absorb_limit_is_a_percent_of_the_charge_rate() -> None:
    m702 = _model_702()
    core = _core({702: m702})

    await _apply(core, "opModMaxLimPctWAbsorb", True, 4000)  # 40.00%

    assert m702.WChaRteMax.value == 2000


async def test_percent_and_watts_absorb_limits_hold_the_lower_and_clear_to_the_rating() -> None:
    m702 = _model_702()
    core = _core({702: m702})
    await _apply(core, "opModMaxLimPctWAbsorb", True, 4000)
    await _apply(core, "opModMaxLimWAbsorb", True, {"value": 1500, "multiplier": 0})
    assert m702.WChaRteMax.value == 1500

    await _apply(core, "opModMaxLimWAbsorb", False)
    assert m702.WChaRteMax.value == 2000

    await _apply(core, "opModMaxLimPctWAbsorb", False)
    assert m702.WChaRteMax.value == 5000


async def test_percent_absorb_limit_is_a_percent_of_the_devices_own_charge_setting() -> None:
    # setMaxChargeRateW is WChaRteMax; a device set below its rating keeps that
    # setting as the base, so the limit never loosens it.
    m702 = _model_702(WChaRteMax=2000)
    core = _core({702: m702})

    await _apply(core, "opModMaxLimPctWAbsorb", True, 5000)

    assert m702.WChaRteMax.value == 1000


async def test_percent_absorb_base_stays_the_setting_from_before_the_first_limit() -> None:
    m702 = _model_702(WChaRteMax=4000)
    core = _core({702: m702})
    await _apply(core, "opModMaxLimWAbsorb", True, {"value": 1000, "multiplier": 0})

    await _apply(core, "opModMaxLimPctWAbsorb", True, 5000)
    await _apply(core, "opModMaxLimWAbsorb", False)

    assert m702.WChaRteMax.value == 2000  # 50% of 4000, not of the 1000 in force


async def test_a_refused_last_charge_clear_keeps_the_captured_charge_setting() -> None:
    m702 = _model_702(WChaRteMax=4000)
    core = _core({702: m702})
    await _apply(core, "opModMaxLimWAbsorb", True, {"value": 1000, "multiplier": 0})
    m702.refuse_writes = True
    with pytest.raises(OSError):
        await _apply(core, "opModMaxLimWAbsorb", False)
    m702.refuse_writes = False

    await _apply(core, "opModMaxLimPctWAbsorb", True, 5000)
    await _apply(core, "opModMaxLimWAbsorb", False)

    assert m702.WChaRteMax.value == 2000  # 50% of the device's own 4000 W


async def test_the_same_percent_absorb_limit_writes_the_same_value_after_a_clear() -> None:
    # The clear writes the device's own 2000 W back; the next percent is of
    # that value again.
    m702 = _model_702(WChaRteMax=2000)
    core = _core({702: m702})
    await _apply(core, "opModMaxLimPctWAbsorb", True, 5000)
    assert m702.WChaRteMax.value == 1000
    await _apply(core, "opModMaxLimPctWAbsorb", False)
    assert m702.WChaRteMax.value == 2000

    await _apply(core, "opModMaxLimPctWAbsorb", True, 5000)

    assert m702.WChaRteMax.value == 1000


async def test_percent_absorb_base_follows_a_setting_changed_while_no_limit_is_in_force() -> None:
    m702 = _model_702(WChaRteMax=2000)
    core = _core({702: m702})
    await _apply(core, "opModMaxLimPctWAbsorb", True, 5000)
    await _apply(core, "opModMaxLimPctWAbsorb", False)
    m702.WChaRteMax.value = 3000  # the installation sets a new value

    await _apply(core, "opModMaxLimPctWAbsorb", True, 5000)
    assert m702.WChaRteMax.value == 1500
    await _apply(core, "opModMaxLimPctWAbsorb", False)

    assert m702.WChaRteMax.value == 3000  # the new setting is the one restored


async def test_percent_absorb_limit_is_not_supported_without_a_charge_rate_rating() -> None:
    m702 = _model_702(WChaRteMaxRtg=0)
    core = _core({702: m702})

    with pytest.raises(ModeNotSupportedError):
        await _apply(core, "opModMaxLimPctWAbsorb", True, 4000)

    assert m702.writes == []


# -- Var and VA limits ----------------------------------------------------------------


async def test_var_inject_limit_lowers_the_setting_and_restores_it_when_cleared() -> None:
    m702 = _model_702()
    core = _core({702: m702})

    await _apply(core, "opModMaxLimVarInject", True, {"value": 15, "multiplier": 2})
    assert m702.VarMaxInj.value == 1500

    await _apply(core, "opModMaxLimVarInject", False)
    assert m702.VarMaxInj.value == 4000  # the device's own setting


async def test_two_limits_on_one_setting_hold_the_lower() -> None:
    m702 = _model_702()
    core = _core({702: m702})
    await _apply(core, "opModMaxLimVarInject", True, {"value": 3000, "multiplier": 0})
    # 50% of setMaxVar, the device's own VarMaxInj of 4000 var.
    await _apply(core, "opModMaxLimPctVarInject", True, {"refType": 2, "value": 5000})
    assert m702.VarMaxInj.value == 2000

    await _apply(core, "opModMaxLimPctVarInject", False)
    assert m702.VarMaxInj.value == 3000

    await _apply(core, "opModMaxLimVarInject", False)
    assert m702.VarMaxInj.value == 4000


async def test_a_limit_above_the_devices_own_setting_does_not_raise_it() -> None:
    m702 = _model_702()
    core = _core({702: m702})

    await _apply(core, "opModMaxLimVarAbsorb", True, {"value": 5000, "multiplier": 0})

    assert m702.VarMaxAbs.value == 4500


@pytest.mark.parametrize(
    ("ref_type", "expected"),
    [
        pytest.param(1, 2000, id="setMaxW-is-WMax"),
        pytest.param(2, 1000, id="setMaxVar-is-VarMaxInj"),
        pytest.param(8, 2500, id="setMaxVA-is-VAMax"),
    ],
)
async def test_percent_var_limit_takes_its_base_from_the_ref_type(
    ref_type: int, expected: int
) -> None:
    m702 = _model_702()
    core = _core({702: m702})

    await _apply(core, "opModMaxLimPctVarAbsorb", True, {"refType": ref_type, "value": 2500})

    assert m702.VarMaxAbs.value == expected


@pytest.mark.parametrize("ref_type", [0, 3, 4, 7, None])
async def test_percent_var_limit_with_no_fixed_base_is_not_supported(ref_type: Any) -> None:
    m702 = _model_702()
    core = _core({702: m702})

    with pytest.raises(ModeNotSupportedError):
        await _apply(core, "opModMaxLimPctVarInject", True, {"refType": ref_type, "value": 2500})

    assert m702.writes == []


@pytest.mark.parametrize(
    ("element", "point", "expected"),
    [
        pytest.param("opModMaxLimPctVAInject", "VAMax", 5000, id="inject-of-setMaxVA"),
        pytest.param(
            "opModMaxLimPctVAAbsorb", "VAChaRteMax", 3000, id="absorb-of-setMaxChargeRateVA"
        ),
    ],
)
async def test_percent_va_limit_is_a_percent_of_its_va_setting(
    element: str, point: str, expected: int
) -> None:
    m702 = _model_702()
    core = _core({702: m702})

    await _apply(core, element, True, 5000)

    assert getattr(m702, point).value == expected


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"VarMaxInj": None}, id="setting-unimplemented"),
        pytest.param({"VarMaxInjRtg": 0}, id="rating-zero"),
    ],
)
async def test_var_limit_is_not_supported_without_the_setting(overrides: dict[str, Any]) -> None:
    m702 = _model_702(**overrides)
    core = _core({702: m702})

    with pytest.raises(ModeNotSupportedError) as raised:
        await _apply(core, "opModMaxLimVarInject", True, {"value": 100, "multiplier": 0})

    assert response_code_for_dispatch_error(raised.value) == ResponseCode.NOT_SUPPORTED
    assert m702.writes == []


async def test_negative_var_limit_is_refused() -> None:
    m702 = _model_702()
    core = _core({702: m702})

    with pytest.raises(ConnectorValueError):
        await _apply(core, "opModMaxLimVarInject", True, {"value": -100, "multiplier": 0})

    assert m702.writes == []


async def test_a_setting_above_its_rating_is_held_to_the_rating() -> None:
    # The device's own VAChaRteMax is above its rating, which it would refuse to
    # be written; the percent base, the limit and the restore use the rating.
    m702 = _model_702(VAChaRteMaxRtg=150, VAChaRteMax=60000)
    core = _core({702: m702})

    await _apply(core, "opModMaxLimPctVAAbsorb", True, 5000)
    assert m702.VAChaRteMax.value == 75

    await _apply(core, "opModMaxLimPctVAAbsorb", False)
    assert m702.VAChaRteMax.value == 150


async def test_a_zero_setting_is_kept_as_the_devices_own_value() -> None:
    m702 = _model_702(VarMaxInj=0)
    core = _core({702: m702})

    await _apply(core, "opModMaxLimVarInject", True, {"value": 1000, "multiplier": 0})
    assert m702.VarMaxInj.value == 0

    await _apply(core, "opModMaxLimVarInject", False)
    assert m702.VarMaxInj.value == 0


async def test_a_percent_of_a_zero_base_is_zero() -> None:
    m702 = _model_702(VarMaxInj=0)
    core = _core({702: m702})

    await _apply(core, "opModMaxLimPctVarAbsorb", True, {"refType": 2, "value": 5000})

    assert m702.VarMaxAbs.value == 0


async def test_clearing_a_limit_this_connector_never_wrote_changes_nothing() -> None:
    m702 = _model_702(VarMaxInj=1200)
    core = _core({702: m702})

    await _apply(core, "opModMaxLimVarInject", False)

    assert m702.writes == []
    assert m702.VarMaxInj.value == 1200


async def test_a_refused_write_keeps_the_earlier_limit_in_force() -> None:
    m702 = _model_702()
    core = _core({702: m702})
    await _apply(core, "opModMaxLimVarInject", True, {"value": 3000, "multiplier": 0})
    m702.refuse_writes = True

    with pytest.raises(OSError):
        await _apply(core, "opModMaxLimPctVarInject", True, {"refType": 2, "value": 5000})
    m702.refuse_writes = False
    await _apply(core, "opModMaxLimVarInject", False)

    # The refused percent limit was not recorded, so clearing the one in force
    # gives the device its own setting back.
    assert m702.VarMaxInj.value == 4000


# -- Translation and capability -------------------------------------------------------


def _multiplier(value: int) -> PowerOfTenMultiplierType:
    return PowerOfTenMultiplierType(value=value)


async def test_each_new_element_reaches_its_register_through_the_control_contract() -> None:
    m701 = _Model(W=1000, Var=0)
    m702 = _model_702()
    m704 = _model_704()
    connector = _Connector(_core({701: m701, 702: m702, 704: m704}))
    methods = {e.method: e.element for e in ALL_ELEMENTS}
    base = DercontrolBase(
        op_mod_delta_w=ActivePowerDeltaControlType(value=5, multiplier=_multiplier(2)),
        op_mod_target_var=ReactivePowerControlType(value=150, multiplier=_multiplier(1)),
        op_mod_max_lim_pct_var_inject=UnsignedFixedVarControlType(
            ref_type=DerunitRefType(value=2), value=PerCent(value=5000)
        ),
        op_mod_max_lim_pct_vainject=PerCentControlType(value=4000),
        op_mod_max_lim_var_absorb=UnsignedReactivePowerControlType(
            value=12, multiplier=_multiplier(2)
        ),
        op_mod_max_lim_pct_wabsorb=PerCentControlType(value=2500),
    )

    for method, params in translate_controls(base, []):
        await connector.apply(methods[method], params["enabled"], params["value"])

    assert m704.WSet.value == 1500  # 1000 W + 500 W
    assert (m704.VarSetMod.value, m704.VarSet.value) == (4, 1500)
    assert m702.VarMaxInj.value == 2000  # 50% of setMaxVar 4000
    assert m702.VAMax.value == 4000  # 40% of setMaxVA 10000
    assert m702.VarMaxAbs.value == 1200
    assert m702.WChaRteMax.value == 1250  # 25% of 5000


def test_the_connector_offers_each_new_element() -> None:
    from py20305.connectors.sunspec.connector import SunSpecConnector

    for element in (
        "opModTargetVar",
        "opModDeltaW",
        "opModDeltaVar",
        "opModMaxLimPctWAbsorb",
        "opModMaxLimVarInject",
        "opModMaxLimVarAbsorb",
        "opModMaxLimPctVarInject",
        "opModMaxLimPctVarAbsorb",
        "opModMaxLimPctVAInject",
        "opModMaxLimPctVAAbsorb",
    ):
        method = next(e.method for e in ALL_ELEMENTS if e.element == element)
        assert method in vars(SunSpecConnector), element


@pytest.mark.parametrize(
    "element",
    ["opModFreqWatt", "opModWattPF", "opModTargetV", "opModFixedV"],
)
def test_elements_with_no_sunspec_mapping_are_left_unimplemented(element: str) -> None:
    from py20305.connectors.sunspec.connector import SunSpecConnector

    method = next(e.method for e in ALL_ELEMENTS if e.element == element)
    assert method not in vars(SunSpecConnector)


def _connector_over(models: dict[int, Any]) -> Any:
    from py20305.connectors.sunspec.connector import SunSpecConnector

    connector = object.__new__(SunSpecConnector)
    connector._core = _core(models)
    return connector


@pytest.mark.parametrize(
    ("m702", "cleared"),
    [
        pytest.param(_model_702(), set(), id="every-setting"),
        pytest.param(_model_702(VarMaxInj=None), {3, 6}, id="no-var-inject-setting"),
        pytest.param(_model_702(VarMaxAbsRtg=0), {2, 5}, id="no-var-absorb-rating"),
        pytest.param(_model_702(VAMax=None), {1}, id="no-va-setting"),
        pytest.param(_model_702(VAChaRteMax=None), {0}, id="no-va-charge-setting"),
        pytest.param(_model_702(WChaRteMaxRtg=0), {4, 7}, id="no-charge-rate"),
    ],
)
def test_the_limit_bits_offered_follow_the_settings_the_device_has(
    m702: _Model, cleared: set[int]
) -> None:
    connector = _connector_over({702: m702})

    bits = connector.supported_modes2()

    # Every DERControlType2 limit but opModTargetV (bit 9).
    implemented = sum(1 << bit for bit in range(9))
    assert bits == implemented & ~sum(1 << bit for bit in cleared)


@pytest.mark.parametrize(
    ("m704", "kept"),
    [
        pytest.param(_model_704(), {21, 22, 27, 28}, id="absolute-setpoints"),
        pytest.param(_model_704(VarSet=None), {22, 28}, id="no-var-set"),
        pytest.param(_model_704(WSet=None, WSetPct=None), {21, 27}, id="no-w-set"),
    ],
)
def test_target_and_delta_bits_follow_the_absolute_setpoints(m704: _Model, kept: set[int]) -> None:
    connector = _connector_over({704: m704})
    target_and_delta = sum(1 << bit for bit in (21, 22, 27, 28))

    values = connector._without_missing_trip_curves(
        {"modesSupported": target_and_delta | (1 << 7)}, "modesSupported"
    )

    assert values["modesSupported"] == sum(1 << bit for bit in kept) | (1 << 7)
