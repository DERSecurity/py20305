"""The SunSpec Modbus connector, on the IEEE 2030.5 connector contract.

:class:`SunSpecConnector` drives a SunSpec device over Modbus TCP, Modbus RTU
or Modbus TCP with TLS through the Modbus core, and converts what it reads and
writes in :mod:`py20305.connectors.sunspec._ieee2030_5`. Nothing SunSpec
leaves this package: monitoring is a list of readings, ratings and settings
use the DERCapability and DERSettings element names, status uses the
DERStatus types, and controls arrive as ``update_<element>`` calls.

A DER is read through models 701 to 705 (and 706, 712 and 713 where the
device has them), and its state of charge through model 713, 802 or 124. Its
ride-through curves are written to models 707 to 710 where it has them, and
its reactive and apparent power limits to the model 702 settings. A
meter is read through models 201 to 204, 211 to 214 or 220; set its ``role``
to ``site_meter`` or ``der_meter``, and ``power_sign`` when the meter's sign of
real power is known.

Needs the ``sunspec`` extra (``pip install py20305[sunspec]``).
"""

from __future__ import annotations

import asyncio
import copy
from typing import Any

from py20305.connectors.base import BaseConnector, ConnectorPayload
from py20305.connectors.modes import ALL_ELEMENTS, implemented_modes2
from py20305.connectors.reading import Reading
from py20305.connectors.sunspec import _ieee2030_5 as convert
from py20305.connectors.sunspec._modbus import SunSpecModbusConnector
from py20305.events.modes_bitmask import MODES2_BIT_OF_ELEMENT
from py20305.telemetry.mup import ReadingProfile

__all__ = ["SunSpecConnector"]


class SunSpecConnector(BaseConnector):
    """A SunSpec Modbus device, presented with the IEEE 2030.5 connector contract.

    Takes the keyword arguments of
    :class:`~py20305.connectors.sunspec.config.SunSpecDeviceConfig`'s
    ``connector_kwargs()``. Construction connects to the device and scans its
    models; a device that refuses the scan raises
    :class:`~py20305.connectors.errors.ConnectorConnectionError`.

    Elements the device has no write for keep the base class's no-op, so the
    dispatcher reports them as unsupported by design.
    """

    connector_name: str = "SunSpecConnector"
    #: It reaches the device over Modbus, so its exchanges say so.
    telemetry_protocol: str = "modbus"
    #: A Modbus unit names one device.
    devices_per_endpoint: str = "one"
    #: The registry passes the client's reading profile; see ``__init__``.
    takes_reading_profile: bool = True

    def __init__(
        self, *, reading_profile: ReadingProfile = ReadingProfile.DEFAULT, **kwargs: Any
    ) -> None:
        """Connect to the device and scan its models.

        ``reading_profile`` is the client's. Under
        ``SIGNED_LOAD_CONVENTION`` the real, reactive and apparent power
        totals and the state of energy carry the wiring's PhaseCode, as that
        profile registers them; under ``DEFAULT`` they are unphased.
        """
        from py20305.diagnostics import report

        self._core = SunSpecModbusConnector(report=report, **kwargs)
        self._controls = convert.Controls()
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None
        self.der_type = int(kwargs.get("der_type", 83))
        self._line_to_line_voltage = kwargs.get("role", "der") == "der"
        self._phased_totals = reading_profile is ReadingProfile.SIGNED_LOAD_CONVENTION
        #: The wiring (``ACType``) the device last stated.
        self._wiring: int | None = None

    @property
    def endpoint_id(self) -> str:
        """Return ``host:port`` for TCP or ``rtu:<line>#<unit_id>`` for serial."""
        return self._core.endpoint_id

    async def fetch_monitoring(self) -> list[Reading]:
        values = await self._core.fetch_monitoring()
        stated = values.get("ACType")
        if isinstance(stated, int) and not isinstance(stated, bool):
            self._wiring = stated
        return convert.readings(
            values,
            line_to_line_voltage=self._line_to_line_voltage,
            phased_totals=self._phased_totals,
            wiring=self._wiring,
        )

    async def fetch_nameplate(self) -> dict[str, Any]:
        values = await self._core.fetch_nameplate()
        # The core read model 702 for the ratings, so the model holds them.
        models = self._core._target.models
        out = convert.nameplate(values, models[702][0] if models.get(702) else None)
        return self._without_missing_trip_curves(out, "modesSupported")

    async def fetch_configuration(self) -> dict[str, Any]:
        out = convert.settings(await self._core.fetch_configuration())
        return self._without_missing_trip_curves(out, "modesEnabled")

    def _without_missing_trip_curves(self, values: dict[str, Any], key: str) -> dict[str, Any]:
        """Clear the bits of ``values[key]`` for controls the device cannot take.

        Model 702 ``CtrlModes`` states a function as a whole. A trip function's
        device can implement its must-trip curve and not its may-trip one, and a
        curve it lacks is declined. The target and delta setpoints need model
        704's absolute ``WSet`` or ``VarSet``, which a device with the fixed
        setpoint function may not implement. The server is not offered those
        controls.
        """
        modes = values.get(key)
        if not isinstance(modes, int):
            return values
        supported = self._core.trip_curves_supported()
        for element, curve in convert.TRIP_CURVE.items():
            if curve not in supported:
                modes &= ~(1 << convert.TRIP_MODE_BIT[element])
        if not self._core.target_w_supported():
            for bit in convert.TARGET_W_MODE_BITS:
                modes &= ~(1 << bit)
        if not self._core.target_var_supported():
            for bit in convert.TARGET_VAR_MODE_BITS:
                modes &= ~(1 << bit)
        values[key] = modes
        return values

    async def fetch_status(self) -> dict[str, Any]:
        status = convert.status(await self._core.fetch_status())
        # The state of charge comes from the last monitoring read, which reads
        # the storage models; IEEE 2030.5 PerCent is hundredths of a percent.
        soc = self._core.last_state_of_charge
        if soc is not None:
            percent, when = soc
            status["stateOfChargeStatus"] = {"dateTime": when, "value": round(percent * 100)}
        return status

    def supported_modes2(self) -> int | None:
        """Return the DERControlType2 bits this device can apply.

        The connector implements every DERControlType2 limit except opModTargetV,
        but a device applies one only where it has the register: the absorb
        limits (bits 4 and 7) need a charge-rate limit, and each var or VA limit
        the model 702 setting it lowers. A device without one is not offered the
        control.
        """
        bits = implemented_modes2(self)
        if not self._core.charge_limit_supported():
            bits &= ~(1 << MODES2_BIT_OF_ELEMENT["opModMaxLimWAbsorb"])
            bits &= ~(1 << MODES2_BIT_OF_ELEMENT["opModMaxLimPctWAbsorb"])
        for bit, point in convert.SETTING_LIMIT_MODE2_BIT.items():
            if not self._core.setting_limit_supported(point):
                bits &= ~(1 << bit)
        return bits

    def _controls_lock(self) -> asyncio.Lock:
        """Return the lock that serializes control writes, bound to the running loop."""
        loop = asyncio.get_running_loop()
        lock = getattr(self, "_lock", None)
        if lock is None or self._lock_loop is not loop:
            lock = asyncio.Lock()
            self._lock = lock
            self._lock_loop = loop
        return lock

    async def _apply(self, element: str, params: dict[str, Any]) -> ConnectorPayload:
        # One write at a time, from merging the element to the write's result:
        # a refused write puts the merged state back, and that must not undo
        # an element another call merged in the meantime.
        async with self._controls_lock():
            before = copy.deepcopy(self._controls)
            method, core_params = self._controls.translate(element, params)
            try:
                await getattr(self._core, method)(core_params)
            except BaseException:
                self._controls = before
                raise
        return None


def _element_method(element: str, method: str) -> Any:
    async def update(self: SunSpecConnector, params: dict[str, Any]) -> ConnectorPayload:
        return await self._apply(element, params)

    update.__name__ = method
    update.__qualname__ = f"SunSpecConnector.{method}"
    update.__doc__ = f"Apply or withdraw {element} on the device."
    return update


for _element in ALL_ELEMENTS:
    if _element.element in convert.CORE_METHOD:
        setattr(
            SunSpecConnector,
            _element.method,
            _element_method(_element.element, _element.method),
        )
del _element
