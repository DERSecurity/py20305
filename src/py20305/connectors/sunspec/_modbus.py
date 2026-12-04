"""Transport-neutral SunSpec Modbus connector for physical DER devices.

All Modbus I/O runs on a worker thread to avoid blocking the event loop: the
default executor for a TCP device, and a thread of its own for a serial device
(see ``SunSpecModbusConnector._run_io``). Supports TCP, RTU (serial), and
TCP/TLS transports via pysunspec2.

Two locks order the I/O. Each connector has an asyncio lock, so one device's
operations do not overlap. Devices on one serial port also share that port's
:class:`~py20305.connectors.shared_link.SharedLink`, held around each request
and response, around opening the port and around reopening it, so their frames
do not interleave on the trunk. The link is held per exchange and not per
operation: an operation is many exchanges and may sleep between them, and a
device that does not answer would otherwise hold the port for every timeout of
the operation while the other devices wait. A TCP device owns its socket and
takes no link.

This module depends on nothing else in this package; callers
inject an optional ``report`` callback for operational diagnostics.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import math
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Literal, NoReturn, TypeVar

from py20305._log import get_logger
from py20305.connectors.control_errors import ModeNotSupportedError
from py20305.connectors.errors import (
    ConnectorConnectionError,
    ConnectorTimeoutError,
    ConnectorValueError,
    ConnectorWriteError,
)
from py20305.connectors.shared_link import SharedLink, serial_link
from py20305.connectors.sunspec._meter import (
    METER_MODEL_IDS,
    PowerSignCalibrator,
    read_meter,
)

_T = TypeVar("_T")

#: Method-return alias matching the connector contract (an optional dict).
ConnectorPayload = dict[str, Any] | None

#: Optional diagnostics sink. Matches the client's ``diagnostics.report``
#: signature ``(level, message, *, source, dedup_key, details, ...)``; the
#: an out-of-process connector leaves it unset and relies on logging.
ReportCallback = Callable[..., None]

logger = get_logger(__name__)

#: Device roles this connector reads. ``der`` reads the 7xx DER models; the
#: meter roles read a SunSpec meter model.
_ROLES: tuple[str, ...] = ("der", "site_meter", "der_meter")

#: Endpoints already told that a device configured as a DER looks like a meter.
#: Module-level because a failed scan discards the connector, and the next
#: construction attempt must not repeat the warning.
_ROLE_HINTS_GIVEN: set[str] = set()

# Readback delay when enable verification fails on first attempt (seconds)
_MB_READBACK_DELAY = 0.5

# After a failed model 713 read, how long monitoring skips it (seconds). The
# storage model is optional to monitoring, and a block that times out would
# otherwise cost a reconnect handshake on every cycle.
_STORAGE_RETRY_SECONDS = 600.0

# Modbus protocol exception codes (MODBUS Application Protocol, 7 Exception
# Responses) the server device emits when a request is malformed or it can't
# satisfy the read. We treat the following as PERMANENT for the lifetime of
# the connection -- no point retrying with back-off because the device's
# answer won't change between attempts:
#
#   1  ILLEGAL FUNCTION         -- function code not supported on this server
#   2  ILLEGAL DATA ADDRESS     -- requested registers not in the server's map
#   3  ILLEGAL DATA VALUE       -- value out of range for the server
#   4  SLAVE DEVICE FAILURE     -- non-recoverable processing error (commonly
#                                  returned by SunSpec servers when the model
#                                  block we're scanning isn't present at all)
#
# Codes 5 (ACKNOWLEDGE), 6 (SLAVE DEVICE BUSY), 8 (MEMORY PARITY ERROR), 10
# (GATEWAY PATH UNAVAILABLE), and 11 (GATEWAY TARGET FAILED TO RESPOND) are
# transient -- those keep the existing 3-attempt back-off.
#
# Detection: pysunspec2's ``sunspec2.modbus.modbus.ModbusClientException``
# is the actual emitter on every transport. As of pysunspec2 1.3.5 it
# raises with three distinct format strings depending on call site:
#
#   * TCP read  (modbus.py:682):  "Modbus exception N: addr: A count: C"
#   * RTU read  (modbus.py:313):  "Modbus exception N"
#   * TCP/RTU write
#     (modbus.py:412/472/784/837): "Modbus exception: N"
#
# A regex covers all three and absorbs minor format tweaks. We don't import
# the exception type directly because pysunspec2 may eventually swap
# transports and we want classification to track the message contract, not
# the exception class.
_PERMANENT_MODBUS_CODES: frozenset[int] = frozenset({1, 2, 3, 4})
_MODBUS_EXCEPTION_RE = re.compile(r"Modbus exception:?\s*(\d+)")

# pysunspec2's RTU client reports a failed open or write of the serial port
# with these prefixes (``ModbusClientRTU.open`` and its request methods).
_SERIAL_PORT_ERROR_RE = re.compile(r"Serial (init|write|close) error")
# pysunspec2's ``modbus_rtu_client`` reports a device whose settings differ from
# those the port was opened with.
_SERIAL_SETTINGS_MISMATCH_RE = re.compile(r"Modbus client (baudrate|parity) mismatch")


def _is_serial_port_error(exc: BaseException | None) -> bool:
    """Return whether ``exc`` says the serial port failed, not the device on it.

    pyserial raises ``SerialException``, an ``OSError``, when the port is gone;
    pysunspec2 wraps a failed write in its own error. A response timeout or a
    CRC error is a device or line fault and leaves the port usable.
    """
    if exc is None:
        return False
    return isinstance(exc, OSError) or bool(_SERIAL_PORT_ERROR_RE.search(str(exc)))


def _port_is_usable(port: Any) -> bool:
    """Return whether a serial handle is open and still answers a status query.

    The exception an exchange raised does not settle this. On POSIX, a removed
    USB adapter first fails pyserial's input flush with ``termios.error``, which
    is not an ``OSError``, and pysunspec2's scan turns every error into text.
    pyserial also leaves ``is_open`` True on the dead handle. Asking the handle
    how many bytes are waiting (an ioctl on POSIX, ``ClearCommError`` on
    Windows) fails once the device is gone, and succeeds after a response
    timeout or a CRC error, which leave the port usable.
    """
    if port is None or not getattr(port, "is_open", True):
        return False
    try:
        _ = port.in_waiting
    except Exception:
        return False
    return True


def _is_permanent_modbus_error(exc: BaseException) -> bool:
    """``True`` if ``exc`` is a Modbus protocol exception that won't change
    on retry. See ``_PERMANENT_MODBUS_CODES`` for the codes."""
    match = _MODBUS_EXCEPTION_RE.search(str(exc))
    return match is not None and int(match.group(1)) in _PERMANENT_MODBUS_CODES


def _finite(value: Any) -> float | None:
    """Return ``value`` as a finite float, or None for anything else."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def _percent(value: Any) -> float | None:
    """Return ``value`` as a percentage from 0 to 100, or None for anything else."""
    number = _finite(value)
    return number if number is not None and 0 <= number <= 100 else None


def _cvalue_or_none(model: Any, attr: str) -> Any:
    """Return ``model.<attr>.cvalue`` if the point exists on this model
    and is populated; ``None`` otherwise.

    Per-line points (``WL1``, ``VL2``, ...) are defined in model 701
    but a device may not expose every register. Treat both "attribute
    missing" and "raw register reads None" as no-data so the caller
    can drop that line block instead of advertising a zero reading.
    """
    point = getattr(model, attr, None)
    if point is None:
        return None
    return getattr(point, "cvalue", None)


#: Inclusive bounds on a power-factor displacement. IEEE 2030.5 requires the
#: displacement of opModFixedPFInjectW / opModFixedPFAbsorbW to be "a positive
#: value between 0.0 ... and 1.0, inclusive" (sep2_schema_2023.xsd, setMinPFOverExcited and
#: the opModFixedPF* documentation), so the lower bound is 0.0.
#:
#: Not -1.0: the reactive direction rides on the separate ``excitation`` flag, not
#: on the sign of the displacement. Model 704's PF points are ``uint16``, so a
#: negative passes the range test and then dies inside pysunspec2's encoder
#: *after* the mode-enable point has been written, which is the stranded-lever
#: failure this refuses in order to avoid. A connector that writes a signed power
#: factor derives the sign from ``excitation``, so a negative input there would
#: silently invert the requested direction.
_PF_MIN = 0.0
_PF_MAX = 1.0


#: Inclusive bounds on an ``opModMaxLimW`` percent. IEEE 2030.5 types it as
#: PerCentControlType -- a UInt16 in hundredths of a percent, "0 - 10000. (10000
#: = 100%)" -- so the percent the translator derives spans 0..100.
_PCT_MIN = 0.0
_PCT_MAX = 100.0


#: Inclusive bounds on the raw value of a ``uint16`` SunSpec register, after the
#: model's scale factor has been applied.
_U16_MIN = 0
_U16_MAX = 65535


#: The watts-typed active-power limits, keyed by the slot name used throughout
#: this module: the IEEE 2030.5 control and the model 702 rate setting it maps
#: onto. ``opModMaxLimWInject`` limits generation, which is the discharge
#: direction; ``opModMaxLimWAbsorb`` limits absorption, which is the charge
#: direction.
_P_LIM_W_CONTROLS: dict[str, tuple[str, str]] = {
    "inj": ("opModMaxLimWInject", "WDisChaRteMax"),
    "abs": ("opModMaxLimWAbsorb", "WChaRteMax"),
}

#: The nameplate rating that declares whether the device can limit that
#: direction at all. A device advertising a maximum discharge rate of zero is
#: telling us it does not do discharge-rate limiting, whatever its setting
#: register happens to read.
_P_LIM_W_RATINGS: dict[str, str] = {
    "inj": "WDisChaRteMaxRtg",
    "abs": "WChaRteMaxRtg",
}

#: The control each 704 WMaxLimPct slot belongs to, for naming it when the
#: device cannot take it.
_P_LIM_PCT_CONTROLS: dict[str, str] = {
    "any": "opModMaxLimW",
    "inj": "opModMaxLimWInject",
    "gen": "opModGenLimW",
}

#: The model 702 reactive and apparent power settings that IEEE 2030.5-2023's
#: var and VA limits lower: each one's rating and scale factor. A limit lowers
#: the setting for as long as it is in force, and the device's own setting is
#: put back when the last one clears.
_LIMIT_SETTINGS: dict[str, tuple[str, str]] = {
    "VarMaxInj": ("VarMaxInjRtg", "Var_SF"),
    "VarMaxAbs": ("VarMaxAbsRtg", "Var_SF"),
    "VAMax": ("VAMaxRtg", "VA_SF"),
    "VAChaRteMax": ("VAChaRteMaxRtg", "VA_SF"),
}

#: The model 702 setting each limit lowers (IEEE 2030.5-2023, DERControlBase).
#: opModMaxLimVarInject and opModMaxLimVarAbsorb are var; the percent var limits
#: are a percent of the base their refType names; opModMaxLimPctVAInject is a
#: percent of setMaxVA (VAMax) and opModMaxLimPctVAAbsorb of
#: setMaxChargeRateVA (VAChaRteMax).
_SETTING_LIMIT_POINT: dict[str, str] = {
    "opModMaxLimVarInject": "VarMaxInj",
    "opModMaxLimPctVarInject": "VarMaxInj",
    "opModMaxLimVarAbsorb": "VarMaxAbs",
    "opModMaxLimPctVarAbsorb": "VarMaxAbs",
    "opModMaxLimPctVAInject": "VAMax",
    "opModMaxLimPctVAAbsorb": "VAChaRteMax",
}

#: The model 702 setting a percent var limit is a percent of, by its
#: DERUnitRefType: 1 %setMaxW, 2 %setMaxVar, 8 %setMaxVA. 3 (%statVarAvail)
#: changes with the DER's output, so no setting holds it.
_PCT_VAR_BASE: dict[int, str] = {1: "WMax", 2: "VarMaxInj", 8: "VAMax"}

#: Model 704 ``VarSetMod`` VARS: ``VarSet`` holds the setpoint in var.
_VAR_SET_MOD_VARS = 4

#: DeltaBidirectionalType 2 (SHALL NOT): a delta control must not switch the DER
#: from absorbing to delivering, or back (IEEE 2030.5-2023).
_DELTA_SHALL_NOT_CROSS = 2

#: Inclusive bounds on the raw value of an ``int32`` SunSpec register.
_I32_MIN = -(2**31)
_I32_MAX = 2**31 - 1

#: The CSIP-AUS DOE limits this connector can enforce, as their
#: doeModesSupported / doeModesEnabled bits: opModGenLimW (bit 2) on model 704
#: WMaxLimPct, and opModLoadLimW (bit 3) on model 702 WChaRteMax. CSIP-AUS v1.1a
#: Annex B defines opModExpLimW and opModImpLimW at the connection point, which
#: an inverter cannot measure.
_GEN_LIM_DOE_BIT = 0x04
_LOAD_LIM_DOE_BIT = 0x08

#: Model 705 and 712 ``DeptRef`` values (curve dependent reference), and model
#: 706's, where the volt-watt curve takes only the first two. The adapter picks
#: the value for the curve's IEEE 2030.5 ``yRefType``; these are the values a
#: caller that names none gets.
_DEPT_REF_W_MAX_PCT = 0
_DEPT_REF_VA_MAX_PCT = 3

#: Model 705 ``VRef`` when the curve carries no ``vRef``: 100% of nominal, which
#: leaves the curve points unadjusted.
_VREF_UNADJUSTED_PCT = 100.0

#: Inclusive upper bounds on the raw value a trip curve point may hold. SunSpec
#: reserves 0xFFFF and 0xFFFFFFFF as "not implemented", so a value that encodes
#: to one of them would read back as no value at all.
_U16_WRITABLE_MAX = 0xFFFE
_U32_WRITABLE_MAX = 0xFFFFFFFE
#: The SunSpec trip models: each one's function name, the point that holds a
#: curve point's level, that point's scale factor, and the largest raw value it
#: holds. Models 707 and 708 give the level as a percent of nominal voltage in a
#: uint16, 709 and 710 in hertz in a uint32.
_TRIP_MODELS: dict[int, tuple[str, str, str, int]] = {
    707: ("Low Voltage Trip", "V", "V_SF", _U16_WRITABLE_MAX),
    708: ("High Voltage Trip", "V", "V_SF", _U16_WRITABLE_MAX),
    709: ("Low Frequency Trip", "Hz", "Hz_SF", _U32_WRITABLE_MAX),
    710: ("High Frequency Trip", "Hz", "Hz_SF", _U32_WRITABLE_MAX),
}
#: The curves of one trip curve set.
_TRIP_CURVES: tuple[str, ...] = ("MustTrip", "MayTrip", "MomCess")


def _resolve_point(model: Any, dotted: str) -> Any:
    """Return the point at ``dotted`` (e.g. ``"PFWInj.PF"``).

    Plain attribute access, as the nameplate and configuration reads use: a
    pysunspec2 model exposes every point its definition declares, implemented or
    not, and an unimplemented one is signalled by ``value`` rather than by
    absence. Tolerating a missing attribute here would turn a mistyped point
    name into every control silently reporting unsupported, where an
    ``AttributeError`` names the typo.
    """
    node: Any = model
    for part in dotted.split("."):
        node = getattr(node, part)
    return node


def _unimplemented_points(model: Any, names: tuple[str, ...]) -> list[str]:
    """Which of ``names`` this device does not implement.

    Almost every setpoint in model 704 is optional, so a device can implement
    the model and none of the individual registers. An unimplemented point reads
    back as ``None``, and writing to one goes wrong in two different ways: where
    its scale factor is implemented the write is accepted and the head-end is
    told a control was applied to a register the device never advertised, and
    where the scale factor is unimplemented too pysunspec2 raises out of the
    ``cvalue`` setter -- after the enable point beside it has already been
    written, leaving an enable raised over nothing.

    Checking the target first is what avoids both. It is the same question the
    model 702 rate settings ask before choosing their route.
    """
    return [name for name in names if _resolve_point(model, name).value is None]


def _rate_setting_is_supported(model_702: Any, slot: str, point: Any) -> bool:
    """Whether this device can actually be limited through its rate setting.

    An unimplemented point is the easy case: it reads back as ``None`` and the
    caller takes the percent-of-WMax fallback. The case this exists for is the
    device that *maps* the register -- so it reads as a number, typically 0 --
    without supporting it. Keying on ``value is None`` alone sends a limit to
    such a device, which answers the write with an exception and leaves the
    control unapplied, when the fallback route would have worked. That is worse
    than the behaviour the fallback was written to preserve.

    So the question is put to the nameplate instead: model 702 publishes a
    maximum rate rating per direction, and a device that can limit discharge has
    a non-zero ``WDisChaRteMaxRtg`` to say so. Zero, absent, or a model with no
    rating point at all means no declared capability, and the fallback is taken.

    Erring towards the fallback is deliberate. It is the route every device
    handled before rate settings were used at all, so a device misjudged this
    way keeps working exactly as it used to; a device misjudged the other way
    silently fails to enforce a limit the head-end believes is in force.
    """
    if point.value is None:
        return False
    rating = getattr(model_702, _P_LIM_W_RATINGS[slot])
    return bool(rating.value)


def _require_register_fit(
    value: float, scale: object, low: int, high: int, label: str, point: str
) -> None:
    """Raise unless ``value`` encodes into a register bounded by ``low`` and ``high``.

    The raw value is ``value / 10**scale``. An out-of-range one would fail inside
    pysunspec2's encoder partway through a write, so it is refused first, typed,
    and the control is reported as rejected rather than as not supported. A scale
    factor that is not an integer (unimplemented) counts as 0.
    """
    if isinstance(scale, bool) or not isinstance(scale, int):
        scale = 0
    raw = round(value / (10**scale))
    if not low <= raw <= high:
        raise ConnectorValueError(
            f"{label} {value} does not fit the {point} register at scale factor "
            f"{scale} (encodes to {raw}, outside [{low}, {high}]). Refusing to write."
        )


def _positive(point: Any) -> float | None:
    """Return a point's engineering value when it is implemented and above zero, else None."""
    if point.value is None:
        return None
    value = _finite(point.cvalue)
    return value if value is not None and value > 0 else None


def _setting_is_supported(model_702: Any, point: str) -> bool:
    """Return whether a model 702 var or VA setting can be limited on this device.

    The setting must be implemented and its rating non-zero. A device that maps
    the register but rates it at zero declares no such capability, as with the
    active-power rate settings (see ``_rate_setting_is_supported``).
    """
    rating_name, _scale = _LIMIT_SETTINGS[point]
    if getattr(model_702, point).value is None:
        return False
    return bool(getattr(model_702, rating_name).value)


def _as_number(value: object, label: str, quantity: str) -> float:
    """Return *value* as a finite float, or raise ``ConnectorValueError``.

    ``bool`` is rejected explicitly: it is an ``int`` subclass, so a stray
    ``True`` would otherwise sail through as 1.0 and be written as a setpoint.

    The conversion is guarded because the model layer types these fields as bare
    ``int``: an unbounded integer from a non-conformant head-end (the profile caps
    them at ``UInt16``) overflows ``float()``. Left unguarded that surfaces as an
    ``OverflowError``, which is untyped and so reports 251 instead of the 253 this
    validation exists to produce.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConnectorValueError(
            f"{label} {quantity} {value!r} is not a usable number; refusing to write."
        )
    try:
        number = float(value)
    except OverflowError as exc:
        raise ConnectorValueError(
            f"{label} {quantity} is too large to represent; refusing to write."
        ) from exc
    # Catches NaN and both infinities. The range checks below would reject all
    # three anyway (every comparison against NaN is False), but a "not a usable
    # number" message reads better than claiming it fell outside the bounds.
    if not math.isfinite(number):
        raise ConnectorValueError(
            f"{label} {quantity} {value!r} is not a usable number; refusing to write."
        )
    return number


def _require_power_factor(pf: object, label: str) -> float:
    """Return *pf* as a float, or raise if it is not a usable displacement.

    Neither the wire nor the model layer bounds this value: the generated
    ``PowerFactorWithExcitation`` types the displacement as a plain int, and
    inbound XML is not schema-validated, so a non-conformant head-end can hand
    the connector a displacement above unity. Both SunSpec registers that carry
    it (704 ``PFWInj``/``PFWAbs``, 123 ``OutPFSet``) are scaled integers wide
    enough to encode such a value, so the write would succeed on the wire and
    the device would silently clamp or discard it -- invisible to the connector,
    which reads back only the mode-enable point.

    Refuse instead, so the event is reported as rejected (Table 31 status 253)
    rather than started. Raising before any register write also keeps the
    mode-enable point down; a lever must not be raised for a write that will not
    happen.
    """
    value = _as_number(pf, label, "displacement")
    if not _PF_MIN <= value <= _PF_MAX:
        raise ConnectorValueError(
            f"{label} displacement {pf} outside [{_PF_MIN}, {_PF_MAX}]; IEEE 2030.5 "
            f"requires a displacement of at most unity. Refusing to write."
        )
    return value


def _require_percent(pct: object, label: str) -> float:
    """Return *pct* as a float percent, or raise if it is outside 0..100.

    Same unbounded-input problem as :func:`_require_power_factor`: ``PerCent`` is
    a ``UInt16`` in the profile but a bare ``int`` in the generated model, and
    the percent lands on the unsigned ``WMaxLimPct`` register. A negative value
    dies inside pysunspec2's encoder (``'H' format requires 0 <= number``) *after*
    the enable bit was raised, stranding the lever over a stale setpoint; a value
    above 100 encodes cleanly and installs a nonsense limit.

    Deliberately a refusal rather than a clamp, unlike the watts-to-percent
    conversion in ``_apply_p_lim_w_without_register``. There the *input* is a
    valid active-power limit and only the derived percent overflows, so
    reducing it to 100 still expresses the operator's limit. Here the input
    itself is outside the range the profile declares, so there is nothing to
    honour -- and clamping a negative to 0 would command full curtailment that
    nobody asked for.
    """
    value = _as_number(pct, label, "percent")
    if not _PCT_MIN <= value <= _PCT_MAX:
        raise ConnectorValueError(
            f"{label} percent {pct} outside [{_PCT_MIN}, {_PCT_MAX}]; IEEE 2030.5 types "
            f"it as a PerCent (0-10000 hundredths). Refusing to write."
        )
    return value


def _require_watts(watts: object, label: str) -> float:
    """Return *watts* as a finite, non-negative float, or raise.

    Route-independent validation, applied before the connector decides whether a
    limit lands on a model 702 rate setting or on the percent fallback. Both
    routes need a usable non-negative magnitude, and neither can be trusted to
    notice a bad one on its own: the register path would hand it to pysunspec2's
    encoder, and the fallback would divide it into a percent, where a negative
    silently clamps to 0 and commands the full curtailment nobody asked for.

    Negative is a refusal rather than a clamp because IEEE 2030.5 types these
    controls as ``UnsignedActivePower``: a negative is not a limit the profile
    can express, so there is nothing to honour.
    """
    value = _as_number(watts, label, "watts")
    if value < 0:
        raise ConnectorValueError(
            f"{label} {watts} W is negative; IEEE 2030.5 types it as an "
            f"UnsignedActivePower. Refusing to write."
        )
    return value


def _zero_left_by_a_restart(point: Any, baseline: float | None) -> bool:
    """Return whether a rate setting reads 0 W with no value of its own captured.

    A clear with no limit in force leaves the setting alone, except this case:
    a 0 W setting with nothing captured is a 0 W limit that a restart during
    its event left behind, and keeping it would stop the device charging or
    discharging for good.
    """
    return baseline is None and _finite(point.cvalue) == 0


def _require_uint16_watts(watts: float, w_sf: int, label: str) -> float:
    """Return *watts*, or raise if it will not encode into the register.

    Takes the device-specific upper bound that :func:`_require_watts` cannot:
    the model 702 rate settings are ``uint16`` scaled by ``W_SF``, so the value
    that actually reaches the wire is ``watts / 10**W_SF``. Nothing upstream
    bounds the watts against *this* device's ``W_SF``, and an out-of-range
    result dies inside pysunspec2's encoder (``'H' format requires
    0 <= number <= 65535``) partway through the write.

    Deliberately a refusal rather than a clamp. Clamping a derived percent to 100
    still expresses the operator's limit, because the percent is only a
    representation of it; here an overflowing value is one this device cannot
    represent at all, so there is nothing faithful to write.
    """
    raw = round(watts / (10**w_sf))
    if not _U16_MIN <= raw <= _U16_MAX:
        raise ConnectorValueError(
            f"{label} {watts} W does not fit the model 702 uint16 register at "
            f"W_SF={w_sf} (encodes to {raw}, outside [{_U16_MIN}, {_U16_MAX}]). "
            f"Refusing to write."
        )
    return watts


def _whole_seconds(seconds: object, control: str, quantity: str) -> int:
    """Return *seconds* rounded to whole seconds that fit a ``uint16`` register.

    Model 705 ``VRefAutoTms`` has no scale factor, so the register holds whole
    seconds. A value that cannot be held is refused before anything is written.
    """
    number = _as_number(seconds, control, quantity)
    if not _U16_MIN <= number <= _U16_MAX:
        raise ConnectorValueError(
            f"{control} {quantity} {number:g} s does not fit a register holding "
            f"{_U16_MIN} to {_U16_MAX} s; refusing to write."
        )
    return round(number)


def _scale_factor(model: Any, name: str) -> int:
    """Return the model's scale factor point ``name``, or 0 when it is not implemented."""
    value = getattr(model, name).value
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _trip_points(
    curve: dict[str, list[float]], level_scale: int, level_max: int, tms_scale: int, label: str
) -> list[tuple[float, float]]:
    """Return a ride-through curve's (level, seconds) points, or raise if one cannot be written.

    The level is scaled by ``level_scale`` and must encode to at most
    ``level_max``; the duration is a ``uint32`` scaled by ``tms_scale`` (SunSpec
    models 707 to 710). A negative,
    non-finite or oversized value is refused before anything is written, so the
    control is rejected rather than partly staged.
    """
    levels = curve["levels"]
    seconds = curve["seconds"]
    if not levels or len(levels) != len(seconds):
        raise ConnectorValueError(f"{label} curve has no points to write")
    return [
        (
            _register_value(level, level_scale, level_max, label, "level"),
            _register_value(tms, tms_scale, _U32_WRITABLE_MAX, label, "duration"),
        )
        for level, tms in zip(levels, seconds, strict=True)
    ]


def _staging_curve_set(curve_sets: Any) -> int | None:
    """Return the index of the first writable curve set after curve 1, or None.

    Curve 1 is the set in force, so a curve is staged in a later set and adopted
    from there. A set whose ``ReadOnly`` point reads 1 cannot be written.
    """
    for index in range(1, len(curve_sets)):
        if curve_sets[index].ReadOnly.value != 1:
            return index
    return None


def _require_trip_capacity(group: Any, points: list[tuple[float, float]], label: str) -> None:
    """Raise if the curve has more points than the device's curve holds (``NPt``).

    A curve the device cannot hold is a curve no write can apply, so it is
    refused as an invalid control (status 253) before anything is written.
    """
    capacity = len(group.Pt)
    if len(points) > capacity:
        raise ConnectorValueError(
            f"{label} curve has {len(points)} points but the device holds only "
            f"{capacity} (NPt); refusing to write."
        )


def _register_value(value: object, scale: int, bound: int, label: str, quantity: str) -> float:
    """Return ``value``, or raise if it is negative or its register value exceeds ``bound``.

    The sign is checked on the value itself: a negative value smaller than the
    register's resolution would otherwise round to 0 and pass. The register
    value is computed as pysunspec2 encodes a ``cvalue``: rounded to the scale
    factor's decimal places, then scaled and rounded again, so the check sees
    the value that would be written.
    """
    number = _as_number(value, label, quantity)
    raw = round(round(number, abs(scale)) / math.pow(10, scale))
    if number < 0 or raw > bound:
        raise ConnectorValueError(
            f"{label} {quantity} {number:g} does not fit the register "
            f"(0 to {bound} at scale factor {scale}); refusing to write."
        )
    return number


class SunSpecModbusConnector:
    """SunSpec Modbus connector for physical DER devices.

    Requires pysunspec2 to be installed. All Modbus operations are
    synchronous and run on a worker thread (see ``_run_io``).

    Transport-neutral: this class is the shared core behind both the
    in-process connector and an out-of-process one. It takes an
    optional ``report`` callback for operational diagnostics; when unset
    it falls back to logging and raised errors.
    """

    def __init__(
        self,
        *,
        transport: Literal["tcp", "rtu", "tcp+tls"] = "tcp",
        # TCP parameters (used by "tcp" and "tcp+tls")
        host: str = "127.0.0.1",
        port: int = 8502,
        # RTU parameters (used by "rtu")
        serial_port: str = "/dev/ttyUSB0",
        baudrate: int = 9600,
        parity: str = "N",
        # TLS parameters (used by "tcp+tls")
        ca_path: str | None = None,
        cert_path: str | None = None,
        key_path: str | None = None,
        insecure: bool = False,
        # Common parameters
        unit_id: int = 1,
        timeout: int = 5,
        scan_retries: int = 3,
        scan_retry_delay: float = 2.0,
        der_type: int = 83,
        role: str = "der",
        power_sign: str = "auto",
        report: ReportCallback | None = None,
    ) -> None:
        import sunspec2.modbus.client as ss_client  # type: ignore[import-untyped]

        if role not in _ROLES:
            raise ValueError(f"Unknown role {role!r}; expected one of {', '.join(_ROLES)}")
        self._report = report
        self.der_type = der_type
        #: ``der`` reads the 7xx DER models; a meter role reads a meter model
        #: (see ``_meter``).
        self._role = role
        #: The meter model monitoring reads, chosen at scan. None for a DER.
        self._meter_model_id: int | None = None
        # Lazily allocate the lock against the loop that's actually running
        # when fetch_*/update_* is first awaited, and rebind if the running
        # loop changes. asyncio.Lock instances bind to whichever loop first
        # awaited them and raise RuntimeError if reused on another loop --
        # which happens whenever a long-lived connector is shared across
        # event loops.
        self._lock: asyncio.Lock | None = None
        # State for the 704 WMaxLimPct register, which is a percent of WMax.
        # ``"any"`` is opModMaxLimW and ``"gen"`` is CSIP-AUS opModGenLimW.
        # ``"inj"`` is opModMaxLimWInject, which normally writes model 702
        # WDisChaRteMax instead and populates this slot only on the fallback
        # route taken when a device does not implement that register. Tracking
        # them separately keeps a write to one from clobbering the others;
        # ``_compute_merged_inject_pct`` collapses them to the effective
        # register value. Every value here is a percent -- nothing else may be
        # stored in these slots, since the merge compares them directly.
        self._p_lim_slots: dict[str, tuple[bool, float | None]] = {
            "any": (False, None),
            "inj": (False, None),
            "gen": (False, None),
        }
        # The watts behind an active opModGenLimW. Its slot holds a percent of
        # WMax, and an inject limit moves WMax, so the percent is worked out
        # again from these watts whenever that happens.
        self._gen_lim_watts: float | None = None
        # A "gen" slot write raised. The enable point is written before the
        # value, so it may be up with nothing recorded; the next clear runs
        # regardless to lower it.
        self._gen_lim_unconfirmed = False
        # Last watts opModMaxLimWInject wrote to model 702 WDisChaRteMax, for
        # diagnostics. Held apart from ``_p_lim_slots`` precisely because the
        # units differ: these are raw watts and must never reach the percent
        # merge. The charge-direction limits are recorded in ``_charge_limits``.
        self._p_lim_w_settings: dict[str, float | None] = {"inj": None}
        # The watts each active charge-direction limit asks for: opModMaxLimWAbsorb
        # ("abs"), opModMaxLimPctWAbsorb ("abs_pct", converted to watts) and
        # CSIP-AUS opModLoadLimW ("load"). All land on model 702 WChaRteMax,
        # which takes the lowest -- see _set_charge_limit.
        self._charge_limits: dict[str, float | None] = {
            "abs": None,
            "abs_pct": None,
            "load": None,
        }
        # The var or VA each active setting limit asks for, by model 702 point
        # and then by control; see _set_setting_limit.
        self._setting_limits: dict[str, dict[str, float]] = {}
        # The device's own value of each model 702 setting a limit lowered,
        # captured before the first write and written back when the last limit
        # on that setting clears.
        self._setting_baseline: dict[str, float] = {}
        # The reading each delta control started from: (delta, baseline) by
        # control. Kept while the control stays in force with the same delta,
        # so a repeated apply does not add the delta again.
        self._delta_baseline: dict[str, tuple[float, float]] = {}
        # The controls holding each model 704 setpoint, "w" (WSet) and "var"
        # (VarSet), with the write that puts each one back, in the order they
        # were applied. Withdrawing one writes the latest remaining one again
        # rather than lowering the enable under it.
        self._setpoint_owners: dict[str, dict[str, Callable[[], None]]] = {"w": {}, "var": {}}
        # The device's own WChaRteMax before the first charge-direction limit:
        # the base of opModMaxLimPctWAbsorb, and the value written back when
        # the last limit clears. Kept after the clear with the value the clear
        # wrote (_charge_cleared_to), so a later change to the register can be
        # told apart from the clear's own write.
        self._charge_baseline: float | None = None
        self._charge_cleared_to: float | None = None
        # The device's own WDisChaRteMax before the first discharge-rate limit,
        # written back when the limit clears.
        self._discharge_baseline: float | None = None
        # The device's own WMax, captured on the first mirror write of an inject
        # event and written back when the control clears. None means nothing is
        # mirrored, so there is nothing to restore.
        self._wmax_baseline: float | None = None
        # (planned WMax, baseline) while a limit is rewritten ahead of a WMax
        # increase; see _rewrite_ahead_of_wmax_increase.
        self._wmax_plan: tuple[float, float] | None = None
        #: Controls already reported as unsupported by this device. A
        #: head-end re-sends a control every event, and an operator needs
        #: to see the gap once, not on every dispatch.
        self._unsupported_reported: set[str] = set()
        #: The device's own trip settings, by trip model: its ``Ena`` and the
        #: (level, seconds) points of each curve it had in force before this
        #: connector first wrote that model, None for a curve it does not
        #: implement. A withdrawn curve is written back from here, and the whole
        #: set when every curve is withdrawn.
        self._trip_baseline: dict[
            int, tuple[Any, dict[str, list[tuple[float, float]] | None]]
        ] = {}
        self._lock_loop: asyncio.AbstractEventLoop | None = None
        #: The serial port's link, shared with every device on the port. None
        #: for the TCP transports, where each device has its own socket.
        self._link: SharedLink | None = None
        #: The serial handle this device's last exchange used. A reopen is
        #: skipped when another device has already replaced that handle.
        self._exchange_port: Any = None
        #: The thread a serial device's operations run on. None for the TCP
        #: transports, which use the default executor (see ``_run_io``).
        self._executor: ThreadPoolExecutor | None = None
        #: Monotonic time before which monitoring skips model 713 (see
        #: _STORAGE_RETRY_SECONDS).
        self._storage_retry_at = 0.0
        #: Monotonic time before which monitoring skips model 124 or 802, by model id.
        self._soc_retry_at: dict[int, float] = {}
        #: The state of charge the last monitoring read gave, in percent, and the
        #: Unix time it was read. None when that read gave none.
        self.last_state_of_charge: tuple[float, int] | None = None

        if transport == "tcp":
            self._target = ss_client.SunSpecModbusClientDeviceTCP(
                slave_id=unit_id,
                ipaddr=host,
                ipport=port,
                timeout=timeout,
            )
            self._endpoint_id = f"{host}:{port}"
        elif transport == "rtu":
            self._link = serial_link(serial_port)
            # Several devices share one serial port, so the unit ID is part of
            # the device's address.
            self._endpoint_id = f"rtu:{serial_port}#{unit_id}"
            # The executor starts its thread on the first operation, so a
            # device whose construction fails below never starts one.
            self._executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix=f"sunspec-rtu-{unit_id}"
            )
            self._target = self._create_rtu_device(
                ss_client,
                unit_id=unit_id,
                baudrate=baudrate,
                parity=parity,
                timeout=timeout,
            )
            # Every model read, point write and scan step reaches the port
            # through these two methods.
            self._target.read = self._hold_link(self._target.read)
            self._target.write = self._hold_link(self._target.write)
        elif transport == "tcp+tls":
            self._target = ss_client.SunSpecModbusClientDeviceTCP(
                slave_id=unit_id,
                ipaddr=host,
                ipport=port,
                timeout=timeout,
                tls=True,
                cafile=ca_path,
                certfile=cert_path,
                keyfile=key_path,
                insecure_skip_tls_verify=insecure,
            )
            self._endpoint_id = f"{host}:{port}"
        else:
            msg = f"Unknown transport {transport!r}; expected 'tcp', 'rtu', or 'tcp+tls'"
            raise ValueError(msg)

        self._calibrator = PowerSignCalibrator(power_sign, label=self._endpoint_id)
        self._scan_with_readiness_check(scan_retries, scan_retry_delay)

    def _create_rtu_device(
        self,
        ss_client: Any,
        *,
        unit_id: int,
        baudrate: int,
        parity: str,
        timeout: int,
    ) -> Any:
        """Create the pysunspec2 RTU device, holding the port's link.

        pysunspec2 keeps one client per port name and opens the port when the
        first device on it is created, so creation takes the link too. The
        device is created under the link's port name, so every spelling of
        the port reaches one client and one handle.

        Raises:
            ConnectorConnectionError: The port could not be opened, or, as a
                permanent failure, this device's baudrate or parity differs
                from the port's.
        """
        link = self._link
        assert link is not None
        try:
            with link:
                return ss_client.SunSpecModbusClientDeviceRTU(
                    slave_id=unit_id,
                    name=link.port_name or link.key,
                    baudrate=baudrate,
                    parity=parity,
                    timeout=timeout,
                )
        except Exception as exc:
            # The port's settings belong to the first device created on it, so
            # a mismatch does not go away on a retry. Any other failure, such as
            # a port that is not there yet, may.
            raise ConnectorConnectionError(
                f"Serial port for {self._endpoint_id} not usable: {exc}",
                permanent=bool(_SERIAL_SETTINGS_MISMATCH_RE.search(str(exc))),
            ) from exc

    def _hold_link(self, exchange: Callable[..., Any]) -> Callable[..., Any]:
        """Return ``exchange`` wrapped to hold the port's link for each call.

        The wrapper also records the handle the call used, so that
        ``_reopen_serial_port`` can tell whether another device has already
        replaced it.
        """
        link = self._link
        assert link is not None
        client = self._target.client

        @functools.wraps(exchange)
        def held(*args: Any, **kwargs: Any) -> Any:
            with link:
                self._exchange_port = client.serial
                return exchange(*args, **kwargs)

        return held

    def _scan_with_readiness_check(self, retries: int, retry_delay: float) -> None:
        """Scan SunSpec device and verify critical registers are readable.

        After a successful scan, reads model 702 to confirm that WMaxRtg
        is populated (not None).  If the device is still initializing its
        register map, the scan may succeed but reads return None; retrying
        handles that race.

        Permanent Modbus protocol exceptions (codes 1-4 -- illegal function /
        address / value, server failure) bail out after a single attempt
        without back-off. The server's answer won't change on retry, and the
        per-cycle 3 x ``retry_delay`` overhead can starve the asyncio event
        loop.
        """
        last_err: Exception | None = None
        attempts_made = 0
        for attempt in range(1, retries + 1):
            attempts_made = attempt
            try:
                self._target.scan()
                if self._role == "der":
                    self._verify_nameplate_readable()
                else:
                    self._verify_meter_readable()
                return
            except Exception as exc:
                last_err = exc
                if _is_permanent_modbus_error(exc):
                    # Permanent server-side error; further attempts will get
                    # the same response. Don't burn the retry budget or block
                    # the event loop on back-off sleeps. Logged at WARNING
                    # because a configured device missing models the
                    # the connector was told to scan is an operator-visible
                    # misconfiguration, not informational chatter.
                    logger.warning(
                        "SunSpec scan of %s failed with permanent Modbus error (no retry): %s",
                        self._endpoint_id,
                        exc,
                    )
                    break
                if self._link is not None:
                    # A failed port stays failed in pysunspec2's client, which
                    # may be older than this connector. The scan turns the
                    # original error into text, so the reopen probes the handle.
                    with contextlib.suppress(ConnectorConnectionError):
                        self._reopen_serial_port(exc)
                if attempt < retries:
                    logger.warning(
                        "SunSpec scan failed (attempt %d/%d): %s — retrying in %.0fs",
                        attempt,
                        retries,
                        exc,
                        retry_delay,
                    )
                    time.sleep(retry_delay)
        # Match the per-cycle ``_get_model`` convention: use a separate
        # dedup key for permanent vs transient errors so the warnings
        # panel doesn't collapse two operationally-distinct failure
        # modes (configured-but-missing-model vs unreachable-device)
        # into one entry.
        is_permanent = last_err is not None and _is_permanent_modbus_error(last_err)
        dedup_suffix = "permanent" if is_permanent else "transient"
        # Report the actual attempts executed -- permanent errors break out
        # after one attempt, so saying "failed after 3 attempts" when only
        # one was made misleads operators reading the diagnostics panel.
        attempt_phrase = (
            "after 1 attempt (permanent error, no retry)"
            if is_permanent
            else f"after {attempts_made} attempts"
        )
        if self._report is not None:
            self._report(
                "warnings",
                f"SunSpec scan of {self._endpoint_id} failed {attempt_phrase}: {last_err}",
                source="connector",
                dedup_key=f"sunspec_scan_{dedup_suffix}:{self._endpoint_id}",
                details={"endpoint": self._endpoint_id, "error": str(last_err)},
            )
        raise ConnectorConnectionError(
            f"SunSpec scan failed {attempt_phrase}: {last_err}",
            permanent=is_permanent,
        ) from last_err

    def _verify_nameplate_readable(self) -> None:
        """Read model 702 and check that WMaxRtg and W_SF are not None.

        Raises ConnectorConnectionError if model 702 is missing or the
        critical registers have not been populated yet.
        """
        model_instances = self._target.models.get(702)
        if not model_instances:
            self._suggest_meter_role()
            raise ConnectorConnectionError("Model 702 not found after scan")
        model = model_instances[0]
        model.read()
        if model.WMaxRtg.value is None:
            raise ConnectorConnectionError("Model 702 scanned but WMaxRtg is not yet populated")
        if model.W_SF.value is None:
            raise ConnectorConnectionError("Model 702 scanned but W_SF is not yet populated")

    def trip_curves_supported(self) -> set[tuple[int, str]]:
        """Return the (trip model, curve) pairs this device can take a ride-through curve on.

        A curve counts when the device has the trip model, a writable curve set
        to stage it in, and that curve. Uses the values the scan read, so no
        request is sent to the device.
        """
        supported: set[tuple[int, str]] = set()
        for model_id in _TRIP_MODELS:
            instances = self._target.models.get(model_id)
            if not instances:
                continue
            curve_sets = instances[0].Crv
            index = _staging_curve_set(curve_sets)
            if index is None:
                continue
            for name in _TRIP_CURVES:
                if getattr(curve_sets[index], name).ActPt.value is not None:
                    supported.add((model_id, name))
        return supported

    def charge_limit_supported(self) -> bool:
        """Return whether the device can take an absorb-direction active-power limit.

        That is model 702 WChaRteMax, implemented and with a non-zero
        WChaRteMaxRtg (see ``_rate_setting_is_supported``). Model 704 has no
        absorb-direction limit to fall back on. Answered from the values the
        last read of model 702 left, so no request is sent to the device.
        """
        instances = self._target.models.get(702)
        if not instances:
            return False
        model = instances[0]
        return _rate_setting_is_supported(model, "abs", model.WChaRteMax)

    def setting_limit_supported(self, point: str) -> bool:
        """Return whether the device can take a limit on model 702 setting ``point``.

        ``point`` is ``VarMaxInj``, ``VarMaxAbs``, ``VAMax`` or ``VAChaRteMax``. A
        limit needs the setting implemented and a non-zero rating beside it, the
        same test the active-power rate settings use. Answered from the values
        the last read of model 702 left, so no request is sent to the device.
        """
        instances = self._target.models.get(702)
        if not instances:
            return False
        return _setting_is_supported(instances[0], point)

    def target_var_supported(self) -> bool:
        """Return whether the device can take an absolute reactive power setpoint.

        That is model 704 ``VarSet`` with ``VarSetMod``, which takes the VARS
        mode. Answered from the scan's values.
        """
        instances = self._target.models.get(704)
        if not instances:
            return False
        return not _unimplemented_points(instances[0], ("VarSetEna", "VarSetMod", "VarSet"))

    def target_w_supported(self) -> bool:
        """Return whether the device can take an absolute active power setpoint.

        That is model 704 ``WSetMod`` with ``WSet``, or ``WSetPct`` as the
        percent-of-WMax fallback. Answered from the scan's values.
        """
        instances = self._target.models.get(704)
        if not instances:
            return False
        model = instances[0]
        if _unimplemented_points(model, ("WSetEna", "WSetMod")):
            return False
        return not _unimplemented_points(model, ("WSet",)) or not _unimplemented_points(
            model, ("WSetPct",)
        )

    def _model_ids(self) -> list[int]:
        """Return the SunSpec model IDs the scan found, in ascending order.

        pysunspec2 keys its model table by group name as well as by ID, so the
        names are left out.
        """
        return sorted(mid for mid in self._target.models if isinstance(mid, int))

    def _suggest_meter_role(self) -> None:
        """Warn once per endpoint when a device configured as a DER is a meter.

        The role is never changed automatically: which role a meter has (the
        site's or one DER's) is not something the device can say.
        """
        found = self._model_ids()
        meters = [mid for mid in found if mid in METER_MODEL_IDS]
        if not meters or any(700 <= mid < 800 for mid in found):
            return
        if self._endpoint_id in _ROLE_HINTS_GIVEN:
            return
        _ROLE_HINTS_GIVEN.add(self._endpoint_id)
        logger.warning(
            "SunSpec device at %s is configured as a DER but exposes meter model(s) %s "
            "and no DER model; if it is a meter, set its role to site_meter or der_meter",
            self._endpoint_id,
            ", ".join(map(str, meters)),
        )

    def _verify_meter_readable(self) -> None:
        """Choose the meter model to read and check that it reads.

        Raises ConnectorConnectionError naming the models found when the device
        exposes no meter model, or when the chosen model's real power is not
        populated yet.
        """
        found = self._model_ids()
        model_id = next((mid for mid in METER_MODEL_IDS if mid in found), None)
        if model_id is None:
            raise ConnectorConnectionError(
                f"Device configured as {self._role} exposes no SunSpec meter model "
                f"({', '.join(map(str, METER_MODEL_IDS))}); models found: "
                f"{', '.join(map(str, found)) or 'none'}"
            )
        model = self._target.models[model_id][0]
        model.read()
        if model.W.value is None:
            raise ConnectorConnectionError(
                f"Meter model {model_id} scanned but W is not yet populated"
            )
        self._meter_model_id = model_id

    # ------------------------------------------------------------------
    # Internal helpers (all synchronous, called via to_thread)
    # ------------------------------------------------------------------

    def _reopen_serial_port(self, cause: BaseException | None) -> None:
        """Reopen the serial port when it has failed, holding its link.

        The port belongs to every device on it, so it is closed and opened only
        when it has failed: the handle no longer answers a status query, or
        ``cause`` reports a port error on the handle this device last used. A
        device that timed out leaves the port as it is: closing it would cost
        the other devices a reopen for a fault that is not the port's. When
        several devices see one port failure, the first reopens the port and
        the others find a new, usable handle and leave it.
        """
        link = self._link
        client = getattr(self._target, "client", None)
        if link is None or client is None:
            return
        with link:
            port = getattr(client, "serial", None)
            if _port_is_usable(port) and (
                port is not self._exchange_port or not _is_serial_port_error(cause)
            ):
                return
            with contextlib.suppress(Exception):
                client.close()
            try:
                client.open()
            except Exception as exc:
                raise ConnectorConnectionError(
                    f"Reopening serial port for {self._endpoint_id} failed: {exc}"
                ) from exc
            logger.info("Serial port for %s reopened", self._endpoint_id)

    def _reconnect(self, cause: BaseException | None = None) -> None:
        """Reset the connection to the device to recover from a transport failure.

        A TCP device reconnects its socket. A serial device reopens its port if
        the port failed (see ``_reopen_serial_port``).
        """
        if self._link is not None:
            self._reopen_serial_port(cause)
            return
        with contextlib.suppress(Exception):
            self._target.disconnect()
        try:
            self._target.connect()
            logger.info("Modbus reconnection successful")
        except Exception as exc:
            raise ConnectorConnectionError(f"Modbus reconnection failed: {exc}") from exc

    def _get_model(self, mid: int) -> Any:
        """Read and return a SunSpec model by ID.

        On a transient failure (broken pipe, timeout), reconnects and retries
        once before raising.

        Permanent Modbus protocol exceptions (codes 1-4: illegal function /
        address / value, server failure) skip the reconnect-and-retry: the
        server's answer won't change, and the per-cycle reconnect handshake
        adds latency the polling loop pays on every cycle. Same root cause
        as scan-time fail-fast -- a device that lost a model block at
        runtime (firmware update, register-map change) would otherwise
        burn a reconnect on every fetch.
        """
        model_instances = self._target.models.get(mid)
        if not model_instances:
            raise ConnectorConnectionError(f"Device model {mid} not found")

        model = model_instances[0]
        try:
            model.read()
        except Exception as exc:
            if _is_permanent_modbus_error(exc):
                if self._report is not None:
                    self._report(
                        "warnings",
                        f"Modbus read failed for {self._endpoint_id} model {mid} "
                        f"with permanent error (no reconnect): {exc}",
                        source="connector",
                        dedup_key=f"sunspec_read_permanent:{self._endpoint_id}:{mid}",
                        details={
                            "endpoint": self._endpoint_id,
                            "model_id": mid,
                            "error": str(exc),
                        },
                    )
                raise ConnectorConnectionError(
                    f"Permanent Modbus error reading model {mid}: {exc}",
                    permanent=True,
                ) from exc

            if self._report is not None:
                self._report(
                    "warnings",
                    f"Modbus read failed for {self._endpoint_id} model {mid}: {exc} — reconnecting",
                    source="connector",
                    dedup_key=f"sunspec_read:{self._endpoint_id}:{mid}",
                    details={
                        "endpoint": self._endpoint_id,
                        "model_id": mid,
                        "error": str(exc),
                    },
                )
            self._reconnect(exc)
            try:
                model.read()
            except Exception as retry_exc:
                raise ConnectorConnectionError(
                    f"Error reading model {mid} after reconnect: {retry_exc}"
                ) from retry_exc
        return model

    def _update_enable(self, point: Any, value: int, label: str) -> None:
        """Write an enable point and verify with readback."""
        point.cvalue = value
        point.write()
        point.read()
        if point.cvalue != value:
            time.sleep(_MB_READBACK_DELAY)
            point.read()
            if point.cvalue != value:
                raise ConnectorWriteError(
                    f"{label} enable verification failed; expected {value}, read {point.cvalue}"
                )

    def _adopt_curve(self, model: Any, index: int = 2, timeout: int = 5) -> bool:
        """Request curve adoption and poll for result."""
        model.AdptCrvReq.value = index
        model.AdptCrvReq.write()
        elapsed = 0
        while elapsed < timeout:
            time.sleep(1)
            elapsed += 1
            model.AdptCrvRslt.read()
            result = model.AdptCrvRslt.value
            if result == 2:
                raise ConnectorWriteError(f"Adopt curve failed for curve {index}")
            if result == 1:
                return True
        raise ConnectorTimeoutError(f"Adopt curve timed out after {timeout}s for curve {index}")

    @staticmethod
    def _require_curve_capacity(crv: Any, n_points: int, mode: str) -> None:
        """Fail loudly when a control curve has more points than the device
        model's curve block can hold (NPt).

        The per-point write loops index ``crv.Pt[i]``; that block is a
        fixed-size SunSpec repeating group sized when the device instantiates
        the model. Writing more points than it holds otherwise dies with an
        opaque ``IndexError: list index out of range`` mid-dispatch. Surface
        an actionable error instead -- the device must be reconfigured with a
        larger NPt (the client can't grow a fixed-size device curve).
        """
        capacity = len(crv.Pt)
        if n_points > capacity:
            raise ConnectorWriteError(
                f"{mode} curve has {n_points} points but the device model holds only "
                f"{capacity} (NPt). Reduce the curve points or reconfigure the device "
                f"with a larger curve."
            )

    def _adopt_control(self, model: Any, index: int = 2, timeout: int = 5) -> bool:
        """Request control adoption and poll for result."""
        model.AdptCtlReq.value = index
        model.AdptCtlReq.write()
        elapsed = 0
        while elapsed < timeout:
            time.sleep(1)
            elapsed += 1
            model.AdptCtlRslt.read()
            result = model.AdptCtlRslt.value
            if result == 2:
                raise ConnectorWriteError(f"Adopt control failed for control {index}")
            if result == 1:
                return True
        raise ConnectorTimeoutError(f"Adopt control timed out after {timeout}s for control {index}")

    # ------------------------------------------------------------------
    # Synchronous implementations (wrapped by async methods)
    # ------------------------------------------------------------------

    def _fetch_monitoring_sync(self) -> dict[str, Any]:
        self.last_state_of_charge = None
        default = {"W": None, "Var": None, "Hz": None, "V": None, "PF": None, "VA": None, "A": None}
        if self._meter_model_id is not None:
            try:
                meter = self._get_model(self._meter_model_id)
            except ConnectorConnectionError:
                return default
            return read_meter(meter, self._meter_model_id, self._role, self._calibrator)
        try:
            model = self._get_model(701)
        except ConnectorConnectionError:
            return default

        result: dict[str, Any] = {
            "W": model.W.cvalue,
            "Var": model.Var.cvalue,
            "Hz": model.Hz.cvalue,
            "V": model.LLV.cvalue,
            "PF": model.PF.cvalue,
            "VA": model.VA.cvalue,
            "A": model.A.cvalue,
        }
        # ACType drives how many per-line reading sets a consumer
        # publishes. Model 701 declares this field mandatory but real
        # devices sometimes leave it unpopulated; treat a missing value
        # as "system readings only".
        ac_type = getattr(getattr(model, "ACType", None), "value", None)
        if ac_type is not None:
            result["ACType"] = ac_type

        # Per-line points (model 701 lines L1/L2/L3). Each line block is
        # only emitted if at least one of its points has a real value,
        # which keeps a single-phase inverter from advertising fake
        # zero-valued L2/L3 readings just because the SunSpec register
        # bank happens to exist in the model definition.
        for line in (1, 2, 3):
            line_points = {
                f"WL{line}": _cvalue_or_none(model, f"WL{line}"),
                f"VarL{line}": _cvalue_or_none(model, f"VarL{line}"),
                f"VL{line}": _cvalue_or_none(model, f"VL{line}"),
                f"PFL{line}": _cvalue_or_none(model, f"PFL{line}"),
                f"VAL{line}": _cvalue_or_none(model, f"VAL{line}"),
                f"AL{line}": _cvalue_or_none(model, f"AL{line}"),
            }
            if any(v is not None for v in line_points.values()):
                result.update(line_points)

        # Phase-to-phase voltages stay out of the line blocks above, so a device
        # that populates only these does not gain a per-line block.
        for key in ("VL1L2", "VL2L3", "VL3L1"):
            value = _cvalue_or_none(model, key)
            if value is not None:
                result[key] = value

        # Checked against the scanned models first, so a device without storage
        # costs no Modbus read, and skipped for a while after a failed read.
        storage = None
        if self._target.models.get(713) and time.monotonic() >= self._storage_retry_at:
            try:
                storage = self._get_model(713)
            except ConnectorConnectionError:
                storage = None
                self._storage_retry_at = time.monotonic() + _STORAGE_RETRY_SECONDS
            wh_avail = _cvalue_or_none(storage, "WHAvail") if storage is not None else None
            if wh_avail is not None:
                result["WHAvail"] = wh_avail

        soc = self._state_of_charge(storage)
        self.last_state_of_charge = None if soc is None else (soc, int(time.time()))
        if soc is not None:
            result["SoC"] = soc
        return result

    def _state_of_charge(self, storage: Any) -> float | None:
        """Return the state of charge in percent, or None.

        ``storage`` is model 713 as just read, or None. The sources, in order:
        model 713 ``SoC``, model 802 ``SoC`` (percent of the watt-hour rating),
        model 713 ``WHAvail`` over ``WHRtg``, and model 124 ``ChaState``. The
        first three are energy-based. Model 124 is last because ``ChaState`` is
        a percent of the amp-hour rating, which differs from the energy-based
        figure on a real battery. Model 802 or 124 is read only when no earlier
        source gave a value. A value outside 0 to 100 is not used.
        """
        if storage is not None:
            soc = _percent(_cvalue_or_none(storage, "SoC"))
            if soc is not None:
                return soc
        soc = self._optional_percent(802, "SoC")
        if soc is not None:
            return soc
        if storage is not None:
            rating = _finite(_cvalue_or_none(storage, "WHRtg"))
            available = _finite(_cvalue_or_none(storage, "WHAvail"))
            if rating is not None and rating > 0 and available is not None:
                soc = _percent(100.0 * available / rating)
                if soc is not None:
                    return soc
        return self._optional_percent(124, "ChaState")

    def _optional_percent(self, model_id: int, point: str) -> float | None:
        """Return ``point`` of an optional model as a percent, or None."""
        model = self._read_optional_model(model_id)
        return _percent(_cvalue_or_none(model, point)) if model is not None else None

    def _read_optional_model(self, model_id: int) -> Any:
        """Read a model the device may not have, or return None.

        A device without the model costs no Modbus read. After a failed read the
        model is skipped for ``_STORAGE_RETRY_SECONDS``.
        """
        if not self._target.models.get(model_id):
            return None
        if time.monotonic() < self._soc_retry_at.get(model_id, 0.0):
            return None
        try:
            return self._get_model(model_id)
        except ConnectorConnectionError:
            self._soc_retry_at[model_id] = time.monotonic() + _STORAGE_RETRY_SECONDS
            return None

    def _fetch_nameplate_sync(self) -> dict[str, Any]:
        model = self._get_model(702)

        # WMaxRtg and W_SF are required by IEEE 2030.5 DERCapability.  If
        # either reads as None the device registers haven't finished
        # initialising yet; raise so _capability_cycle logs a clear message
        # and retries on the next cycle.
        if model.WMaxRtg.value is None:
            raise ConnectorConnectionError(
                "Model 702 WMaxRtg is not yet populated (device still initialising)"
            )
        if model.W_SF.value is None:
            raise ConnectorConnectionError(
                "Model 702 W_SF is not yet populated (device still initialising)"
            )

        result: dict[str, Any] = {}
        # Scale factor fields -- only include when the point value is not None
        # (unimplemented SunSpec registers return None).
        _sf_entries: list[tuple[str, str, Any, Any]] = [
            ("WMaxRtg", "value", model.WMaxRtg.value, model.W_SF.value),
            ("WOvrExtRtg", "value", model.WOvrExtRtg.value, model.W_SF.value),
            ("WOvrExtRtgPF", "displacement", model.WOvrExtRtgPF.value, model.PF_SF.value),
            ("WUndExtRtg", "value", model.WUndExtRtg.value, model.W_SF.value),
            ("WUndExtRtgPF", "displacement", model.WUndExtRtgPF.value, model.PF_SF.value),
            ("VAMaxRtg", "value", model.VAMaxRtg.value, model.VA_SF.value),
            ("VarMaxInjRtg", "value", model.VarMaxInjRtg.value, model.Var_SF.value),
            ("VarMaxAbsRtg", "value", model.VarMaxAbsRtg.value, model.Var_SF.value),
            ("WChaRteMaxRtg", "value", model.WChaRteMaxRtg.value, model.W_SF.value),
            ("WDisChaRteMaxRtg", "value", model.WDisChaRteMaxRtg.value, model.W_SF.value),
            ("VAChaRteMaxRtg", "value", model.VAChaRteMaxRtg.value, model.VA_SF.value),
            ("VNomRtg", "value", model.VNomRtg.value, model.V_SF.value),
            ("VMaxRtg", "value", model.VMaxRtg.value, model.V_SF.value),
            ("VMinRtg", "value", model.VMinRtg.value, model.V_SF.value),
            ("ReactSusceptRtg", "value", model.ReactSusceptRtg.value, model.S_SF.value),
        ]
        for key, val_key, val, mult in _sf_entries:
            if val is not None and mult is not None:
                result[key] = {val_key: val, "multiplier": mult}
        # Direct integer fields
        result["NorOpCatRtg"] = model.NorOpCatRtg.cvalue
        result["AbnOpCatRtg"] = model.AbnOpCatRtg.cvalue
        result["CtrlModes"] = model.CtrlModes.cvalue
        # CSIP-AUS doeModesSupported, rather than the all-four default. Only used
        # when the client is in CSIP-AUS mode.
        result["DoeModesSupported"] = self._doe_modes()
        return result

    def _fetch_status_sync(self) -> dict[str, Any]:
        try:
            model = self._get_model(701)
        except ConnectorConnectionError:
            return {}

        now = int(time.time())
        result: dict[str, Any] = {
            "connectStatus": {"dateTime": now, "value": model.ConnSt.cvalue},
            "inverterStatus": {"dateTime": now, "value": model.InvSt.cvalue},
            "manufacturerStatus": {"dateTime": now, "value": "NoErr"},
            "operationalModeStatus": {"dateTime": now, "value": model.St.cvalue},
            "alarmStatus": model.Alrm.cvalue,
            "readingTime": now,
        }
        # Only include optional fields when the connector has a real value
        # (emitting value=0 for unknown fields causes the server to reject
        # the DERStatus XML with 400).
        # localControlModeStatus, storageModeStatus, storConnectStatus are
        # not available from SunSpec model 701.
        return result

    def _fetch_configuration_sync(self) -> dict[str, Any]:
        model = self._get_model(702)

        result: dict[str, Any] = {}
        _sf_entries: list[tuple[str, str, Any, Any]] = [
            ("WMax", "value", model.WMax.value, model.W_SF.value),
            ("WMaxOvrExt", "value", model.WMaxOvrExt.value, model.W_SF.value),
            ("WOvrExtPF", "displacement", model.WOvrExtPF.value, model.PF_SF.value),
            ("WMaxUndExt", "value", model.WMaxUndExt.value, model.W_SF.value),
            ("WUndExtPF", "displacement", model.WUndExtPF.value, model.PF_SF.value),
            ("VAMax", "value", model.VAMax.value, model.VA_SF.value),
            ("VarMaxInj", "value", model.VarMaxInj.value, model.Var_SF.value),
            ("VarMaxAbs", "value", model.VarMaxAbs.value, model.Var_SF.value),
            ("WChaRteMax", "value", model.WChaRteMax.value, model.W_SF.value),
            ("WDisChaRteMax", "value", model.WDisChaRteMax.value, model.W_SF.value),
            ("VAChaRteMax", "value", model.VAChaRteMax.value, model.VA_SF.value),
            ("VNom", "value", model.VNom.value, model.V_SF.value),
            ("VMax", "value", model.VMax.value, model.V_SF.value),
            ("VMin", "value", model.VMin.value, model.V_SF.value),
        ]
        for key, val_key, val, mult in _sf_entries:
            if val is not None and mult is not None:
                result[key] = {val_key: val, "multiplier": mult}
        result["CtrlModes"] = model.CtrlModes.cvalue
        # CSIP-AUS doeModesEnabled: the same bits as doeModesSupported, since
        # enabled must not exceed supported, rather than the 0x03 default.
        result["DoeModesEnabled"] = self._doe_modes()
        return result

    def _doe_modes(self) -> int:
        """The doeModesSupported / doeModesEnabled bitmap for this device.

        Each limit is advertised only where the device can take it, rather
        than advertising one it would decline: opModGenLimW where model 704
        implements WMaxLimPct, and opModLoadLimW where model 702 declares
        charge-rate limiting (the same test the load limit applies). Read from
        the scanned models instead of a fresh read: the scan reads every model
        in full, and which points a device implements does not change between
        scans. The WMax base the conversion needs is not checked here; the
        scan-readiness check already guarantees WMaxRtg.
        """
        bits = 0
        instances = self._target.models.get(704)
        if instances and not _unimplemented_points(instances[0], ("WMaxLimPct",)):
            bits |= _GEN_LIM_DOE_BIT
        instances = self._target.models.get(702)
        if instances and _rate_setting_is_supported(instances[0], "abs", instances[0].WChaRteMax):
            bits |= _LOAD_LIM_DOE_BIT
        return bits

    def _update_qv_sync(self, params: dict[str, Any]) -> None:
        """Apply the Q(V) volt-var curve (IEEE 2030.5 ``opModVoltVar``).

        The enable point is raised last, after the curve is written and adopted,
        so a failed write leaves the function as it was and never enabled on a
        curve the device did not take.
        """
        model = self._get_model(705)

        if params.get("qv_mode_enable") != 1:
            self._update_enable(model.Ena, 0, "Voltage-Reactive Power")
            return

        auto_vref = 0 if not params.get("qv_vref_auto_ena") else 1
        v_pts = params.get("qv_curve_v_pts", [])
        q_pts = params.get("qv_curve_q_pts", [])
        # The curve's own reference, not the device's previous one. Absent vRef
        # leaves the curve points unadjusted, which is 100% of nominal (IEEE
        # 2030.5-2023 opModVoltVar: the x values are multiplied by VRef / 10000
        # only when VRef is present).
        vref = params.get("qv_vref")
        vref = _VREF_UNADJUSTED_PCT if vref is None else vref
        # VRefAutoTms is whole seconds in a uint16 with no scale factor.
        auto_tms = _whole_seconds(
            params.get("qv_vref_olrt") or 0, "opModVoltVar", "autonomousVRefTimeConstant"
        )

        crv = model.Crv[1]
        self._require_curve_capacity(crv, len(v_pts), "Volt-Var (Q(V))")
        crv.ActPt.value = len(v_pts)
        crv.DeptRef.value = params.get("qv_deptref", _DEPT_REF_VA_MAX_PCT)
        crv.Pri.value = 1  # Reactive power priority
        # Engineering cvalues -- pysunspec2 handles scale-factor rounding.
        crv.VRef.cvalue = vref
        crv.VRefAutoEna.cvalue = auto_vref
        crv.VRefAutoTms.cvalue = auto_tms
        crv.RspTms.cvalue = params.get("qv_olrt") or 0

        for i, (v, q) in enumerate(zip(v_pts, q_pts, strict=True)):
            crv.Pt[i].V.cvalue = v
            crv.Pt[i].Var.cvalue = q

        crv.write()
        self._adopt_curve(model)
        self._update_enable(model.Ena, 1, "Voltage-Reactive Power")

    def _update_pv_sync(self, params: dict[str, Any]) -> None:
        """Apply the P(V) volt-watt curve (uses .W.cvalue for curve points).

        The enable point is raised after the curve is adopted; see
        ``_update_qv_sync``.
        """
        model = self._get_model(706)

        if params.get("pv_mode_enable") != 1:
            self._update_enable(model.Ena, 0, "Voltage-Active Power")
            return

        v_pts = params.get("pv_curve_v_pts", [])
        p_pts = params.get("pv_curve_p_pts", [])

        crv = model.Crv[1]
        self._require_curve_capacity(crv, len(v_pts), "Volt-Watt (P(V))")
        crv.ActPt.value = len(v_pts)
        crv.DeptRef.value = params.get("pv_deptref", _DEPT_REF_W_MAX_PCT)
        crv.RspTms.cvalue = params.get("pv_olrt") or 0

        for i, (v, p) in enumerate(zip(v_pts, p_pts, strict=True)):
            crv.Pt[i].V.cvalue = v
            crv.Pt[i].W.cvalue = p

        crv.write()
        self._adopt_curve(model)
        self._update_enable(model.Ena, 1, "Voltage-Active Power")

    def _update_qp_sync(self, params: dict[str, Any]) -> None:
        """Apply the Q(P) watt-var curve.

        The enable point is raised after the curve is adopted; see
        ``_update_qv_sync``.
        """
        model = self._get_model(712)

        if params.get("qp_mode_enable") != 1:
            self._update_enable(model.Ena, 0, "Active Power-Reactive Power")
            return

        p_pts = params.get("qp_curve_p_pts", [])
        q_pts = params.get("qp_curve_q_pts", [])

        crv = model.Crv[1]
        self._require_curve_capacity(crv, len(p_pts), "Watt-Var (Q(P))")
        crv.ActPt.value = len(p_pts)
        crv.DeptRef.value = params.get("qp_deptref", _DEPT_REF_VA_MAX_PCT)

        for i, (p, q) in enumerate(zip(p_pts, q_pts, strict=True)):
            crv.Pt[i].W.cvalue = p
            crv.Pt[i].Var.cvalue = q

        crv.write()
        self._adopt_curve(model)
        self._update_enable(model.Ena, 1, "Active Power-Reactive Power")

    def _update_trip_sync(self, params: dict[str, Any]) -> None:
        """Apply the ride-through curves of one trip model (707, 708, 709 or 710).

        ``params`` carries the model, the IEEE 2030.5 element being applied, and
        the curve in force for each of the model's three curves, or None for a
        curve no control sets. The three curves share one curve set, so they are
        written together: a curve no control sets keeps the device's own points,
        and a curve the device does not implement is not written. The set is
        staged in the first writable curve set after curve 1 and adopted before
        ``Ena`` is raised, so a refused write leaves the function as it was. When
        no control sets any curve, the device's own curves and ``Ena`` are written
        back.

        A device without the model, with no curve set to stage a curve in, or
        without the curve a control sets declines the control (IEEE 2030.5
        Table 31 status 251).
        """
        model_id: int = params["model"]
        element: str = params["element"]
        label, level_point, level_sf, level_max = _TRIP_MODELS[model_id]
        wanted = {name: curve for name, curve in params["curves"].items() if curve is not None}
        if not wanted:
            self._restore_trip(model_id)
            return
        if not self._target.models.get(model_id):
            self._control_unsupported(
                element, f"the device has no SunSpec model {model_id} ({label})"
            )
        model = self._get_model(model_id)
        index = _staging_curve_set(model.Crv)
        if index is None:
            self._control_unsupported(
                element,
                f"model {model_id} ({label}) has no writable curve set to stage a curve in",
            )
        staged = model.Crv[index]
        for name in wanted:
            if getattr(staged, name).ActPt.value is None:
                self._control_unsupported(
                    element, f"model {model_id} ({label}) does not implement the {name} curve"
                )
        level_scale = _scale_factor(model, level_sf)
        tms_scale = _scale_factor(model, "Tms_SF")
        points = {
            name: _trip_points(curve, level_scale, level_max, tms_scale, f"{element} {name}")
            for name, curve in wanted.items()
        }
        saved = self._trip_baseline.get(model_id) or self._read_trip_settings(model, level_point)
        _ena, own = saved
        curve_set = {name: points.get(name, own[name]) for name in _TRIP_CURVES}
        for name, curve_points in curve_set.items():
            if curve_points is not None:
                _require_trip_capacity(getattr(staged, name), curve_points, f"{element} {name}")
        # Recorded only once the write is certain to be attempted, so a refused
        # first control leaves nothing behind for a later one to restore.
        self._trip_baseline.setdefault(model_id, saved)
        for name, curve_points in curve_set.items():
            if curve_points is not None:
                self._stage_trip_curve(getattr(staged, name), curve_points, level_point)
        staged.write()
        self._adopt_curve(model, index + 1)
        self._update_enable(model.Ena, 1, label)

    def _restore_trip(self, model_id: int) -> None:
        """Write back the trip settings the device had before this connector wrote them.

        Nothing is written when the connector never wrote the model.
        """
        saved = self._trip_baseline.get(model_id)
        if saved is None:
            return
        label, level_point, _level_sf, _level_max = _TRIP_MODELS[model_id]
        ena, own = saved
        model = self._get_model(model_id)
        index = _staging_curve_set(model.Crv)
        if index is None:
            raise ConnectorWriteError(
                f"model {model_id} ({label}) has no writable curve set to restore the "
                f"device's own curves through"
            )
        staged = model.Crv[index]
        for name in _TRIP_CURVES:
            curve_points = own[name]
            if curve_points is not None:
                self._stage_trip_curve(getattr(staged, name), curve_points, level_point)
        staged.write()
        self._adopt_curve(model, index + 1)
        if ena is not None:
            self._update_enable(model.Ena, ena, label)
        del self._trip_baseline[model_id]

    @staticmethod
    def _read_trip_settings(
        model: Any, level_point: str
    ) -> tuple[Any, dict[str, list[tuple[float, float]] | None]]:
        """Return the model's ``Ena`` and the points of each curve in force (curve 1).

        A curve the device does not implement (its ``ActPt`` reads as not
        implemented) is None.
        """
        active = model.Crv[0]
        curves: dict[str, list[tuple[float, float]] | None] = {}
        for name in _TRIP_CURVES:
            group = getattr(active, name)
            count = group.ActPt.value
            if count is None:
                curves[name] = None
                continue
            n = count if isinstance(count, int) and count > 0 else 0
            curves[name] = [
                (getattr(point, level_point).cvalue, point.Tms.cvalue) for point in group.Pt[:n]
            ]
        return model.Ena.value, curves

    @staticmethod
    def _stage_trip_curve(group: Any, points: list[tuple[float, float]], level_point: str) -> None:
        """Set one curve of the staged curve set to ``points``; written with the set."""
        group.ActPt.value = len(points)
        for i, (level, seconds) in enumerate(points):
            getattr(group.Pt[i], level_point).cvalue = level
            group.Pt[i].Tms.cvalue = seconds

    def _wmax_scale(self) -> float:
        """Return the factor from a percent of the device's own WMax to one of WMax now.

        opModMaxLimW is a percent of setMaxW (IEEE 2030.5-2023, opModMaxLimW),
        and setMaxW is what the device reported before this connector mirrored an
        inject limit onto WMax. WMaxLimPct is a percent of the WMax register, so
        while the mirror is in force a percent from the head-end is multiplied by
        this factor. Without it a 60% limit under a 4000 W mirror of a 5000 W
        WMax would hold 2400 W instead of 3000 W, and the result would depend on
        which control arrived first.

        1.0 when nothing is mirrored, or when either value is unusable.
        """
        if self._wmax_plan is not None:
            planned, plan_baseline = self._wmax_plan
            return plan_baseline / planned if planned else 1.0
        baseline = self._wmax_baseline
        if not baseline:
            return 1.0
        current = self._get_model(702).WMax.cvalue
        if not current:
            return 1.0
        return float(baseline) / float(current)

    def _compute_merged_inject_pct(self, any_scale: float = 1.0) -> tuple[bool, float | None]:
        """Collapse the active inject-direction p-limit slots into the
        single value that goes onto WMaxLimPct.

        ``any_scale`` re-expresses the ``"any"`` percent, which is of the
        device's own WMax, as a percent of the WMax register (see
        ``_wmax_scale``). The result is held to 100%: the cap is then the WMax
        register itself, which is as restrictive as the mirrored inject limit.

        ``opModMaxLimW`` ("any"), ``opModMaxLimWInject`` ("inj") and CSIP-AUS
        ``opModGenLimW`` ("gen") are independent constraints on the same
        physical quantity. When several are active we honour the *most
        restrictive* (the operator can't loosen one limit by sending a higher
        value via another field; CSIP-AUS requires the same of opModGenLimW
        against opModMaxLimW). When no slot is active, the inject-direction
        cap is disabled and WMaxLimPctEna gets driven low.

        ``"inj"`` only participates on the fallback route: opModMaxLimWInject
        normally writes model 702 WDisChaRteMax and leaves this slot empty. The
        merge stays because both slots can still be populated at once on a
        device that does not implement that register.
        """
        candidates: list[float] = []
        for slot in _P_LIM_PCT_CONTROLS:
            enabled, value = self._p_lim_slots[slot]
            if enabled and value is not None:
                candidates.append(min(value * any_scale, _PCT_MAX) if slot == "any" else value)
        if not candidates:
            return (False, None)
        return (True, min(candidates))

    def _apply_inject_pct_slot(self, slot: str, enabled: bool, pct: float | None) -> None:
        """Store an inject-direction p-limit slot and (re)write WMaxLimPct.

        ``slot`` is ``"any"`` (opModMaxLimW), ``"inj"`` (opModMaxLimWInject on
        the WDisChaRteMax-unavailable fallback route) or ``"gen"``
        (opModGenLimW). Each expresses a percent of WMax;
        ``_compute_merged_inject_pct`` collapses the active ones to the
        most-restrictive value that goes onto the single SunSpec WMaxLimPct
        register. When no inject-direction slot is active the enable bit is
        driven low.
        """
        previous = self._p_lim_slots[slot]
        self._p_lim_slots[slot] = (enabled, pct)
        try:
            self._write_merged_inject_pct(slot)
        except Exception:
            # Record only what the device accepted, so a later rewrite of this
            # register (after the connector moves WMax) never replays a limit
            # that was refused.
            self._p_lim_slots[slot] = previous
            raise

    def _write_merged_inject_pct(self, slot: str) -> None:
        """Write the merged value of the inject-direction slots to WMaxLimPct."""
        model = self._get_model(704)
        merged_enabled, merged_value = self._compute_merged_inject_pct(self._wmax_scale())
        # Checked before the enable: raising it over a register this device does
        # not implement asserts a limit nothing is holding. A teardown still
        # runs -- driving an enable low is safe whether or not the setpoint
        # beside it exists, and refusing to lower one would be worse.
        if merged_enabled:
            missing = _unimplemented_points(model, ("WMaxLimPct",))
            if missing:
                # Named for the control that was dispatched, not for the
                # register they share: "inj" arrives here having been rerouted
                # off model 702, and reporting it as opModMaxLimW would both
                # misidentify it and let one control's report suppress the
                # other's, since they would share a dedup key.
                self._control_unsupported(
                    _P_LIM_PCT_CONTROLS[slot],
                    f"this device does not implement {', '.join(missing)} (model 704)",
                )
        self._update_enable(
            model.WMaxLimPctEna,
            1 if merged_enabled else 0,
            "Limit Maximum Active Power",
        )

        if not merged_enabled:
            return

        # ``merged_value`` is guaranteed non-None when ``merged_enabled``
        # is True (the merge helper only flips the bool when at least
        # one populated slot contributed a value).
        assert merged_value is not None
        model.WMaxLimPct.cvalue = merged_value
        model.write()

    def _update_p_lim_sync(self, params: dict[str, Any]) -> None:
        """Apply opModMaxLimW (the ``"any"`` slot).

        opModMaxLimW is PerCentControlType -- ``p_lim_w`` is already a percent
        of the device's own WMax (setMaxW) and goes onto WMaxLimPct, scaled
        when an inject limit has moved WMax (see ``_wmax_scale``). The watts-typed
        opModMaxLimWInject / opModMaxLimWAbsorb controls are handled by
        ``_update_p_lim_w_sync``.
        """
        enabled = params.get("p_lim_mode_enable", 0) == 1
        pct = params.get("p_lim_w")
        # Only an enabled control carries a meaningful percent; a teardown's
        # stale or absent value must not turn into a rejection. ``None`` on an
        # enabled control stays permitted -- the merge helper drops an
        # unpopulated slot, which is the existing "enabled but no value"
        # behaviour shared with the inject path.
        if enabled and pct is not None:
            pct = _require_percent(pct, "opModMaxLimW")
        self._apply_inject_pct_slot("any", enabled, pct)

    def _update_gen_lim_sync(self, params: dict[str, Any]) -> None:
        """Apply CSIP-AUS opModGenLimW (the ``"gen"`` slot).

        A watts limit on the DER's own generation. CSIP-AUS v1.1a Annex B (the
        note under opModLoadLimW) has a pure generator interpret it "in the same
        manner as opModMaxLimW" and, where both are present, use "the most
        restrictive value", so it is converted to a percent of WMax and merged
        into 704 WMaxLimPct beside it.

        A clear for a limit that is not set writes nothing: the comms-loss clear
        sends one for every mode, and the register may belong to opModMaxLimW.
        An enabled payload without a value is not a clear either, and changes
        nothing, since treating it as one would lift the limit in force.
        """
        enabled = params.get("gen_lim_mode_enable", 0) == 1
        watts = params.get("gen_lim_w")

        if enabled and watts is None:
            logger.warning("opModGenLimW enabled but carried no value; nothing to apply")
            return

        if not enabled:
            if self._p_lim_slots["gen"] != (False, None) or self._gen_lim_unconfirmed:
                self._apply_gen_lim_slot(None, None)
            self._gen_lim_watts = None
            return

        value = _require_watts(watts, "opModGenLimW")
        pct = self._watts_as_pct_of_wmax(value, "opModGenLimW")
        if pct is None:
            self._control_unsupported(
                "opModGenLimW",
                "neither model 702 WMax nor WMaxRtg is available to convert the "
                "watts to the percent model 704 WMaxLimPct takes",
            )
        self._apply_gen_lim_slot(value, pct)

    def _apply_gen_lim_slot(self, watts: float | None, pct: float | None) -> None:
        """Write the ``"gen"`` slot, and record the limit only once the device has it.

        ``_apply_inject_pct_slot`` stores a slot before it checks the register
        and writes. A generation limit left recorded after a decline or a failed
        write would later be put on the device by ``_refresh_wmax_relative_limits``,
        through an unrelated inject limit, after the server was told it was not
        applied. The previous slot is restored rather than cleared, so an update
        that fails leaves the earlier limit recorded: that is what the device
        still holds.
        """
        previous = self._p_lim_slots["gen"]
        try:
            self._apply_inject_pct_slot("gen", watts is not None, pct)
        except Exception:
            self._p_lim_slots["gen"] = previous
            self._gen_lim_unconfirmed = True
            raise
        self._gen_lim_unconfirmed = False
        self._gen_lim_watts = watts

    def _refresh_wmax_relative_limits(self) -> None:
        """Write again the limits whose percent depends on WMax, after WMax moved.

        Called after the connector itself moves WMax. An opModGenLimW is held in
        watts and converted against the current WMax; left alone, one set while
        an inject limit had WMax lowered would allow more than its watts once WMax
        is restored. An opModMaxLimW is held as the head-end's percent and scaled
        against the mirror when written (see ``_wmax_scale``), so it is written
        again for the same reason. Either write carries the merged value.
        """
        if self._gen_lim_watts is not None:
            pct = self._watts_as_pct_of_wmax(self._gen_lim_watts, "opModGenLimW")
            if pct is not None:
                self._apply_gen_lim_slot(self._gen_lim_watts, pct)
                return
        enabled, pct = self._p_lim_slots["any"]
        if enabled and pct is not None:
            self._apply_inject_pct_slot("any", enabled, pct)

    def _update_load_lim_sync(self, params: dict[str, Any]) -> None:
        """Apply CSIP-AUS opModLoadLimW, the maximum charge rate.

        CSIP-AUS v1.1a Annex B defines it as "a constraint on the maximum
        allowable charge rate, in Watts", which is model 702 WChaRteMax. That is
        where opModMaxLimWAbsorb lands too. The two share the register through
        ``_set_charge_limit``, the lower applying: the same principle the annex
        states for a device limit read alongside opModMaxLimW, and the only
        sound way to hold two caps on one register.

        A device that does not declare charge-rate limiting declines the
        control: model 704 has no charge-direction limit to fall back on, unlike
        the generation side. Clearing hands the register to opModMaxLimWAbsorb
        if it is still active, and otherwise sets it back to the device's own
        value -- see ``_set_charge_limit``.
        """
        enabled = params.get("load_lim_mode_enable", 0) == 1
        watts = params.get("load_lim_w")

        if enabled and watts is None:
            logger.warning("opModLoadLimW enabled but carried no value; nothing to apply")
            return

        if not enabled:
            self._set_charge_limit("load", None)
            return

        value = _require_watts(watts, "opModLoadLimW")
        model_702 = self._get_model(702)
        if not _rate_setting_is_supported(model_702, "abs", model_702.WChaRteMax):
            self._control_unsupported(
                "opModLoadLimW",
                "this device declares no charge-rate limiting: model 702 WChaRteMax "
                "is unimplemented or its WChaRteMaxRtg rating is zero",
            )
        self._set_charge_limit("load", value, model_702)

    def _set_charge_limit(
        self, slot: str, watts: float | None, model_702: Any | None = None
    ) -> None:
        """Record one charge-direction limit and write WChaRteMax to match.

        WChaRteMax is a setting with no enable bit, so a limit cannot be switched
        off, only replaced. While any limit is active the register holds the
        lowest of them, which keeps each control from loosening another.

        With no limit active the register is set back to the device's own
        value, captured before the first limit. WChaRteMax is the SunSpec
        form of setMaxChargeRateW, a DERSettings value the installer sets
        (IEEE 2030.5-2023 10.10.4.4.3), and CSIP 4.4.2 returns a DER with no
        control in force to the setting the interconnection specifies, not
        to its nameplate. A clear is not skipped: a DefaultDERControl that does
        not carry a charge limit is a default with none, and an ended event's
        value must not stay in force -- a 0 W limit would leave a battery
        unable to charge.

        A clear with no limit of this process in force writes nothing. Every
        event end clears every mode, including modes the event never set, and
        writing the rating then would raise a device the installer set below
        nameplate. Nothing is persisted across a restart, so a limit left on the
        device by a restart during an event stays until a later limit on this
        setting clears, and a restarted process that applies the event again
        captures the event's own limit as the device's value. The one exception
        is a register at 0 W with nothing captured: that is an ended 0 W limit,
        which would leave a battery unable to charge, so the clear writes
        WChaRteMaxRtg. A device that does not declare charge-rate limiting is
        never written to.

        The value written is held to WChaRteMaxRtg. A limit above what the
        device can charge at is a valid request that simply does not bind, as
        for the mirrored WMax, while a setting above the rating can be refused
        by the device, or not fit the uint16 register at all. The record keeps
        the watts each control asked for, so the two are compared as sent.

        The limit is recorded only once the write goes through. A failed write
        leaves the earlier value on the device, so the earlier record stands.
        """
        previous = self._charge_limits[slot]
        previous_baseline = self._charge_baseline
        previous_cleared_to = self._charge_cleared_to
        none_before = all(w is None for w in self._charge_limits.values())
        self._charge_limits[slot] = watts
        active = [w for w in self._charge_limits.values() if w is not None]
        try:
            if model_702 is None:
                model_702 = self._get_model(702)
            if not _rate_setting_is_supported(model_702, "abs", model_702.WChaRteMax):
                return
            if none_before and not active and not _zero_left_by_a_restart(
                model_702.WChaRteMax, self._charge_baseline
            ):
                # No limit of this process is in force, so the register holds
                # the device's own value already: leave it as it is.
                return
            if none_before and active:
                self._charge_baseline = self._own_charge_rate(model_702, idle=True)
            rating = model_702.WChaRteMaxRtg.cvalue
            if active:
                target = min(min(active), rating)
            elif self._charge_baseline is not None:
                target = min(self._charge_baseline, rating)
            else:
                target = rating
            # Unreachable while the rating is a uint16 at W_SF, as the support
            # test leaves it; kept so an unencodable value is still refused typed.
            _require_uint16_watts(target, model_702.W_SF.value, "charge-rate limit")
            model_702.WChaRteMax.cvalue = target
            model_702.write()
        except Exception:
            # A refused write leaves the device as it was, so the limits and the
            # captured setting stay as they were too.
            self._charge_limits[slot] = previous
            self._charge_baseline = previous_baseline
            self._charge_cleared_to = previous_cleared_to
            raise
        if not active:
            self._charge_cleared_to = target

    def _own_charge_rate(self, model_702: Any, *, idle: bool) -> float | None:
        """Return the device's own WChaRteMax, the base of opModMaxLimPctWAbsorb.

        The value captured before the first charge limit, kept after the last
        one clears. While no limit is in force (``idle``), a register that no
        longer holds the value the clear wrote was set by someone else, so its
        current value is the device's own. With nothing captured, the current
        value is.
        """
        current = _finite(model_702.WChaRteMax.cvalue)
        if self._charge_baseline is None:
            return current
        if idle and current != self._charge_cleared_to:
            return current
        return self._charge_baseline

    def _update_p_lim_w_sync(self, params: dict[str, Any], slot: str) -> None:
        """Apply opModMaxLimWInject (``"inj"``) / opModMaxLimWAbsorb (``"abs"``).

        Both are UnsignedActivePowerControlType -- an absolute active-power limit
        in *watts* (``p_lim_watts``), not a percent -- so each maps straight onto
        the matching model 702 rate setting: generation (``"inj"``) onto
        ``WDisChaRteMax``, absorption (``"abs"``) onto ``WChaRteMax``.

        Inject additionally mirrors its value onto ``WMax`` -- see
        ``_mirror_inject_onto_wmax`` for why.

        Neither rate setting carries an IEEE 1547 standards tag in model 702, so
        a device need not implement either; ``_apply_p_lim_w_without_register``
        handles that case.

        These are settings registers with no enable bit. Clearing the absorb
        limit goes through ``_set_charge_limit``, which shares ``WChaRteMax``
        with CSIP-AUS opModLoadLimW and sets it back to the device's own value
        when the last charge limit clears. Clearing the inject limit does the
        same for ``WDisChaRteMax``, see ``_clear_discharge_limit``.
        """
        if slot not in _P_LIM_W_CONTROLS:
            msg = f"_update_p_lim_w_sync expects 'inj' or 'abs', got {slot!r}"
            raise ValueError(msg)

        control, point_name = _P_LIM_W_CONTROLS[slot]
        enabled = params.get("p_lim_mode_enable", 0) == 1
        watts = params.get("p_lim_watts")

        if enabled and watts is None:
            logger.warning("%s enabled but carried no value; nothing to apply", control)

        if not enabled or watts is None:
            # The absorb limit is cleared through _set_charge_limit below. The
            # inject side takes back the discharge-rate limit, the mirrored WMax,
            # and an inject cap the fallback route installed on 704 WMaxLimPct,
            # none of which may outlive the event that imposed it.
            if slot == "inj":
                self._p_lim_w_settings[slot] = None
                self._clear_discharge_limit()
                self._restore_mirrored_wmax()
                # Guarded: only the fallback route populates this slot. On the
                # direct route model 704 belongs to opModMaxLimW alone, and
                # re-entering the merge would rewrite that control's register
                # for a teardown that has nothing to do with it.
                if self._p_lim_slots["inj"] != (False, None):
                    self._apply_inject_pct_slot("inj", enabled, None)
            elif not enabled:
                self._set_charge_limit("abs", None)
            return

        # Validated before the route is chosen: the fallback divides this value
        # into a percent, where a negative would silently clamp to full
        # curtailment and a non-number would raise something untyped.
        value = _require_watts(watts, control)

        model_702 = self._get_model(702)
        point = getattr(model_702, point_name)
        if not _rate_setting_is_supported(model_702, slot, point):
            self._apply_p_lim_w_without_register(slot, value, model_702)
            return

        if slot == "abs":
            self._set_charge_limit("abs", value, model_702)
            return

        _require_uint16_watts(value, model_702.W_SF.value, control)
        if self._discharge_baseline is None:
            self._discharge_baseline = _finite(point.cvalue)
        self._rewrite_ahead_of_planned_mirror(model_702, value)
        point.cvalue = value
        self._mirror_inject_onto_wmax(model_702, value)
        model_702.write()
        self._p_lim_w_settings[slot] = value
        self._refresh_wmax_relative_limits()

    def _rewrite_ahead_of_planned_mirror(self, model_702: Any, watts: float) -> None:
        """Write the percent limits for the WMax a mirror of ``watts`` will set, if higher.

        See ``_rewrite_ahead_of_wmax_increase``. Runs before the model 702 point
        values are assigned, since reading the model discards unsent values.
        """
        wmax_point = model_702.WMax
        if wmax_point.value is None:  # the mirror will not run
            return
        current = wmax_point.cvalue
        wmax_rtg = model_702.WMaxRtg.cvalue
        planned = min(watts, wmax_rtg) if wmax_rtg else watts
        baseline = self._wmax_baseline if self._wmax_baseline is not None else current
        self._rewrite_ahead_of_wmax_increase(current, planned, baseline)

    def _rewrite_ahead_of_wmax_increase(
        self, current: float | None, planned: float, baseline: float | None
    ) -> None:
        """Write the percent limits for ``planned`` WMax before WMax is raised to it.

        WMaxLimPct is a percent of the WMax register. Raising WMax first would
        loosen an active percent limit until the percent is rewritten, for good
        if that rewrite fails. Writing the percent for the higher WMax first is
        the stricter order: until WMax moves, the same percent of the lower WMax
        holds a lower cap. A decrease needs no such step, since the lower WMax
        already holds a stricter cap until the percent is rewritten afterwards.
        """
        if not current or not baseline or planned <= current:
            return
        self._wmax_plan = (planned, baseline)
        try:
            self._refresh_wmax_relative_limits()
        finally:
            self._wmax_plan = None

    def _clear_discharge_limit(self) -> None:
        """Set WDisChaRteMax back to the device's own value when the inject limit clears.

        WDisChaRteMax is a setting with no enable bit, so a limit cannot be
        switched off, only replaced. It is the SunSpec form of
        setMaxDischargeRateW, a DERSettings value the installer sets (IEEE
        2030.5-2023 10.10.4.4.3), and CSIP 4.4.2 returns a DER with no control
        in force to the setting the interconnection specifies, so the clear
        writes back the value captured before the first limit, not the
        nameplate. A DefaultDERControl that does not carry opModMaxLimWInject
        is a default with no discharge-rate limit, so an ended event's value
        must not stay in force.

        With nothing captured, no inject limit of this process is in force and
        the clear writes nothing, so an event end that clears a mode the event
        never set does not raise the device to its rating. A limit left on the
        device by a restart during an event stays until a later inject limit
        clears, except a register at 0 W, an ended 0 W limit that would stop
        the device discharging, which the clear sets to WDisChaRteMaxRtg. A
        device that does not declare discharge-rate limiting is never written
        to. The captured value is kept until a clear goes through, so a failed
        write is repeated by the next clear.
        """
        model_702 = self._get_model(702)
        if not _rate_setting_is_supported(model_702, "inj", model_702.WDisChaRteMax):
            return
        own = self._discharge_baseline
        if own is None and not _zero_left_by_a_restart(model_702.WDisChaRteMax, None):
            # No inject limit of this process is in force, so the register holds
            # the device's own value already: leave it as it is.
            return
        rating = model_702.WDisChaRteMaxRtg.cvalue
        target = min(own, rating) if own is not None else rating
        # Unreachable while the rating is a uint16 at W_SF, as the support test
        # leaves it; kept so an unencodable value is still refused typed.
        _require_uint16_watts(target, model_702.W_SF.value, "discharge-rate limit")
        model_702.WDisChaRteMax.cvalue = target
        model_702.write()
        self._discharge_baseline = None

    def _mirror_inject_onto_wmax(self, model_702: Any, watts: float) -> None:
        """Write an inject limit to WMax as well as WDisChaRteMax.

        Some PV systems do not implement the charge / discharge rate points at
        all and honour only WMax, so an inject limit that went solely to
        WDisChaRteMax would not be enforced on them. Writing both to the same
        value costs one register in the same transaction and covers both kinds
        of device; where both are honoured the two agree, so the extra write is
        inert.

        WMax is itself optional -- no mandatory flag and no IEEE 1547 standards
        tag in model 702, exactly like the two rate settings -- so a device may
        implement WDisChaRteMax and not WMax. Writing it unguarded would hand
        such a device a register it never advertised: at best ignored while the
        head-end is told the limit was applied, at worst rejected, which fails
        the whole model write and takes WDisChaRteMax down with it. That is the
        same failure the WMaxRtg clamp below exists to prevent.

        Clamped to the nameplate rating when it is known. A limit above WMaxRtg
        is a valid request -- it simply does not bind -- but a WMax *above*
        nameplate is meaningless.

        While the mirror is in force a percent opModMaxLimW is still a percent of
        the device's own WMax: ``_wmax_scale`` re-expresses it against the
        mirrored value, so the two controls cap independently and the lower
        watts win, in either order of arrival.

        The device's own WMax is captured on the *first* mirror write and put
        back by ``_restore_mirrored_wmax`` when the control clears, so a second
        inject update within one event records what the device had rather than
        what the first update wrote. The capture is in memory, so a connector
        restart mid-event forfeits the restore; the alternative is a register
        read on every teardown to guess at a baseline, which is worse.
        """
        wmax_point = model_702.WMax
        if wmax_point.value is None:  # register not implemented by this device
            return

        if self._wmax_baseline is None:
            self._wmax_baseline = wmax_point.cvalue

        wmax_rtg = model_702.WMaxRtg.cvalue
        target = min(watts, wmax_rtg) if wmax_rtg else watts
        wmax_point.cvalue = target

    def _restore_mirrored_wmax(self) -> None:
        """Put WMax back where the device had it before an inject limit lowered it.

        WDisChaRteMax and WChaRteMax return to their ratings, through
        ``_clear_discharge_limit`` and ``_set_charge_limit``. WMax is different in
        kind. No head-end control writes it; the connector lowered
        it on its own initiative to cover devices that honour only WMax, so the
        connector owes the restore -- the same reasoning that has the fallback
        route drive WMaxLimPctEna low on teardown rather than leave a lever it
        raised itself.

        Leaving it lowered would also size a later opModMaxLimW to an event that
        has ended, since WMax is the base WMaxLimPct is a percent of.

        A no-op when nothing was mirrored, which covers both a device that does
        not implement WMax and the fallback route, where the mirror never runs.
        """
        if self._wmax_baseline is None:
            return

        model_702 = self._get_model(702)
        self._rewrite_ahead_of_wmax_increase(
            model_702.WMax.cvalue, self._wmax_baseline, self._wmax_baseline
        )
        model_702.WMax.cvalue = self._wmax_baseline
        model_702.write()
        # The baseline is the retry marker: dropped only once the active
        # percent limits have been re-expressed against the restored WMax, so a
        # failed 704 write leaves the restore pending for the next clear.
        self._refresh_wmax_relative_limits()
        self._wmax_baseline = None

    def _watts_as_pct_of_wmax(self, watts: float, control: str) -> float | None:
        """Express ``watts`` as a percent of the device's max active power.

        ``None`` when no base is available, in which case the caller declines
        the control. WMax is the settable maximum; a device that does not
        implement it falls back to the nameplate WMaxRtg, which the
        scan-readiness check guarantees. That is an approximation -- it treats
        nameplate as the effective maximum -- and it holds precisely when there
        is no settable WMax to be lower than it.
        """
        model_702 = self._get_model(702)
        wmax = self._wmax_plan[0] if self._wmax_plan is not None else model_702.WMax.cvalue
        if not wmax:  # None or 0
            wmax = model_702.WMaxRtg.cvalue
            if wmax:
                logger.info(
                    "model 702 WMax unavailable; using WMaxRtg (%s W) as the percent "
                    "base for %s",
                    wmax,
                    control,
                )
        if not wmax:
            logger.warning(
                "%s received (%s W) but neither model 702 WMax nor WMaxRtg is "
                "available; cannot convert to a percent",
                control,
                watts,
            )
            return None
        pct = watts / wmax * 100
        # Bounded on magnitude, not just above. opModTargetW is signed -- WSet
        # is an int32 and WSetPct an int16, and the translator passes an
        # ActivePower value through unchanged -- so a negative target is an
        # ordinary input here, and a percent of WMax below -100 is no more
        # holdable than one above 100. Clamping only the positive end let a
        # -160% reach the register silently.
        if abs(pct) > 100:
            logger.warning(
                "%s %s W exceeds device WMax %s W in magnitude; clamping to %d%%",
                control,
                watts,
                wmax,
                100 if pct > 0 else -100,
            )
            pct = 100.0 if pct > 0 else -100.0
        return pct

    def _control_unsupported(self, control: str, detail: str) -> NoReturn:
        """Decline a control this device cannot accept, and say so upstream.

        Raises rather than returns. Suppressing the write alone would leave the
        dispatch completing normally, so the head-end would still be told the
        control is in force -- the symptom this guard exists to remove, with
        only a local log line to show for it.
        ``ModeNotSupportedError`` carries Table 31 ``NOT_SUPPORTED`` (251).

        The deduplication is on the log, not on the raise. An operator needs to
        see the gap once; a head-end re-sending the control every event needs
        the refusal every event, or the second one looks like it succeeded.
        """
        if control not in self._unsupported_reported:
            self._unsupported_reported.add(control)
            logger.warning(
                "%s not applied: %s. No register was changed and no enable "
                "point was raised; the control is reported to the server as "
                "not supported.",
                control,
                detail,
            )
        raise ModeNotSupportedError(f"{control} not applied: {detail}")

    def _apply_p_lim_w_without_register(
        self, slot: str, watts: float, model_702: Any
    ) -> None:
        """Apply a watts-typed limit on a device that cannot take the rate setting.

        Reached when the device does not implement the setting, and also when it
        implements it but declares no capability through the matching nameplate
        rating -- see ``_rate_setting_is_supported``.

        ``"inj"`` falls back to the indirect route: convert the watts to a
        percent of WMax and merge into 704 WMaxLimPct, which a conformant device
        does implement. It is declined when the device has neither WMax nor
        WMaxRtg to take the percent of. ``"abs"`` has nowhere to go -- model 704
        has no absorb-direction active-power limit -- so it is declined. Both
        raise, so the server is told the control is not supported and not that it
        is in force.
        """
        # Nothing reaches model 702 on either branch below.
        if slot == "inj":
            self._p_lim_w_settings[slot] = None

        if slot == "abs":
            self._control_unsupported(
                "opModMaxLimWAbsorb",
                "this device declares no absorb-direction limiting capability "
                "(model 702 WChaRteMax is unimplemented or its WChaRteMaxRtg rating "
                "is zero) and model 704 carries no absorb-direction active-power "
                "limit to fall back on",
            )

        # One conversion for both callers. Keeping a second copy here let the
        # two drift -- this one clamped both ends and the shared helper only the
        # top -- and the lower bound is provably unnecessary on this path
        # (``_require_watts`` refuses a negative before the conversion runs)
        # while being necessary on the signed one. Better to have a single bound
        # to get right than two to keep in step.
        pct = self._watts_as_pct_of_wmax(watts, "opModMaxLimWInject")
        if pct is None:
            self._control_unsupported(
                "opModMaxLimWInject",
                "neither model 702 WMax nor WMaxRtg is available to convert the "
                "watts to the percent model 704 WMaxLimPct takes",
            )
        self._apply_inject_pct_slot("inj", True, pct)

    def _update_pf_sync(self, params: dict[str, Any]) -> None:
        """Apply the frequency droop (IEEE 2030.5 ``opModFreqDroop``) on model 711.

        The enable point is raised after the control is written and adopted, so
        a failed write leaves the function as it was.
        """
        model = self._get_model(711)

        if params.get("pf_mode_enable") != 1:
            self._update_enable(model.Ena, 0, "Frequency Droop")
            return

        ctl = model.Ctl[1]
        pmin = self._droop_pmin_percent(params.get("pf_pmin_w"), ctl)
        # Fractional engineering values (e.g. KOf=0.05 = 5%/Hz droop) must
        # not be int()-cast -- pysunspec2's cvalue setter applies the scale
        # factor and rounds to the wire-type raw int itself.
        ctl.RspTms.cvalue = params.get("pf_olrt", 0)
        ctl.DbOf.cvalue = params.get("pf_dbof", 0)
        ctl.DbUf.cvalue = params.get("pf_dbuf", 0)
        ctl.KOf.cvalue = params.get("pf_kof", 0)
        ctl.KUf.cvalue = params.get("pf_kuf", 0)
        if pmin is not None:
            ctl.PMin.cvalue = pmin
        ctl.write()
        self._adopt_control(model)
        self._update_enable(model.Ena, 1, "Frequency Droop")

    def _droop_pmin_percent(self, watts: object, ctl: Any) -> int | None:
        """Return the model 711 ``PMin`` percent for a droop ``pMin`` in watts.

        IEEE 2030.5 gives ``pMin`` as an ActivePower in watts; model 711 ``PMin``
        is an int16 percent of the DER active power rating, so the watts are
        divided by model 702 ``WMaxRtg``. The percent is rounded to a whole
        number, as the register has no scale factor.

        ``None`` when the control carries no ``pMin``. A device without the
        ``PMin`` register, or without a rating to take the percent of, declines
        the control rather than apply it without the floor the server asked for.
        A ``pMin`` beyond the rating either way is refused: the register holds
        -100 to 100, and a clamped floor would not be the one requested.
        """
        if watts is None:
            return None
        value = _as_number(watts, "opModFreqDroop", "pMin")
        if _unimplemented_points(ctl, ("PMin",)):
            self._control_unsupported(
                "opModFreqDroop", "this device does not implement PMin (model 711)"
            )
        rating = self._get_model(702).WMaxRtg.cvalue
        if not rating:
            self._control_unsupported(
                "opModFreqDroop",
                "model 702 WMaxRtg is not available to convert pMin to the percent "
                "model 711 PMin takes",
            )
        percent = value / rating * 100
        if abs(percent) > 100:
            raise ConnectorValueError(
                f"opModFreqDroop pMin {value:g} W is {percent:.1f}% of the {rating:g} W "
                f"rating; model 711 PMin holds -100 to 100. Refusing to write."
            )
        return round(percent)

    def _update_const_q_sync(self, params: dict[str, Any]) -> None:
        model = self._get_model(704)

        if not params.get("const_q_mode_enable"):
            if self._withdraw_setpoint("var", "opModFixedVar"):
                return
            self._update_enable(model.VarSetEna, 0, "Constant Reactive Power")
            return

        # opModFixedVar.value is a percent of a reference base; the percent
        # passes through to VarSetPct unchanged and the *base* is conveyed by
        # VarSetMod. Only the var-relevant DERUnitRefTypes have a SunSpec
        # equivalent. Reject an unmapped refType rather than silently applying
        # the percent against the wrong base, so a misconfigured server is
        # surfaced instead of quietly delivering the wrong vars.
        #   IEEE DERUnitRefType: 1=%setMaxW, 2=%setMaxVar, 3=%statVarAvail,
        #     8=%setMaxVA
        #   SunSpec 704 VarSetMod (model_704.json): 0=W_MAX_PCT,
        #     1=VAR_MAX_PCT, 2=VAR_AVAIL_PCT, 3=VA_MAX_PCT
        # Model 704 describes W_MAX_PCT as a percent of maximum active power and
        # does not say whether that is WMax or WMaxRtg; the device decides.
        ieee_to_sunspec_var_mod = {1: 0, 2: 1, 3: 2, 8: 3}
        ieee_ref = params.get("ref_type")
        var_set_mod = ieee_to_sunspec_var_mod.get(ieee_ref) if isinstance(ieee_ref, int) else None
        if var_set_mod is None:
            self._control_unsupported(
                "opModFixedVar",
                f"DERUnitRefType {ieee_ref!r} has no model 704 VarSetMod "
                f"(expected 1=%setMaxW, 2=%setMaxVar, 3=%statVarAvail or 8=%setMaxVA)",
            )
        # IEEE 2030.5-2023, DERUnitRefType: for %setMaxW, a negative value is a
        # percent of %setMaxChargeRateW. Model 704 has no mode with that base,
        # so a negative setpoint would be applied against the wrong one.
        if ieee_ref == 1 and params.get("const_q_pct", 0) < 0:
            self._control_unsupported(
                "opModFixedVar",
                "a negative %setMaxW setpoint is a percent of setMaxChargeRateW, "
                "which no model 704 VarSetMod expresses",
            )

        missing = _unimplemented_points(model, ("VarSetPct", "VarSetMod", "VarSetPri"))
        if missing:
            self._control_unsupported(
                "opModFixedVar",
                f"this device does not implement {', '.join(missing)} (model 704)",
            )

        self._update_enable(model.VarSetEna, 1, "Constant Reactive Power")
        # VarSetPct is a scaled percent (model 704). Set the engineering cvalue
        # and let pysunspec2 apply the scale factor / round, rather than
        # stripping precision before the cvalue setter.
        model.VarSetPct.cvalue = params.get("const_q_pct", 0)
        model.VarSetMod.value = var_set_mod
        model.VarSetPri.value = 1  # Reactive power priority
        model.write()
        self._hold_setpoint("var", "opModFixedVar", self._update_const_q_sync, params)

    def _update_fixed_w_sync(self, params: dict[str, Any]) -> None:
        model = self._get_model(704)
        if params.get("WSetEna") != 1 and self._withdraw_setpoint("w", "opModFixedW"):
            return
        if params.get("WSetEna") == 1:
            missing = _unimplemented_points(model, ("WSetMod", "WSetPct"))
            if missing:
                self._control_unsupported(
                    "opModFixedW",
                    f"this device does not implement {', '.join(missing)} (model 704)",
                )

        self._update_enable(model.WSetEna, params.get("WSetEna", 0), "Fixed Active Power")

        if params.get("WSetEna") != 1:
            return

        # ``WSetMod`` is an enum16. Per SunSpec model 704 its symbols are
        # ``W_MAX_PCT=0`` (WSet expressed as a percent of WMax, via WSetPct)
        # and ``WATTS=1`` (absolute watts, via WSet). opModFixedW is a percent
        # of setMaxW, so the translator selects W_MAX_PCT (0) and we write the
        # percent to WSetPct. Use ``.value`` (the raw setter) for the enum,
        # matching the other enum writes in this file (DeptRef.value, etc.).
        model.WSetMod.value = params.get("WSetMod", 0)
        # ``WSet`` is already a percent of WMax (e.g. 50.0 == 50%), matching
        # the convention the translator emits for every percent control
        # (p_lim, const_q). Write it straight to WSetPct.cvalue -- the earlier
        # ``* 100`` drove a 50% setpoint to 5000% on the wire.
        model.WSetPct.cvalue = params.get("WSet", 0)
        model.write()
        self._hold_setpoint("w", "opModFixedW", self._update_fixed_w_sync, params)

    def _update_target_w_sync(
        self, params: dict[str, Any], control: str = "opModTargetW"
    ) -> None:
        """Apply opModTargetW -- absolute active-power setpoint in watts.

        The translator (``connectors.modes.translate_target_w``) emits
        ``{"mode_enable": 1, "watts": <scaled>}`` after applying
        ``value * 10**multiplier`` from the IEEE 2030.5 ``ActivePower``
        struct.

        Targets SunSpec model 704 in the absolute-watts mode:
          ``WSetEna``  -> enable / disable the setpoint
          ``WSetMod``  = 1 (WATTS; vs 0 = W_MAX_PCT used by ``opModFixedW``)
          ``WSet``     -> the absolute watts value

        Without this override the base no-op in ``Connector``
        (``connectors.base``) silently drops the control, so
        ``DefaultDERControl``s carrying only ``opModTargetW`` never
        touch the device. See ``_update_fixed_w_sync`` above for the
        sibling percent-mode handler.
        """
        model = self._get_model(704)
        enable = params.get("mode_enable", 0)
        watts = params.get("watts")

        # ``mode_enable=1`` with ``watts`` missing is a malformed
        # payload -- ``translate_target_w`` only builds the tuple when
        # the ``ActivePower`` struct's ``.value`` is present. Skip the
        # entire update (including the enable point) so we never land
        # in a state where ``WSetEna=1`` sits on top of a stale ``WSet``
        # from a prior setpoint -- the inverter would then treat the
        # old value as live. The log surfaces the upstream translation
        # bug for operator follow-up.
        if enable == 1 and watts is None:
            logger.warning(
                "_update_target_w_sync: mode_enable=1 but watts missing; "
                "skipping update to avoid leaking stale WSet behind an "
                "enabled WSetEna"
            )
            return

        # Which form of the setpoint this device implements decides the route,
        # and it is settled before the enable: raising WSetEna over a register
        # the device does not implement leaves an enable standing on nothing,
        # which is the state the missing-watts branch above already refuses to
        # create.
        route: str | None = None
        pct: float | None = None
        if enable == 1:
            if not _unimplemented_points(model, ("WSetMod", "WSet")):
                route = "watts"
            elif not _unimplemented_points(model, ("WSetMod", "WSetPct")):
                # Absolute watts expressed as a percent of WMax. Less direct,
                # but a device implementing only the percent form can still hold
                # the setpoint, and declining outright would give up a control
                # this device can actually honour.
                #
                # Converted here rather than after the enable: the conversion
                # can fail on a device with no usable percent base -- WMaxRtg of
                # zero clears the readiness check, which only rejects None -- and
                # discovering that later would leave WSetEna raised over a
                # WSetPct that was never written.
                #
                # Narrowing only: the malformed-payload branch above returns
                # when an enabled control carries no watts.
                assert watts is not None
                pct = self._watts_as_pct_of_wmax(watts, control)
                if pct is None:
                    self._control_unsupported(
                        control,
                        "neither model 702 WMax nor WMaxRtg is available to convert the "
                        "watts to the percent model 704 WSetPct takes",
                    )
                route = "percent"
            else:
                missing = _unimplemented_points(model, ("WSetMod", "WSet", "WSetPct"))
                self._control_unsupported(
                    control,
                    f"this device implements neither WSet nor WSetPct "
                    f"({', '.join(missing)} unimplemented, model 704)",
                )

        if enable != 1:
            if self._withdraw_setpoint("w", control):
                return
            self._update_enable(model.WSetEna, enable, "Target Active Power")
            return

        # The setpoint is written before the enable is raised, so the device
        # never runs the previous setpoint under a fresh enable, and a refused
        # write leaves the function as it was.
        if route == "watts":
            # WSetMod is the same enum16 as in fixed_w above. WATTS selects
            # the absolute-value branch (WSet); writing to WSetPct in this
            # mode would have no effect on the inverter setpoint.
            assert watts is not None  # settled by the malformed-payload branch
            _require_register_fit(
                watts, model.WSet_SF.value, _I32_MIN, _I32_MAX, control, "WSet"
            )
            model.WSetMod.value = 1
            model.WSet.cvalue = watts
        else:
            assert pct is not None  # settled above
            model.WSetMod.value = 0  # W_MAX_PCT
            model.WSetPct.cvalue = pct
        model.write()
        self._update_enable(model.WSetEna, 1, "Target Active Power")
        self._hold_setpoint("w", control, lambda: self._update_target_w_sync(params, control))

    def _update_target_var_sync(
        self, params: dict[str, Any], control: str = "opModTargetVar"
    ) -> None:
        """Apply opModTargetVar, an absolute reactive power setpoint in var.

        IEEE 2030.5-2023 types it as a ReactivePower, positive when the DER
        delivers vars (over-excited), which is the sign model 704 ``VarSet``
        takes. Written in the VARS mode of ``VarSetMod`` with reactive power
        priority, as opModFixedVar is. The setpoint is written before the enable
        is raised, so a refused write leaves the function as it was.

        Model 704 has one reactive power setpoint, which opModFixedVar also uses:
        withdrawing either control lowers ``VarSetEna``.
        """
        if params.get("mode_enable") != 1:
            if self._withdraw_setpoint("var", control) or not self._has_model(704):
                return
            model = self._get_model(704)
            if model.VarSetEna.value is not None:
                self._update_enable(model.VarSetEna, 0, "Set Reactive Power")
            return
        model = self._model_or_decline(704, control)

        vars_ = _as_number(params.get("vars"), control, "var")
        missing = _unimplemented_points(model, ("VarSetEna", "VarSetMod", "VarSet"))
        if missing:
            self._control_unsupported(
                control,
                f"this device does not implement {', '.join(missing)} (model 704)",
            )
        _require_register_fit(vars_, model.VarSet_SF.value, _I32_MIN, _I32_MAX, control, "var")
        model.VarSetMod.value = _VAR_SET_MOD_VARS
        model.VarSet.cvalue = vars_
        if model.VarSetPri.value is not None:
            model.VarSetPri.value = 1  # Reactive power priority
        model.write()
        self._update_enable(model.VarSetEna, 1, "Set Reactive Power")
        self._hold_setpoint("var", control, lambda: self._update_target_var_sync(params, control))

    def _has_model(self, mid: int) -> bool:
        """Return whether the scan found SunSpec model ``mid`` on the device."""
        return bool(self._target.models.get(mid))

    def _model_or_decline(self, mid: int, control: str) -> Any:
        """Return model ``mid`` read from the device, or decline ``control`` without it.

        A device without the model cannot take the control, which is a decline
        (status 251) for that mode only, not a connection error that would stop
        the other modes of the same control. A failed read of a model the
        device has is still a connection error.
        """
        if not self._has_model(mid):
            self._control_unsupported(control, f"this device has no model {mid}")
        return self._get_model(mid)

    def _hold_setpoint(
        self, kind: str, control: str, write: Callable[..., None], params: Any = None
    ) -> None:
        """Record that ``control`` holds the model 704 setpoint ``kind`` ("w" or "var").

        ``write`` puts the control's setpoint back: called with ``params`` when
        given, else with no arguments. The latest applied control is last.
        """
        owners = self._setpoint_owners[kind]
        owners.pop(control, None)
        if params is None:
            owners[control] = write
        else:
            held = dict(params)
            owners[control] = lambda: write(held)

    def _withdraw_setpoint(self, kind: str, control: str) -> bool:
        """Withdraw ``control`` from a model 704 setpoint; return True if another holds it.

        Model 704 has one active and one reactive power setpoint, each shared by
        three controls (opModFixedW, opModTargetW and opModDeltaW; opModFixedVar,
        opModTargetVar and opModDeltaVar). When another control still holds the
        setpoint, as when an event ends over a default control the processor has
        just applied, that control's setpoint is written again and the enable is
        left raised. The caller lowers the enable only when this returns False.

        The record is built as controls are applied, in memory. After a restart
        or a handover it holds only what this process applied, so a control still
        in force that was not applied again is not known here.
        """
        owners = self._setpoint_owners[kind]
        owners.pop(control, None)
        if not owners:
            return False
        write = next(reversed(owners.values()))
        write()
        return True

    def _update_delta_sync(self, params: dict[str, Any], kind: str) -> None:
        """Apply opModDeltaW (``kind`` "w") or opModDeltaVar (``kind`` "var").

        IEEE 2030.5-2023 defines each as a change in active (reactive) power
        "relative to the current active (reactive) power input or output at the
        time the DERControl begins". So the setpoint is the model 701 ``W``
        (``Var``) reading taken when the control starts, plus the delta, applied
        through the opModTargetW (opModTargetVar) write.

        The starting reading is kept while the control stays in force with the
        same delta, so applying it again does not add the delta a second time;
        a different delta is a new control and starts from a new reading. The
        connector is not told which event a control belongs to, so an event that
        supersedes another with the same delta, without the first being
        withdrawn, keeps the first one's starting reading. The
        ``bidirectional`` attribute (DeltaBidirectionalType) 2, SHALL NOT, keeps
        the setpoint from crossing zero: a delta that would switch the DER from
        absorbing to delivering, or back, stops at zero. 0 (MAY) and 1 (SHALL)
        let it cross.
        """
        control = "opModDeltaW" if kind == "w" else "opModDeltaVar"
        apply = self._update_target_w_sync if kind == "w" else self._update_target_var_sync
        amount = "watts" if kind == "w" else "vars"

        if params.get("mode_enable") != 1:
            if self._has_model(704):
                apply({"mode_enable": 0}, control)
            # Forgotten only once the withdrawal went through, so a failed one
            # retried does not start from a new reading.
            self._delta_baseline.pop(control, None)
            return

        delta = _as_number(params.get("delta"), control, "delta")
        self._model_or_decline(704, control)
        held = self._delta_baseline.get(control)
        if held is not None and held[0] == delta:
            baseline = held[1]
        else:
            model_701 = self._model_or_decline(701, control)
            reading = _finite(model_701.W.cvalue if kind == "w" else model_701.Var.cvalue)
            if reading is None:
                self._control_unsupported(
                    control,
                    f"model 701 {'W' if kind == 'w' else 'Var'} gave no reading to apply "
                    f"the change to",
                )
            baseline = reading

        target = baseline + delta
        if params.get("bidirectional") == _DELTA_SHALL_NOT_CROSS and baseline * target < 0:
            target = 0.0
        # Recorded before the write: a write that reached the device but failed
        # its readback must not have the delta added again on a retry.
        self._delta_baseline[control] = (delta, baseline)
        apply({"mode_enable": 1, amount: target}, control)

    def _update_p_lim_pct_abs_sync(self, params: dict[str, Any]) -> None:
        """Apply opModMaxLimPctWAbsorb, an absorb limit as a percent of setMaxChargeRateW.

        Converted to watts and recorded as a charge-direction limit on model 702
        ``WChaRteMax``, beside opModMaxLimWAbsorb and CSIP-AUS opModLoadLimW; the
        lowest applies (see ``_set_charge_limit``). setMaxChargeRateW is the
        device's ``WChaRteMax``, so the percent is of the value it had before the
        first charge limit in force, held to ``WChaRteMaxRtg``.
        """
        control = "opModMaxLimPctWAbsorb"
        if params.get("mode_enable") != 1:
            self._set_charge_limit("abs_pct", None)
            return

        pct = _require_percent(params.get("pct"), control)
        model_702 = self._get_model(702)
        if not _rate_setting_is_supported(model_702, "abs", model_702.WChaRteMax):
            self._control_unsupported(
                control,
                "this device declares no charge-rate limiting: model 702 WChaRteMax "
                "is unimplemented or its WChaRteMaxRtg rating is zero",
            )
        rating = model_702.WChaRteMaxRtg.cvalue
        idle = all(w is None for w in self._charge_limits.values())
        own = self._own_charge_rate(model_702, idle=idle)
        base = min(own, rating) if own is not None else rating
        self._set_charge_limit("abs_pct", pct / 100 * base, model_702)

    def _update_setting_limit_sync(self, params: dict[str, Any]) -> None:
        """Apply one of the IEEE 2030.5-2023 reactive or apparent power limits.

        Each lowers a model 702 setting (``_SETTING_LIMIT_POINT``):
        opModMaxLimVarInject and opModMaxLimPctVarInject ``VarMaxInj``,
        opModMaxLimVarAbsorb and opModMaxLimPctVarAbsorb ``VarMaxAbs``,
        opModMaxLimPctVAInject ``VAMax`` and opModMaxLimPctVAAbsorb
        ``VAChaRteMax``. ``params`` carries ``element``, ``mode_enable``, and
        either ``amount`` (var) or ``pct`` with the ``ref_type`` its base comes
        from.

        A percent is converted with the device's own setting as the base:
        %setMaxVA is ``VAMax``, %setMaxChargeRateVA ``VAChaRteMax``, %setMaxVar
        ``VarMaxInj`` and %setMaxW ``WMax``, each as the device had it before a
        limit lowered it. %statVarAvail changes with the DER's output, and a
        setting holds a fixed value, so a percent of it is declined.
        """
        control = params["element"]
        point = _SETTING_LIMIT_POINT[control]
        if params.get("mode_enable") != 1:
            self._set_setting_limit(point, control, None)
            return

        model_702 = self._get_model(702)
        if not _setting_is_supported(model_702, point):
            self._control_unsupported(
                control,
                f"this device declares no {point} limiting: model 702 {point} is "
                f"unimplemented or its {_LIMIT_SETTINGS[point][0]} rating is zero",
            )
        if params.get("pct") is not None:
            pct = _require_percent(params["pct"], control)
            base = self._setting_limit_base(model_702, control, point, params.get("ref_type"))
            amount = pct / 100 * base
        else:
            amount = _as_number(params.get("amount"), control, "var")
            if amount < 0:
                raise ConnectorValueError(
                    f"{control} {amount} var is negative; IEEE 2030.5 types it as an "
                    f"UnsignedReactivePower. Refusing to write."
                )
        self._set_setting_limit(point, control, amount, model_702)

    def _setting_limit_base(
        self, model_702: Any, control: str, point: str, ref_type: object
    ) -> float:
        """Return the value a percent limit is a percent of, or decline the control."""
        if point == "VAMax":  # opModMaxLimPctVAInject: %setMaxVA
            base_point = "VAMax"
        elif point == "VAChaRteMax":  # opModMaxLimPctVAAbsorb: %setMaxChargeRateVA
            base_point = "VAChaRteMax"
        else:
            var_base = _PCT_VAR_BASE.get(ref_type) if isinstance(ref_type, int) else None
            if var_base is None:
                self._control_unsupported(
                    control,
                    f"DERUnitRefType {ref_type!r} has no fixed model 702 base "
                    f"(expected 1=%setMaxW, 2=%setMaxVar or 8=%setMaxVA; %statVarAvail "
                    f"changes with the DER's output)",
                )
            base_point = var_base
        base = self._own_setting(model_702, base_point)
        if base is None:
            self._control_unsupported(
                control,
                f"model 702 gives no {base_point} setting or rating to take the percent of",
            )
        return base

    def _own_setting(self, model_702: Any, point: str) -> float | None:
        """Return the device's own value of a model 702 setting, before any limit here.

        The value captured before this connector first lowered it, else the
        setting as read, else its rating. Never more than the rating: a setting
        above its rating is not a capacity the device has, and a device can
        refuse a write above it.
        """
        rating_name = "WMaxRtg" if point == "WMax" else _LIMIT_SETTINGS[point][0]
        rating = _positive(getattr(model_702, rating_name))
        if point == "WMax" and self._wmax_baseline is not None:
            own: float | None = self._wmax_baseline
        elif point in self._setting_baseline:
            own = self._setting_baseline[point]
        else:
            # Zero is a setting the installation can choose, so it is kept.
            setting = getattr(model_702, point)
            own = _finite(setting.cvalue) if setting.value is not None else None
        if own is None:
            return rating
        return min(own, rating) if rating is not None else own

    def _set_setting_limit(
        self, point: str, control: str, amount: float | None, model_702: Any | None = None
    ) -> None:
        """Record one limit on a model 702 setting and write the setting to match.

        While any limit on the setting is in force it holds the lowest of them,
        and never more than the device's own value, so no limit loosens another
        or the device's own setting. When the last one clears, the device's own
        value is written back.

        The device's own value is captured just before the first write and kept
        in memory, held to the setting's rating (see ``_own_setting``). After a
        restart while a limit is in force it is gone, so the clear leaves the
        setting as it is rather than guess a value. Writing the
        rating instead, as the active-power rate settings do, could raise a var
        or VA setting above what the installation set it to.

        The record changes only once the write goes through, so a refused write
        leaves the earlier one standing.
        """
        limits = self._setting_limits.setdefault(point, {})
        previous = dict(limits)
        if amount is None:
            limits.pop(control, None)
        else:
            limits[control] = amount
        try:
            if not limits:
                if point not in self._setting_baseline:
                    return
                if model_702 is None:
                    model_702 = self._get_model(702)
                own = self._own_setting(model_702, point)
                if own is not None:
                    self._write_setting(model_702, point, own, control)
                del self._setting_baseline[point]
                return
            if model_702 is None:
                model_702 = self._get_model(702)
            captured = point not in self._setting_baseline
            own = self._own_setting(model_702, point)
            if own is None:
                self._control_unsupported(
                    control, f"model 702 gives no {point} setting or rating to limit"
                )
            target = min(min(limits.values()), own)
            self._write_setting(model_702, point, target, control)
            if captured:
                self._setting_baseline[point] = own
        except Exception:
            self._setting_limits[point] = previous
            raise

    @staticmethod
    def _write_setting(model_702: Any, point: str, value: float, control: str) -> None:
        """Write ``value`` to a model 702 var or VA setting, refusing one that will not fit."""
        _rating, scale_name = _LIMIT_SETTINGS[point]
        scale = getattr(model_702, scale_name).value or 0
        _require_register_fit(value, scale, _U16_MIN, _U16_MAX, control, point)
        getattr(model_702, point).cvalue = value
        model_702.write()

    def _update_const_pf_sync(self, params: dict[str, Any]) -> None:
        """Apply or withdraw each fixed power factor, injection and absorption on their own.

        A side whose ``mode`` is set is validated, enabled and written; a side
        whose ``mode`` is 0 has its enable lowered, so a withdrawn power factor
        stops applying.
        """
        model = self._get_model(704)
        sides = (
            ("inj", "PFWInjEna", "PFWInj", "opModFixedPFInjectW", "Power factor (inject)"),
            ("abs", "PFWAbsEna", "PFWAbs", "opModFixedPFAbsorbW", "Power factor (absorb)"),
        )
        for key, enable, group, control, label in sides:
            side = params.get(key) or {}
            if side.get("mode"):
                # Validate before _update_enable: an out-of-range displacement
                # must not leave the enable raised over a setpoint never written.
                pf = _require_power_factor(side["pf"], control)
                # IEEE 2030.5 excitation is true when the DER absorbs reactive
                # power (under-excited). Model 704 Ext is 0 over-excited and 1
                # under-excited. Over-excited exports reactive power whichever
                # way active power flows, so both sides map the flag the same way.
                exc = 1 if side.get("excitation") else 0
                missing = _unimplemented_points(model, (f"{group}.Ext", f"{group}.PF"))
                if missing:
                    self._control_unsupported(
                        control,
                        f"this device does not implement {', '.join(missing)} (model 704)",
                    )
                self._update_enable(getattr(model, enable), 1, label)
                block = getattr(model, group)
                block.Ext.cvalue = exc
                block.PF.cvalue = pf
                model.write()
            elif not _unimplemented_points(model, (enable,)):
                self._update_enable(getattr(model, enable), 0, label)

    def _update_connect_sync(self, params: dict[str, Any]) -> None:
        """Permit or cease service through model 703 ``ES``.

        ``connected`` False writes ``ES`` 0, so the DER ceases to energize and
        does not return to service; True writes 1 and permits service again.
        """
        if not self._target.models.get(703):
            self._control_unsupported(
                "opModConnect", "this device does not implement model 703 (enter service)"
            )
        model = self._get_model(703)
        self._update_enable(model.ES, 1 if params.get("connected", True) else 0, "Enter service")

    # ------------------------------------------------------------------
    # Async public interface
    # ------------------------------------------------------------------

    @property
    def endpoint_id(self) -> str:
        """Address of the device this connector talks to.

        ``host:port`` for TCP, ``rtu:<line>#<unit_id>`` for serial, where
        several devices share a line. Exposed so telemetry can name the device
        it read from or wrote to without reaching into private state.
        """
        return self._endpoint_id

    async def _run_io(self, func: Callable[..., _T], *args: Any) -> _T:
        """Run a blocking device operation on a worker thread and return its result.

        A serial device's operation waits for the port's link between its
        exchanges, for as long as the other devices on the port take. Run in
        the default executor, those waits would hold its threads, which
        ``asyncio.to_thread`` callers and aiohttp's resolver also need, and a
        busy trunk would delay them. Each serial device therefore runs on a
        thread of its own; the per-device lock keeps it to one operation at a
        time. A TCP device takes no link and uses the default executor.
        """
        if self._executor is None:
            return await asyncio.to_thread(func, *args)
        context = contextvars.copy_context()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor, functools.partial(context.run, func, *args)
        )

    def _get_lock(self) -> asyncio.Lock:
        """Return an asyncio.Lock bound to the *currently* running loop.

        Lazily allocate on first call and rebind if the running loop has
        changed since the last allocation -- see the construction-time
        comment for why this matters.
        """
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    async def fetch_monitoring(self) -> dict[str, Any]:
        async with self._get_lock():
            return await self._run_io(self._fetch_monitoring_sync)

    async def fetch_nameplate(self) -> dict[str, Any]:
        async with self._get_lock():
            return await self._run_io(self._fetch_nameplate_sync)

    async def fetch_status(self) -> dict[str, Any]:
        async with self._get_lock():
            return await self._run_io(self._fetch_status_sync)

    async def fetch_configuration(self) -> dict[str, Any]:
        async with self._get_lock():
            return await self._run_io(self._fetch_configuration_sync)

    async def update_qv(self, params: dict[str, Any]) -> ConnectorPayload:
        async with self._get_lock():
            await self._run_io(self._update_qv_sync, params)
        return None

    async def update_pv(self, params: dict[str, Any]) -> ConnectorPayload:
        async with self._get_lock():
            await self._run_io(self._update_pv_sync, params)
        return None

    async def update_qp(self, params: dict[str, Any]) -> ConnectorPayload:
        async with self._get_lock():
            await self._run_io(self._update_qp_sync, params)
        return None

    async def update_trip(self, params: dict[str, Any]) -> ConnectorPayload:
        async with self._get_lock():
            await self._run_io(self._update_trip_sync, params)
        return None

    async def update_p_lim(self, params: dict[str, Any]) -> ConnectorPayload:
        async with self._get_lock():
            await self._run_io(self._update_p_lim_sync, params)
        return None

    async def update_p_lim_inj(self, params: dict[str, Any]) -> ConnectorPayload:
        async with self._get_lock():
            await self._run_io(self._update_p_lim_w_sync, params, "inj")
        return None

    async def update_p_lim_abs(self, params: dict[str, Any]) -> ConnectorPayload:
        async with self._get_lock():
            await self._run_io(self._update_p_lim_w_sync, params, "abs")
        return None

    async def update_gen_lim(self, params: dict[str, Any]) -> ConnectorPayload:
        async with self._get_lock():
            await self._run_io(self._update_gen_lim_sync, params)
        return None

    async def update_load_lim(self, params: dict[str, Any]) -> ConnectorPayload:
        async with self._get_lock():
            await self._run_io(self._update_load_lim_sync, params)
        return None

    async def update_pf(self, params: dict[str, Any]) -> ConnectorPayload:
        async with self._get_lock():
            await self._run_io(self._update_pf_sync, params)
        return None

    async def update_const_q(self, params: dict[str, Any]) -> ConnectorPayload:
        async with self._get_lock():
            await self._run_io(self._update_const_q_sync, params)
        return None

    async def update_fixed_w(self, params: dict[str, Any]) -> ConnectorPayload:
        async with self._get_lock():
            await self._run_io(self._update_fixed_w_sync, params)
        return None

    async def update_target_w(self, params: dict[str, Any]) -> ConnectorPayload:
        async with self._get_lock():
            await self._run_io(self._update_target_w_sync, params)
        return None

    async def update_target_var(self, params: dict[str, Any]) -> ConnectorPayload:
        async with self._get_lock():
            await self._run_io(self._update_target_var_sync, params)
        return None

    async def update_delta_w(self, params: dict[str, Any]) -> ConnectorPayload:
        async with self._get_lock():
            await self._run_io(self._update_delta_sync, params, "w")
        return None

    async def update_delta_var(self, params: dict[str, Any]) -> ConnectorPayload:
        async with self._get_lock():
            await self._run_io(self._update_delta_sync, params, "var")
        return None

    async def update_p_lim_pct_abs(self, params: dict[str, Any]) -> ConnectorPayload:
        async with self._get_lock():
            await self._run_io(self._update_p_lim_pct_abs_sync, params)
        return None

    async def update_setting_limit(self, params: dict[str, Any]) -> ConnectorPayload:
        async with self._get_lock():
            await self._run_io(self._update_setting_limit_sync, params)
        return None

    async def update_const_pf(self, params: dict[str, Any]) -> ConnectorPayload:
        async with self._get_lock():
            await self._run_io(self._update_const_pf_sync, params)
        return None

    async def update_connect(self, params: dict[str, Any]) -> ConnectorPayload:
        async with self._get_lock():
            await self._run_io(self._update_connect_sync, params)
        return None
