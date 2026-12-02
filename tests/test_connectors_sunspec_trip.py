"""Tests for the SunSpec connector's ride-through curves (models 707 to 710).

The fake trip model below behaves as the SunSpec models define: curve 1 is the
curve set in force, a write to ``AdptCrvReq`` copies the requested curve set into
curve 1, and ``AdptCrvRslt`` reports completion.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from py20305.connectors.base import ConnectorValueError
from py20305.connectors.control_errors import ModeNotSupportedError
from py20305.connectors.sunspec import _ieee2030_5 as convert
from py20305.events.response import ResponseCode, response_code_for_dispatch_error

# -- A fake SunSpec trip model -----------------------------------------------------


class _Point:
    """A SunSpec point whose engineering value is stored as given."""

    def __init__(self, value: Any = None) -> None:
        self.value = value
        self.writes = 0

    @property
    def cvalue(self) -> Any:
        return self.value

    @cvalue.setter
    def cvalue(self, value: Any) -> None:
        self.value = value

    def read(self) -> None:
        pass

    def write(self) -> None:
        self.writes += 1


class _CurvePoint:
    def __init__(self, level_point: str) -> None:
        setattr(self, level_point, _Point(0))
        self.Tms = _Point(0)


class _Curve:
    """One curve of a curve set: MustTrip, MayTrip or MomCess."""

    def __init__(self, level_point: str, npt: int, *, implemented: bool = True) -> None:
        # pysunspec2 reads a point the device does not implement as None.
        self.ActPt = _Point(0 if implemented else None)
        self.Pt = [_CurvePoint(level_point) for _ in range(npt)]


class _CurveSet:
    def __init__(self, level_point: str, npt: int, missing: tuple[str, ...] = ()) -> None:
        self.ReadOnly = _Point(0)
        for name in convert.TRIP_CURVES:
            setattr(self, name, _Curve(level_point, npt, implemented=name not in missing))
        self.writes = 0

    def write(self) -> None:
        self.writes += 1


class _AdoptRequest(_Point):
    def __init__(self, model: _TripModel) -> None:
        super().__init__(0)
        self._model = model

    def write(self) -> None:
        super().write()
        source = self._model.Crv[self.value - 1]
        active = self._model.Crv[0]
        level = self._model.level_point
        for name in convert.TRIP_CURVES:
            src, dst = getattr(source, name), getattr(active, name)
            if src.ActPt.value is None:
                continue
            dst.ActPt.value = src.ActPt.value
            for i in range(len(src.Pt)):
                getattr(dst.Pt[i], level).value = getattr(src.Pt[i], level).value
                dst.Pt[i].Tms.value = src.Pt[i].Tms.value
        self._model.AdptCrvRslt.value = 1


class _TripModel:
    def __init__(
        self,
        model_id: int,
        *,
        ena: int = 0,
        npt: int = 8,
        missing: tuple[str, ...] = (),
        curve_sets: int = 2,
    ) -> None:
        self.level_point = "V" if model_id in (707, 708) else "Hz"
        self.Ena = _Point(ena)
        self.AdptCrvRslt = _Point(0)
        self.AdptCrvReq = _AdoptRequest(self)
        setattr(self, f"{self.level_point}_SF", _Point(-1))
        self.Tms_SF = _Point(-2)
        self.Crv = [_CurveSet(self.level_point, npt, missing) for _ in range(curve_sets)]

    def read(self) -> None:
        pass

    def set_active(self, name: str, points: list[tuple[float, float]]) -> None:
        curve = getattr(self.Crv[0], name)
        curve.ActPt.value = len(points)
        for i, (level, seconds) in enumerate(points):
            getattr(curve.Pt[i], self.level_point).value = level
            curve.Pt[i].Tms.value = seconds

    def active(self, name: str) -> list[tuple[float, float]]:
        curve = getattr(self.Crv[0], name)
        return [
            (getattr(point, self.level_point).value, point.Tms.value)
            for point in curve.Pt[: curve.ActPt.value]
        ]


# The device's own settings, which the connector must give back.
_OWN_HV_MUST_TRIP = [(120.0, 0.16), (110.0, 13.0)]
_OWN_HV_MAY_TRIP = [(118.0, 0.2)]
_OWN_HV_MOM_CESS = [(110.0, 0.0), (110.0, 13.0)]


@pytest.fixture
def hv_model() -> _TripModel:
    model = _TripModel(708, ena=0)
    model.set_active("MustTrip", _OWN_HV_MUST_TRIP)
    model.set_active("MayTrip", _OWN_HV_MAY_TRIP)
    model.set_active("MomCess", _OWN_HV_MOM_CESS)
    return model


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
def _no_adoption_wait():
    with patch("py20305.connectors.sunspec._modbus.time.sleep"):
        yield


def _curve(points: list[tuple[int, int]], multiplier: int = -2) -> dict[str, Any]:
    """Return an IEEE 2030.5 DERCurve of (seconds, level) points scaled by ``multiplier``."""
    return {
        "xMultiplier": multiplier,
        "yMultiplier": multiplier,
        "yRefType": 4,
        "CurveData": [{"xvalue": x, "yvalue": y} for x, y in points],
    }


# The conformance procedure's high voltage must-trip and momentary-cessation
# curves: seconds and percent of nominal, in hundredths.
_HV_MUST_TRIP = _curve([(16, 12000), (16, 11000), (1200, 11000), (1200, 10000), (10000, 10000)])
_HV_MOM_CESS = _curve([(0, 10000), (1200, 10000)])
_HV_MUST_TRIP_POINTS = [(120.0, 0.16), (110.0, 0.16), (110.0, 12.0), (100.0, 12.0), (100.0, 100.0)]


def _flat(points: list[tuple[float, float]]) -> list[float]:
    """Return a list of points as one list of numbers, for ``pytest.approx``."""
    return [value for point in points for value in point]


async def _apply(core: Any, controls: convert.Controls, element: str, value: Any) -> None:
    params = {"enabled": value is not None, "value": value}
    method, core_params = controls.translate(element, params)
    await getattr(core, method)(core_params)


# -- Translation -------------------------------------------------------------------


def test_a_ride_through_curve_is_translated_to_levels_and_seconds() -> None:
    method, params = convert.Controls().translate(
        "opModHVRTMustTrip", {"enabled": True, "value": _HV_MUST_TRIP}
    )

    assert method == "update_trip"
    assert params["model"] == 708
    assert params["element"] == "opModHVRTMustTrip"
    must_trip = params["curves"]["MustTrip"]
    points = list(zip(must_trip["levels"], must_trip["seconds"], strict=True))
    assert _flat(points) == pytest.approx(_flat(_HV_MUST_TRIP_POINTS))
    assert params["curves"]["MayTrip"] is None
    assert params["curves"]["MomCess"] is None


@pytest.mark.parametrize(
    ("element", "model_id", "curve"),
    [
        ("opModLVRTMustTrip", 707, "MustTrip"),
        ("opModLVRTMayTrip", 707, "MayTrip"),
        ("opModLVRTMomentaryCessation", 707, "MomCess"),
        ("opModHVRTMustTrip", 708, "MustTrip"),
        ("opModHVRTMayTrip", 708, "MayTrip"),
        ("opModHVRTMomentaryCessation", 708, "MomCess"),
        ("opModLFRTMustTrip", 709, "MustTrip"),
        ("opModLFRTMayTrip", 709, "MayTrip"),
        ("opModHFRTMustTrip", 710, "MustTrip"),
        ("opModHFRTMayTrip", 710, "MayTrip"),
    ],
)
def test_each_ride_through_element_sets_one_curve_of_its_trip_model(
    element: str, model_id: int, curve: str
) -> None:
    _, params = convert.Controls().translate(element, {"enabled": True, "value": _HV_MOM_CESS})

    assert params["model"] == model_id
    assert [name for name, points in params["curves"].items() if points] == [curve]


def test_the_curves_of_one_trip_model_are_carried_together() -> None:
    controls = convert.Controls()
    controls.translate("opModHVRTMustTrip", {"enabled": True, "value": _HV_MUST_TRIP})

    _, params = controls.translate(
        "opModHVRTMomentaryCessation", {"enabled": True, "value": _HV_MOM_CESS}
    )

    assert params["curves"]["MustTrip"] is not None
    assert params["curves"]["MomCess"] is not None


# -- Writing to the device ---------------------------------------------------------


async def test_a_must_trip_curve_is_adopted_and_the_function_enabled(hv_model) -> None:
    core = _core({708: hv_model})

    await _apply(core, convert.Controls(), "opModHVRTMustTrip", _HV_MUST_TRIP)

    assert hv_model.AdptCrvReq.value == 2
    assert _flat(hv_model.active("MustTrip")) == pytest.approx(_flat(_HV_MUST_TRIP_POINTS))
    assert hv_model.Ena.value == 1


async def test_curves_no_control_sets_keep_the_devices_own_points(hv_model) -> None:
    core = _core({708: hv_model})

    await _apply(core, convert.Controls(), "opModHVRTMustTrip", _HV_MUST_TRIP)

    assert hv_model.active("MayTrip") == _OWN_HV_MAY_TRIP
    assert hv_model.active("MomCess") == _OWN_HV_MOM_CESS


async def test_a_second_curve_of_the_same_model_keeps_the_first(hv_model) -> None:
    core = _core({708: hv_model})
    controls = convert.Controls()

    await _apply(core, controls, "opModHVRTMustTrip", _HV_MUST_TRIP)
    await _apply(core, controls, "opModHVRTMomentaryCessation", _HV_MOM_CESS)

    assert _flat(hv_model.active("MustTrip")) == pytest.approx(_flat(_HV_MUST_TRIP_POINTS))
    assert _flat(hv_model.active("MomCess")) == pytest.approx([100.0, 0.0, 100.0, 12.0])


async def test_a_withdrawn_curve_returns_to_the_devices_own_points(hv_model) -> None:
    core = _core({708: hv_model})
    controls = convert.Controls()
    await _apply(core, controls, "opModHVRTMustTrip", _HV_MUST_TRIP)
    await _apply(core, controls, "opModHVRTMomentaryCessation", _HV_MOM_CESS)

    await _apply(core, controls, "opModHVRTMomentaryCessation", None)

    assert hv_model.active("MomCess") == _OWN_HV_MOM_CESS
    assert _flat(hv_model.active("MustTrip")) == pytest.approx(_flat(_HV_MUST_TRIP_POINTS))
    assert hv_model.Ena.value == 1


async def test_withdrawing_every_curve_restores_the_devices_settings_and_enable(
    hv_model,
) -> None:
    core = _core({708: hv_model})
    controls = convert.Controls()
    await _apply(core, controls, "opModHVRTMustTrip", _HV_MUST_TRIP)

    await _apply(core, controls, "opModHVRTMustTrip", None)

    assert hv_model.active("MustTrip") == _OWN_HV_MUST_TRIP
    assert hv_model.active("MayTrip") == _OWN_HV_MAY_TRIP
    assert hv_model.active("MomCess") == _OWN_HV_MOM_CESS
    assert hv_model.Ena.value == 0


async def test_settings_are_read_again_after_they_were_restored(hv_model) -> None:
    core = _core({708: hv_model})
    controls = convert.Controls()
    await _apply(core, controls, "opModHVRTMustTrip", _HV_MUST_TRIP)
    await _apply(core, controls, "opModHVRTMustTrip", None)
    # The device's own curve changes while no control is in force.
    hv_model.set_active("MayTrip", [(117.0, 1.0)])

    await _apply(core, controls, "opModHVRTMustTrip", _HV_MUST_TRIP)
    await _apply(core, controls, "opModHVRTMustTrip", None)

    assert hv_model.active("MayTrip") == [(117.0, 1.0)]


async def test_a_withdrawal_before_any_write_changes_nothing(hv_model) -> None:
    core = _core({708: hv_model})

    await _apply(core, convert.Controls(), "opModHVRTMustTrip", None)

    assert hv_model.Crv[1].writes == 0
    assert hv_model.AdptCrvReq.writes == 0
    assert hv_model.Ena.writes == 0


async def test_a_frequency_curve_is_written_to_the_hz_points() -> None:
    lf_model = _TripModel(709)
    core = _core({709: lf_model})
    lf_must_trip = _curve([(16, 5300), (16, 5690), (27000, 5690), (27000, 5850), (40000, 5850)])

    await _apply(core, convert.Controls(), "opModLFRTMustTrip", lf_must_trip)

    expected = [(53.0, 0.16), (56.9, 0.16), (56.9, 270.0), (58.5, 270.0), (58.5, 400.0)]
    assert _flat(lf_model.active("MustTrip")) == pytest.approx(_flat(expected))
    assert lf_model.Ena.value == 1


async def test_a_frequency_level_beyond_the_uint16_range_is_written_to_the_uint32_point() -> None:
    """Models 709 and 710 hold Hz in a uint32: 50 Hz at Hz_SF -4 is 500000."""
    lf_model = _TripModel(709)
    lf_model.Hz_SF.value = -4
    core = _core({709: lf_model})

    await _apply(core, convert.Controls(), "opModLFRTMustTrip", _curve([(16, 5000)]))

    assert _flat(lf_model.active("MustTrip")) == pytest.approx([50.0, 0.16])


async def test_the_curve_is_staged_in_the_first_writable_curve_set() -> None:
    hv_model = _TripModel(708, curve_sets=3)
    hv_model.Crv[1].ReadOnly.value = 1
    core = _core({708: hv_model})

    await _apply(core, convert.Controls(), "opModHVRTMustTrip", _HV_MUST_TRIP)

    assert hv_model.Crv[1].writes == 0
    assert hv_model.Crv[2].writes == 1
    assert hv_model.AdptCrvReq.value == 3
    assert _flat(hv_model.active("MustTrip")) == pytest.approx(_flat(_HV_MUST_TRIP_POINTS))


async def test_the_devices_settings_are_restored_through_the_writable_curve_set() -> None:
    hv_model = _TripModel(708, curve_sets=3)
    hv_model.Crv[1].ReadOnly.value = 1
    hv_model.set_active("MustTrip", _OWN_HV_MUST_TRIP)
    core = _core({708: hv_model})
    controls = convert.Controls()
    await _apply(core, controls, "opModHVRTMustTrip", _HV_MUST_TRIP)

    await _apply(core, controls, "opModHVRTMustTrip", None)

    assert hv_model.Crv[1].writes == 0
    assert hv_model.active("MustTrip") == _OWN_HV_MUST_TRIP


async def test_a_device_without_the_trip_model_declines_the_control() -> None:
    core = _core({})

    with pytest.raises(ModeNotSupportedError, match="model 708"):
        await _apply(core, convert.Controls(), "opModHVRTMustTrip", _HV_MUST_TRIP)


async def test_a_device_with_no_writable_curve_set_declines_the_control(hv_model) -> None:
    hv_model.Crv[1].ReadOnly.value = 1
    core = _core({708: hv_model})

    with pytest.raises(ModeNotSupportedError, match="no writable curve set"):
        await _apply(core, convert.Controls(), "opModHVRTMustTrip", _HV_MUST_TRIP)

    assert hv_model.Crv[1].writes == 0


@pytest.mark.parametrize(
    "points",
    [
        pytest.param([(-16, 12000)], id="negative-duration"),
        pytest.param([(16, -100)], id="negative-level"),
        # 7000 % of nominal is 70000 at V_SF -1, beyond a uint16.
        pytest.param([(16, 700000)], id="level-beyond-register"),
    ],
)
async def test_a_point_the_registers_cannot_hold_is_refused_before_any_write(
    hv_model, points: list[tuple[int, int]]
) -> None:
    core = _core({708: hv_model})

    with pytest.raises(ConnectorValueError):
        await _apply(core, convert.Controls(), "opModHVRTMustTrip", _curve(points))

    assert hv_model.Crv[1].writes == 0
    assert hv_model.Ena.value == 0


async def test_a_curve_longer_than_the_device_holds_is_refused_as_invalid() -> None:
    hv_model = _TripModel(708, npt=3)
    core = _core({708: hv_model})

    with pytest.raises(ConnectorValueError, match="holds only 3") as refused:
        await _apply(core, convert.Controls(), "opModHVRTMustTrip", _HV_MUST_TRIP)

    assert response_code_for_dispatch_error(refused.value) is ResponseCode.INVALID
    assert hv_model.Crv[1].writes == 0
    assert hv_model.Ena.value == 0


async def test_a_refused_first_curve_does_not_record_the_devices_settings(hv_model) -> None:
    """A later control reads the device's settings as they are then, not as they were."""
    core = _core({708: hv_model})
    controls = convert.Controls()
    too_long = _curve([(i, 11000) for i in range(9)])
    with pytest.raises(ConnectorValueError):
        await _apply(core, controls, "opModHVRTMustTrip", too_long)
    hv_model.set_active("MayTrip", [(117.0, 1.0)])

    await _apply(core, controls, "opModHVRTMustTrip", _HV_MUST_TRIP)
    await _apply(core, controls, "opModHVRTMustTrip", None)

    assert hv_model.active("MayTrip") == [(117.0, 1.0)]


@pytest.mark.parametrize(
    "points",
    [
        # 6553.5 % of nominal is 65535 at V_SF -1: SunSpec's "not implemented".
        pytest.param([(16, 655350)], id="level-is-the-not-implemented-value"),
        # 42949672.95 s is 4294967295 at Tms_SF -2.
        pytest.param([(4294967295, 11000)], id="duration-is-the-not-implemented-value"),
    ],
)
async def test_a_point_that_encodes_to_the_not_implemented_value_is_refused(
    hv_model, points: list[tuple[int, int]]
) -> None:
    core = _core({708: hv_model})

    with pytest.raises(ConnectorValueError):
        await _apply(core, convert.Controls(), "opModHVRTMustTrip", _curve(points))

    assert hv_model.Crv[1].writes == 0


async def test_a_level_the_encoder_rounds_to_the_not_implemented_value_is_refused(
    hv_model,
) -> None:
    """655.345 at V_SF -2 scales to 65534.5, which pysunspec2 writes as 65535."""
    hv_model.V_SF.value = -2
    core = _core({708: hv_model})
    curve = _curve([(16, 655345)], multiplier=-3)

    with pytest.raises(ConnectorValueError, match="level"):
        await _apply(core, convert.Controls(), "opModHVRTMustTrip", curve)

    assert hv_model.Crv[1].writes == 0


async def test_a_negative_value_smaller_than_the_register_resolution_is_refused(
    hv_model,
) -> None:
    """-0.001 s rounds to 0 at Tms_SF -2, so the sign is checked before rounding."""
    core = _core({708: hv_model})
    curve = _curve([(-1, 110000)], multiplier=-3)

    with pytest.raises(ConnectorValueError, match="duration"):
        await _apply(core, convert.Controls(), "opModHVRTMustTrip", curve)

    assert hv_model.Crv[1].writes == 0


async def test_a_curve_the_device_does_not_implement_is_not_written() -> None:
    hv_model = _TripModel(708, missing=("MayTrip",))
    hv_model.set_active("MustTrip", _OWN_HV_MUST_TRIP)
    core = _core({708: hv_model})
    controls = convert.Controls()

    await _apply(core, controls, "opModHVRTMustTrip", _HV_MUST_TRIP)
    await _apply(core, controls, "opModHVRTMustTrip", None)

    assert hv_model.Crv[1].MayTrip.ActPt.value is None
    assert hv_model.active("MustTrip") == _OWN_HV_MUST_TRIP


async def test_a_control_for_a_curve_the_device_does_not_implement_is_declined() -> None:
    hv_model = _TripModel(708, missing=("MayTrip",))
    core = _core({708: hv_model})

    with pytest.raises(ModeNotSupportedError, match="does not implement the MayTrip curve"):
        await _apply(core, convert.Controls(), "opModHVRTMayTrip", _HV_MUST_TRIP)

    assert hv_model.Crv[1].writes == 0


# -- The connector -----------------------------------------------------------------


async def test_a_declined_curve_is_not_carried_into_the_next_write_of_its_model() -> None:
    """A curve the device refused is dropped from the merged state of its model."""
    from py20305.connectors.sunspec.connector import SunSpecConnector

    connector = object.__new__(SunSpecConnector)
    connector._controls = convert.Controls()
    connector._lock = None
    sent: list[dict[str, Any]] = []

    class _Core:
        async def update_trip(self, params: dict[str, Any]) -> None:
            if params["curves"]["MomCess"] is not None and not sent:
                raise ModeNotSupportedError("refused")
            sent.append(params)

    connector._core = _Core()

    with pytest.raises(ModeNotSupportedError):
        await connector.update_op_mod_hvrt_momentary_cessation(
            {"enabled": True, "value": _HV_MOM_CESS}
        )
    await connector.update_op_mod_hvrt_must_trip({"enabled": True, "value": _HV_MUST_TRIP})

    assert sent[0]["curves"]["MomCess"] is None
    assert sent[0]["curves"]["MustTrip"] is not None


def _connector_over(models: dict[int, Any]) -> Any:
    """Return a SunSpec connector whose core reads a device with ``models``."""
    from py20305.connectors.sunspec.connector import SunSpecConnector

    connector = object.__new__(SunSpecConnector)
    connector._core = _core(models)
    return connector


# CtrlModes LV_TRIP and HV_TRIP: every voltage ride-through bit.
_VOLTAGE_TRIP_BITS = sum(1 << bit for bit in range(12, 15)) | sum(1 << bit for bit in range(17, 20))


def test_ride_through_bits_are_kept_for_curves_the_device_can_take() -> None:
    connector = _connector_over({707: _TripModel(707), 708: _TripModel(708)})

    values = connector._without_missing_trip_curves(
        {"modesSupported": _VOLTAGE_TRIP_BITS}, "modesSupported"
    )

    assert values["modesSupported"] == _VOLTAGE_TRIP_BITS


def test_ride_through_bits_are_cleared_for_curves_the_device_does_not_have() -> None:
    connector = _connector_over({708: _TripModel(708, missing=("MayTrip",))})

    values = connector._without_missing_trip_curves(
        {"modesEnabled": _VOLTAGE_TRIP_BITS}, "modesEnabled"
    )

    # Only opModHVRTMomentaryCessation (13) and opModHVRTMustTrip (14) remain.
    assert values["modesEnabled"] == (1 << 13) | (1 << 14)


def test_ride_through_bits_are_kept_when_a_later_curve_set_is_writable() -> None:
    hv_model = _TripModel(708, curve_sets=3)
    hv_model.Crv[1].ReadOnly.value = 1
    connector = _connector_over({708: hv_model})

    values = connector._without_missing_trip_curves({"modesSupported": 1 << 14}, "modesSupported")

    assert values["modesSupported"] == 1 << 14


def test_ride_through_bits_are_cleared_when_the_curve_set_is_read_only() -> None:
    hv_model = _TripModel(708)
    hv_model.Crv[1].ReadOnly.value = 1
    connector = _connector_over({708: hv_model})

    values = connector._without_missing_trip_curves(
        {"modesSupported": (1 << 14) | (1 << 20)}, "modesSupported"
    )

    assert values["modesSupported"] == 1 << 20
