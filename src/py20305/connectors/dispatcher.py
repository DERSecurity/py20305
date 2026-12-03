"""ConnectorDispatcher: implements ControlDispatcher backed by connectors.

Bridges the event processing system to the connector system.
Translates DERControl Pydantic models into connector method calls via the
modes translation layer.
"""

from __future__ import annotations

import asyncio
import copy
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from py20305._log import get_logger
from py20305.commands import (
    AllowAllCommands,
    CommandGate,
    CommandIntercept,
    CommandNotPermittedError,
    CommandObserver,
    CommandOrigin,
    InterceptedWrite,
    NullCommandObserver,
)
from py20305.connectors.base import BaseConnector, ScheduleNotification
from py20305.connectors.control_errors import DeviceNotConfiguredError, ModeNotSupportedError
from py20305.connectors.device_telemetry import DeviceTelemetryEmitter
from py20305.connectors.errors import ConnectorError
from py20305.connectors.modes import (
    CONTROL_ELEMENTS,
    DISABLED,
    DOE_ELEMENTS,
    ELEMENT_BY_MODE,
    METHOD_BY_ELEMENT,
    translate_controls,
    translate_default_controls,
)
from py20305.connectors.registry import ConnectorConfigRegistry
from py20305.models.sep.sep import (
    DefaultDercontrol,
    Dercontrol1,
    Dercurve1,
)

if TYPE_CHECKING:
    from py20305.history.writes import WriteHistory

logger = get_logger(__name__)


#: The connector inherits ``BaseConnector``'s no-op for this mode, so it has no
#: register for it and never claimed one. Expected, not actionable.
BY_DESIGN = "by_design"

#: No implementation resolves at all. For a plugin-backed connector that means
#: the live offer is missing a mode it should carry. Actionable.
OFFER_MISSING = "offer_missing"

#: The call that withdraws each control element: the ``update_*`` method and
#: ``{"enabled": False}``. A clear sends every entry; the event-end withdrawal
#: sends the entries for the elements an ended event set.
DISABLE_CALLS: tuple[tuple[str, dict[str, Any]], ...] = tuple(
    (element.method, dict(DISABLED)) for element in CONTROL_ELEMENTS + DOE_ELEMENTS
)

#: Device roles that take no controls.
_METER_ROLES = frozenset({"site_meter", "der_meter"})

#: The withdrawal call for each mode the event processor tracks: DERControlBase
#: field names and the CSIP-AUS limit element names. Connect, energize and the
#: two permits are withdrawn like every other mode. With no event and no
#: DefaultDERControl naming a mode, the DER reverts to its own default setting
#: (IEEE 2030.5-2023 §10.10.4.2.1; CSIP §4.4.2), so a device an event
#: disconnected does not stay disconnected after the event ends.
FIELD_DISABLE_CALLS: dict[str, tuple[str, dict[str, Any]]] = {
    mode: (element.method, dict(DISABLED)) for mode, element in ELEMENT_BY_MODE.items()
}


def unused_update_methods(connector_class: type) -> list[str]:
    """Return the ``update_*`` methods a connector class defines that the client never calls.

    The client calls one ``update_<element>`` method per control element
    (``METHOD_BY_ELEMENT``). A class written for an earlier contract may still
    define methods named for its own control vocabulary; they are never called.
    """
    called = set(METHOD_BY_ELEMENT.values())
    known = called | {name for name in dir(BaseConnector) if name.startswith("update_")}
    return sorted(
        name
        for name in dir(connector_class)
        if name.startswith("update_")
        and name not in known
        and callable(getattr(connector_class, name, None))
    )


@dataclass(eq=False)
class _PendingRelay:
    """A schedule relay that has not queued its deliveries yet."""

    #: Set once the relay's connectors are resolved.
    resolved: asyncio.Future[None]
    #: Set once the relay has queued its deliveries, or failed.
    queued: asyncio.Future[None]
    #: The relay groups the relay delivers to, known once ``resolved`` is set.
    groups: set[object] = field(default_factory=set)


class ConnectorDispatcher:
    """Implements ControlDispatcher protocol using the connector system.

    Resolves device_href to a connector via the registry and an LFDI
    resolver callback, then translates control models to connector calls.
    """

    def __init__(
        self,
        registry: ConnectorConfigRegistry,
        lfdi_resolver: Callable[[str], str | None],
        command_observer: CommandObserver | None = None,
        command_gate: CommandGate | None = None,
        telemetry: DeviceTelemetryEmitter | None = None,
        write_history: WriteHistory | None = None,
        command_intercept: CommandIntercept | None = None,
    ) -> None:
        """
        Args:
            registry: Connector registry.
            lfdi_resolver: device_href -> LFDI.
            command_observer: Where applied controls are reported. Injected
                rather than imported: the commanded plane is a host-application
                product concern and this module is client code, so the
                dependency has to point the other way. Omitted, controls apply
                exactly as before and nothing is recorded.
            telemetry: Reports each applied control to the monitoring system.
                Optional and disabled by default.
            write_history: Keeps each write, with the mRIDs that caused it, in
                the operations history. Optional; can also be attached later.
            command_intercept: Offered each permitted write that names a device
                by LFDI, before the connector. A write the intercept takes is
                not applied to the connector. Omitted, every write goes to the
                connector. See :class:`~py20305.commands.CommandIntercept`.
        """
        self._registry = registry
        self._lfdi_resolver = lfdi_resolver
        # `is None`, not `or`: an observer accumulates records, so a
        # collection-backed one is falsy while empty and `or` would silently
        # replace it with the no-op.
        self._gate = AllowAllCommands() if command_gate is None else command_gate
        self._commands = NullCommandObserver() if command_observer is None else command_observer
        self._telemetry = telemetry
        self._write_history = write_history
        self._intercept = command_intercept
        # Devices already reported as having no connector. A server can list a
        # device this process has no connector for, and every control aimed at
        # it reaches the lookup below, so without this the same warning is
        # logged once per control for as long as the device stays listed.
        self._missing_connector_reported: set[str] = set()
        self._checked_connector_classes: set[type] = set()
        #: (relay group, stream) -> the last queued schedule notification
        #: delivery. Each delivery waits for the one before it, so a connector
        #: receives a stream's notifications in the order they were relayed.
        self._relay_tails: dict[tuple[object, str], asyncio.Task[None]] = {}
        #: Relays of each stream that have not queued their deliveries yet, oldest
        #: first. A newer relay queues after each one that shares a relay group.
        self._relays_in_flight: dict[str, list[_PendingRelay]] = {}

    @property
    def telemetry(self) -> DeviceTelemetryEmitter | None:
        """The southbound telemetry emitter, if one was injected.

        The metering cycle reports through the same emitter as the control
        path, so both halves of a device's traffic land on one channel with
        one configuration behind them.
        """
        return self._telemetry

    def attach_write_history(self, history: WriteHistory | None) -> None:
        """Keep every write this dispatcher issues in ``history``, or stop with None."""
        self._write_history = history

    def _keep_write(
        self,
        label: str,
        control: str,
        params: dict[str, Any],
        *,
        outcome: str,
        at: float,
        lfdi: str | None,
        origin: str,
        applied_mrid: bytes | None,
        cause_mrid: bytes | None,
        error: str | None = None,
        error_type: str | None = None,
    ) -> None:
        """Store one write in the history, when one is attached. Never raises."""
        if self._write_history is None:
            return
        try:
            self._write_history.record(
                label,
                control,
                params,
                outcome=outcome,
                at=at,
                lfdi=lfdi,
                origin=origin,
                applied_mrid=applied_mrid,
                cause_mrid=cause_mrid,
                error=error,
                error_type=error_type,
            )
        except Exception:
            logger.debug("Write history failed for %s on %s", control, label, exc_info=True)

    @property
    def registry(self) -> ConnectorConfigRegistry:
        """The registry this dispatcher resolves through.

        Exposed so a caller wiring a second consumer -- the metering cycle,
        which reads the same devices this writes to -- resolves through the
        same registry. Constructing a second one would build a second
        connector per device and open duplicate connections to it.
        """
        return self._registry

    def takes_controls(self, lfdi: str | None) -> bool:
        """Return whether the device takes controls. A meter does not.

        Only a device configured with a meter role is refused. A device the
        registry does not know, a control with no LFDI, and a registry that
        keeps no roles all take controls, as every device did before roles
        existed.
        """
        return lfdi is None or self._role_of(lfdi) not in _METER_ROLES

    def _role_of(self, lfdi: str) -> object:
        # getattr: a registry supplied by an embedding application may keep no roles.
        role_of = getattr(self._registry, "role_of", None)
        return role_of(lfdi) if role_of is not None else "der"

    def _refuse_meter(self, lfdi: str | None) -> None:
        """Raise ``DeviceNotConfiguredError`` for a control addressed to a meter.

        A meter is configured to measure, not to be commanded, so the control
        is not applicable to it as configured: IEEE 2030.5-2023 Table 31 status
        252 (Not Applicable), the code ``DeviceNotConfiguredError`` reports. 251
        (Not Supported) would say the device lacks the function, which is a
        statement about its hardware rather than its configuration.
        """
        if not self.takes_controls(lfdi):
            raise DeviceNotConfiguredError(
                f"{lfdi} is configured as a {self._role_of(lfdi or '')}, which takes no controls"
            )

    def _skips_meter(self, lfdi: str | None, action: str) -> bool:
        """Return True, and log it, when a write that needs no response targets a meter."""
        if self.takes_controls(lfdi):
            return False
        logger.debug("Skipped %s for %s: a meter takes no controls", action, lfdi)
        return True

    async def _resolve_connector(self, device_href: str) -> BaseConnector | None:
        """Resolve a device_href to a connector instance.

        Async because first-touch construction of a real Modbus connector
        runs scan + readiness retries that block whichever thread does the
        work; offload to a worker via ``aresolve``.
        """
        from py20305.diagnostics import report

        lfdi = self._lfdi_resolver(device_href)
        if lfdi is None:
            report(
                "warnings",
                f"No LFDI found for device href {device_href}",
                source="dispatcher",
                dedup_key=f"unresolved_href:{device_href}",
                details={"device_href": device_href},
            )
            return None

        return await self._resolve_connector_by_lfdi(lfdi)

    async def supported_modes2(self, lfdi: str) -> int | None:
        """Return the DERControlType2 bits the device with ``lfdi`` can apply.

        None when the device has no connector, or its connector has not been
        constructed yet. Nothing is reported for a missing connector, since a
        response may be posted for a device the client does not drive.

        This runs on the response path, so it never constructs a connector:
        construction can connect to and scan the device with retries, and the
        acknowledgment and the activation timer wait on the response.
        """
        from py20305.connectors.modes import modes_supported2
        from py20305.connectors.registry import LazyConnectorProxy

        proxy = self._registry.get_connector(lfdi)
        if proxy is None:
            return None
        connector = proxy.constructed() if isinstance(proxy, LazyConnectorProxy) else None
        if connector is None:
            return None
        try:
            return modes_supported2(connector)
        except Exception:
            logger.debug("Could not read the supported modes for %s", lfdi[:8], exc_info=True)
            return None

    async def _resolve_connector_by_lfdi(self, lfdi: str) -> BaseConnector | None:
        """Resolve a device LFDI directly to a connector instance.

        Used by multi-device dispatch where the processor
        has already expanded a server-side EndDevice href into a list of
        local sub-device LFDIs and we skip the href→LFDI step.
        """
        from py20305.diagnostics import report, resolve

        dedup_key = f"no_connector:{lfdi}"
        proxy = self._registry.get_connector(lfdi)
        if proxy is not None:
            if lfdi in self._missing_connector_reported:
                # The device has a connector now: clear the standing warning,
                # and report again if it ever loses the connector.
                self._missing_connector_reported.discard(lfdi)
                resolve(dedup_key)
            connector: BaseConnector = await proxy.aresolve()
            self._warn_unused_update_methods(connector)
            return connector

        if lfdi in self._missing_connector_reported:
            logger.debug("No connector found for LFDI %s (already reported)", lfdi)
            return None
        self._missing_connector_reported.add(lfdi)
        report(
            "warnings",
            f"No connector found for LFDI {lfdi}; controls for this device are not applied",
            source="dispatcher",
            dedup_key=dedup_key,
            details={"lfdi": lfdi},
        )
        return None

    def _warn_unused_update_methods(self, connector: BaseConnector) -> None:
        """Warn once per connector class about ``update_*`` methods the client never calls."""
        connector_class = type(connector)
        if connector_class in self._checked_connector_classes:
            return
        self._checked_connector_classes.add(connector_class)
        unused = unused_update_methods(connector_class)
        if unused:
            logger.warning(
                "Connector %s defines %s, which the client no longer calls. Controls reach "
                "a connector through one update_<element> method per control element, "
                "for example update_op_mod_max_lim_w; until the connector defines those, "
                "the controls for the elements it does not define are not applied.",
                connector_class.__name__,
                ", ".join(unused),
            )

    async def apply_control(
        self,
        device_href: str,
        derc: Dercontrol1,
        curves: list[Dercurve1],
        *,
        origin: str = CommandOrigin.IEEE2030_5,
    ) -> None:
        """Apply a DERControl's settings to a device.

        Raises:
            CommandNotPermittedError: the gate refused at least one mode, so the
                device did not receive the control as sent. The event processor
                reports the device as rejected rather than started (IEEE
                2030.5-2023 Table 31). With a gate that answers the same for a
                device and origin throughout, as :class:`CommandGate` requires,
                no mode was written.
            DeviceNotConfiguredError: the device is configured as a meter.
            ModeNotSupportedError: the control translates to at least one mode
                and the connector implements none of them, so nothing was
                applied. A control that applies at least one mode is not
                refused for the modes the connector leaves out. The event
                processor reports the device as rejected with Table 31 status
                251 (252 for a 2018 server) rather than as started.
        """
        self._refuse_meter(self._lfdi_resolver(device_href))
        connector = await self._resolve_connector(device_href)
        await self._apply_control_to_connector(
            connector,
            derc,
            curves,
            lfdi=self._lfdi_resolver(device_href),
            device_href=device_href,
            origin=origin,
        )

    async def apply_control_by_lfdi(
        self,
        lfdi: str,
        derc: Dercontrol1,
        curves: list[Dercurve1],
        *,
        origin: str = CommandOrigin.IEEE2030_5,
    ) -> None:
        """Apply a DERControl directly to a device identified by LFDI.

        Raises:
            CommandNotPermittedError: as for :meth:`apply_control`.
            DeviceNotConfiguredError: the device is configured as a meter.
            ModeNotSupportedError: as for :meth:`apply_control`.
        """
        self._refuse_meter(lfdi)
        connector = await self._resolve_connector_by_lfdi(lfdi)
        await self._apply_control_to_connector(
            connector, derc, curves, lfdi=lfdi, device_href=None, origin=origin
        )

    async def _apply_control_to_connector(
        self,
        connector: BaseConnector | None,
        derc: Dercontrol1,
        curves: list[Dercurve1],
        *,
        lfdi: str | None,
        device_href: str | None,
        origin: str = CommandOrigin.IEEE2030_5,
    ) -> None:
        if connector is None:
            return

        label = lfdi or device_href or "<unknown>"
        # An event's own activation: what was written and what caused it are
        # the same event.
        derc_mrid = derc.m_rid.value
        translations = translate_controls(derc.dercontrol_base, curves)
        logger.debug(
            "Applying control to %s via %s (%d mode(s))",
            label,
            connector.connector_name,
            len(translations),
        )

        refused: list[str] = []
        unimplemented: list[str] = []
        declined: list[ModeNotSupportedError] = []
        for method_name, params in translations:
            method, reason = self.control_support(connector, method_name)
            if method is not None:
                logger.debug("  %s.%s(%s)", connector.connector_name, method_name, params)
                try:
                    applied = await self._apply_one(
                        method,
                        method_name,
                        params,
                        lfdi=lfdi,
                        origin=origin,
                        kind="control",
                        label=label,
                        applied_mrid=derc_mrid,
                        cause_mrid=derc_mrid,
                    )
                except ModeNotSupportedError as exc:
                    # The connector found at run time that the device cannot
                    # take this mode. Skip it like an unimplemented mode so the
                    # control's other modes are still applied.
                    unimplemented.append(method_name)
                    declined.append(exc)
                    continue
                if not applied:
                    refused.append(method_name.removeprefix("update_"))
            elif reason == BY_DESIGN:
                # This connector has no register for the mode and never claimed
                # one. Nothing an operator can do, so it does not belong in a
                # warnings surface -- and a control carrying it alongside modes
                # the connector does implement is normal traffic, not a fault.
                unimplemented.append(method_name)
                logger.debug(
                    "  %s does not implement %s; skipped",
                    connector.connector_name,
                    method_name,
                )
            else:
                unimplemented.append(method_name)
                self._report_unimplemented_mode(
                    connector, lfdi=lfdi, device_href=device_href, method_name=method_name
                )
        # Every mode is offered to the gate first, so each refused write is
        # recorded. The event processor then reports the device as rejected:
        # a status 2 (Active) would tell the server the device runs a control
        # that was never written (IEEE 2030.5-2023 Table 31).
        if refused:
            raise CommandNotPermittedError(
                f"{origin} may not command {label}: another interface holds the "
                f"command role, so {', '.join(refused)} was not applied"
            )
        self._require_an_implemented_mode(connector, label, translations, unimplemented, declined)

    async def _apply_one(
        self,
        method: Callable[[dict[str, Any]], Any],
        method_name: str,
        params: dict[str, Any],
        *,
        lfdi: str | None,
        origin: str,
        label: str,
        kind: str = "control",
        connector: BaseConnector | None = None,
        applied_mrid: bytes | None = None,
        cause_mrid: bytes | None = None,
    ) -> bool:
        """Apply one translated mode and report it to the command observer.

        ``kind`` names the apply path for the command intercept, as
        :class:`~py20305.commands.InterceptedWrite` lists them.

        Returns True when the control reached the connector or the command
        intercept took it, False when the gate refused it. The DERControl and
        named-control callers raise
        ``CommandNotPermittedError`` on a refusal; the default-control and clear
        callers report it and go on.

        Stamped before the call, like an acquisition: the write shadow compares
        this against when a readback *started*, so a command has to be marked at
        the moment it was issued rather than when it completed.

        A failure is recorded and re-raised. Swallowing it here would change the
        dispatcher's contract with the event processor, and a rejected command is
        exactly the thing an audit trail should retain.
        """
        # ``control`` drops the ``update_`` prefix so the recorded name matches
        # the management API's operation vocabulary -- one name per control,
        # whichever interface issued it.
        control = method_name.removeprefix("update_")

        # Authority is checked here because this is the one place every apply
        # path passes through -- a control, a default control, a clear and a
        # named operation. Checking at each caller instead would mean the DDERC
        # reapply and comms-loss routes each needing their own gate, which is
        # exactly how a write path ends up ungated.
        if lfdi:
            if not self._gate.may_command(lfdi, origin):
                self._report_not_commanding(lfdi, control, origin)
                self._keep_write(
                    label,
                    control,
                    params,
                    outcome="refused",
                    at=time.time(),
                    lfdi=lfdi,
                    origin=origin,
                    applied_mrid=applied_mrid,
                    cause_mrid=cause_mrid,
                    error=f"{origin} does not hold the command role for this device",
                    error_type="refused",
                )
                # Recorded as a write that did not happen, so the trail shows the
                # refusal beside the rejection the event processor reports.
                if self._telemetry is not None:
                    self._telemetry.record_write(
                        label,
                        control,
                        params,
                        connector=(
                            connector
                            if connector is not None
                            else getattr(method, "__self__", None)
                        ),
                        lfdi=lfdi,
                        error=f"{origin} does not hold the command role for this device",
                        error_type="refused",
                        origin=origin,
                        applied_mrid=applied_mrid,
                        cause_mrid=cause_mrid,
                    )
                return False
        else:
            # Deliberately ungated: authority is held per device, and there is no
            # device here to hold it over. Denying instead would drop writes for
            # an href that resolves to a connector but not to an LFDI -- a case
            # that predates the gate and is handled below -- so the choice is to
            # let it through and say so rather than to fail closed by accident.
            logger.debug("Ungated %s on %s: no LFDI to resolve authority for", control, label)
        if (
            lfdi
            and self._intercept is not None
            and await self._intercepted(
                self._intercept,
                lfdi,
                control,
                params,
                origin=origin,
                kind=kind,
                label=label,
                applied_mrid=applied_mrid,
                cause_mrid=cause_mrid,
            )
        ):
            return True
        issued_at = time.time()
        # A bound method carries its connector, so the device's address and
        # protocol are reachable without widening every call site. A caller
        # that wraps the method -- the native clear-control path passes a
        # lambda -- has no ``__self__`` to introspect, so it supplies the
        # connector explicitly and that takes precedence.
        if connector is None:
            connector = getattr(method, "__self__", None)
        try:
            await method(params)
        except Exception as exc:
            self._keep_write(
                label,
                control,
                params,
                outcome="failed",
                at=issued_at,
                lfdi=lfdi,
                origin=origin,
                applied_mrid=applied_mrid,
                cause_mrid=cause_mrid,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            if lfdi:
                self._commands.record_command(
                    lfdi, control, params, origin=origin, at=issued_at, error=str(exc)
                )
            # A rejected command is reported too. The northbound side may still
            # believe it succeeded, and that divergence is the point.
            if self._telemetry is not None:
                self._telemetry.record_write(
                    label,
                    control,
                    params,
                    connector=connector,
                    lfdi=lfdi,
                    error=str(exc),
                    error_type=type(exc).__name__,
                    origin=origin,
                    applied_mrid=applied_mrid,
                    cause_mrid=cause_mrid,
                )
            raise
        self._keep_write(
            label,
            control,
            params,
            outcome="applied",
            at=issued_at,
            lfdi=lfdi,
            origin=origin,
            applied_mrid=applied_mrid,
            cause_mrid=cause_mrid,
        )
        if self._telemetry is not None:
            self._telemetry.record_write(
                label,
                control,
                params,
                connector=connector,
                lfdi=lfdi,
                origin=origin,
                applied_mrid=applied_mrid,
                cause_mrid=cause_mrid,
            )
        if lfdi:
            self._commands.record_command(lfdi, control, params, origin=origin, at=issued_at)
        else:
            # No LFDI means no key to file the record under. Rare (an href that
            # resolves to a connector but not to an LFDI) and worth seeing.
            logger.debug("Applied %s to %s with no LFDI; not recorded", control, label)
        return True

    # One keyword per field of the write.
    async def _intercepted(  # pylint: disable=too-many-arguments
        self,
        intercept: CommandIntercept,
        lfdi: str,
        control: str,
        params: dict[str, Any],
        *,
        origin: str,
        kind: str,
        label: str,
        applied_mrid: bytes | None,
        cause_mrid: bytes | None,
    ) -> bool:
        """Offer one permitted write to the command intercept. Return True if it took the write.

        A taken write is kept in the write history as ``intercepted``. The
        command observer and the telemetry emitter receive nothing, because no
        write reached the device. An exception is kept as a failed write and
        re-raised, as a connector failure is.
        """
        write = InterceptedWrite(
            lfdi=lfdi,
            control=control,
            params=copy.deepcopy(params),
            origin=origin,
            kind=kind,
            applied_mrid=applied_mrid,
            cause_mrid=cause_mrid,
        )
        at = time.time()
        try:
            taken = await intercept.intercept(write)
        except Exception as exc:
            self._keep_write(
                label,
                control,
                params,
                outcome="failed",
                at=at,
                lfdi=lfdi,
                origin=origin,
                applied_mrid=applied_mrid,
                cause_mrid=cause_mrid,
                error=str(exc),
                error_type=type(exc).__name__,
            )
            raise
        if not taken:
            return False
        logger.debug("Intercepted %s for %s (%s)", control, label, kind)
        self._keep_write(
            label,
            control,
            params,
            outcome="intercepted",
            at=at,
            lfdi=lfdi,
            origin=origin,
            applied_mrid=applied_mrid,
            cause_mrid=cause_mrid,
        )
        return True

    async def apply_operation(
        self,
        lfdi: str,
        control: str,
        params: dict[str, Any],
        *,
        origin: str,
    ) -> None:
        """Apply one named control to one device by LFDI, and record it.

        The write funnel for callers that already know which control they want,
        rather than a DERControl to be translated -- a Modbus master writing a
        register, for instance. Everything an event-driven write gets applies:
        the command is recorded with its origin, a failure is recorded as
        rejected and re-raised.

        Raises:
            ConnectorError: no connector is registered for ``lfdi``, or the
                connector does not implement this control.
            CommandNotPermittedError: a gate refused this origin authority over
                this device. Raised rather than reported because this caller
                named the control and has somewhere to put the answer -- a
                protocol server owes its own client the distinction between a
                write that failed and one that was not permitted.
            DeviceNotConfiguredError: the device is configured as a meter.
        """
        self._refuse_meter(lfdi)
        connector = await self._resolve_connector_by_lfdi(lfdi)
        if connector is None:
            raise ConnectorError(f"no connector for LFDI {lfdi}")
        method_name = f"update_{control}"
        method, _reason = self.control_support(connector, method_name)
        if method is None:
            raise ConnectorError(f"connector for {lfdi} does not implement {method_name}")
        applied = await self._apply_one(
            method, method_name, params, lfdi=lfdi, origin=origin, kind="operation", label=lfdi
        )
        if not applied:
            raise CommandNotPermittedError(
                f"{origin} may not command {lfdi}: another interface holds the "
                f"command role, so {control!r} was not applied"
            )

    async def apply_default_control(
        self,
        device_href: str,
        dderc: DefaultDercontrol,
        curves: list[Dercurve1],
        *,
        origin: str = CommandOrigin.DDERC_REAPPLY,
        cause_mrid: bytes | None = None,
    ) -> bool:
        """Apply default DER control (DDERC fallback) to a device.

        ``cause_mrid`` names the event whose end brought the default back, for
        the audit trail. ``None`` when no single event caused it. A meter is
        skipped: a default control carries no response to refuse it with.

        Returns False when a command gate refused one of the writes, True
        otherwise.
        """
        if self._skips_meter(self._lfdi_resolver(device_href), "default control"):
            return True
        connector = await self._resolve_connector(device_href)
        return await self._apply_default_control_to_connector(
            connector,
            dderc,
            curves,
            lfdi=self._lfdi_resolver(device_href),
            device_href=device_href,
            origin=origin,
            cause_mrid=cause_mrid,
        )

    async def apply_default_control_by_lfdi(
        self,
        lfdi: str,
        dderc: DefaultDercontrol,
        curves: list[Dercurve1],
        *,
        origin: str = CommandOrigin.DDERC_REAPPLY,
        cause_mrid: bytes | None = None,
    ) -> bool:
        """Apply default DER control directly to a device identified by LFDI.

        A meter is skipped, as in :meth:`apply_default_control`. Returns False
        when a command gate refused one of the writes.
        """
        if self._skips_meter(lfdi, "default control"):
            return True
        connector = await self._resolve_connector_by_lfdi(lfdi)
        return await self._apply_default_control_to_connector(
            connector,
            dderc,
            curves,
            lfdi=lfdi,
            device_href=None,
            origin=origin,
            cause_mrid=cause_mrid,
        )

    async def _apply_default_control_to_connector(
        self,
        connector: BaseConnector | None,
        dderc: DefaultDercontrol,
        curves: list[Dercurve1],
        *,
        lfdi: str | None,
        device_href: str | None,
        origin: str = CommandOrigin.DDERC_REAPPLY,
        cause_mrid: bytes | None = None,
    ) -> bool:
        if connector is None:
            return True

        label = lfdi or device_href or "<unknown>"
        dderc_mrid = dderc.m_rid.value
        accepted = True
        translations = translate_default_controls(dderc, curves)
        logger.debug("Applying DDERC fallback to %s (%d mode(s))", label, len(translations))
        unimplemented: list[str] = []
        declined: list[ModeNotSupportedError] = []
        for method_name, params in translations:
            method, reason = self.control_support(connector, method_name)
            if method is not None:
                try:
                    if not await self._apply_one(
                        method,
                        method_name,
                        params,
                        lfdi=lfdi,
                        origin=origin,
                        kind="default_control",
                        label=label,
                        applied_mrid=dderc_mrid,
                        cause_mrid=cause_mrid,
                    ):
                        accepted = False
                except ModeNotSupportedError as exc:
                    # Same as for a DERControl above.
                    unimplemented.append(method_name)
                    declined.append(exc)
            elif reason == BY_DESIGN:
                # Same reasoning as for a DERControl above.
                unimplemented.append(method_name)
                logger.debug(
                    "  %s does not implement %s; skipped",
                    connector.connector_name,
                    method_name,
                )
            else:
                unimplemented.append(method_name)
                self._report_unimplemented_mode(
                    connector, lfdi=lfdi, device_href=device_href, method_name=method_name
                )
        self._require_an_implemented_mode(connector, label, translations, unimplemented, declined)
        return accepted

    @staticmethod
    def _require_an_implemented_mode(
        connector: BaseConnector,
        label: str,
        translations: list[tuple[str, dict[str, Any]]],
        unimplemented: list[str],
        declined: list[ModeNotSupportedError] | None = None,
    ) -> None:
        """Raise when a control had modes to apply and the connector took none.

        ``unimplemented`` holds the modes the connector does not implement and
        the modes it declined while applying them (``declined`` holds those
        refusals). A declined mode does not stop the control's other modes.

        IEEE 2030.5-2023 §10.10.4.2.1 lets a client "reject or partially act
        upon" a control for its capabilities. Partial action is a control with
        at least one applied mode, and that stays a success. A control that
        applied nothing has not started, and completing normally would have the
        server told it is in force. ``ModeNotSupportedError`` maps to Table 31
        status 251, or 252 for a 2018 server.

        A control that translates to no mode at all is left alone: it names
        nothing the connector could have implemented.
        """
        if translations and len(unimplemented) == len(translations):
            names = ", ".join(name.removeprefix("update_") for name in unimplemented)
            reasons = "".join(f"; {exc}" for exc in declined or ())
            raise ModeNotSupportedError(
                f"{connector.connector_name} for {label} implements none of the modes in "
                f"this control, so nothing was applied: {names}{reasons}"
            )

    async def relay_schedule_notification(
        self,
        lfdis: list[str],
        notification: ScheduleNotification,
    ) -> None:
        """Relay a schedule notification to each connector owning an affected LFDI.

        Resolves each LFDI to its connector (the same ``registry.get_connector``
        path dispatch uses), de-duplicates so a connector that owns several affected
        LFDIs is notified once, and isolates per-connector errors -- a
        throwing/slow connector here must never affect event processing or the
        other connectors.

        De-dup is keyed by ``connector.relay_group`` when present. A connector
        fronting several devices over one connection sets it to that
        connection's name, so N per-LFDI instances collapse to a single
        notification -- which is correct, because the notification already
        carries every affected LFDI. Connectors that don't set it fall back to
        instance identity.

        The de-duped connectors are notified **concurrently** so one slow
        connector can't delay delivery to the others; each call is
        error-isolated. Each connector receives a stream's notifications one at
        a time, in the order they were relayed: a delivery starts only after
        the previous delivery of that stream to the same connector finished.
        Without this, an older notification still in delivery could finish
        after a newer one and leave the connector on stale schedule data.

        The order is taken when the relay starts, before its connectors are
        resolved. Before a relay queues its deliveries, it waits for every older
        relay of the stream to resolve its connectors, which is immediate once a
        connector is resolved, and then for each older relay that shares one of
        its relay groups to queue its own. A slow resolution of an older relay
        therefore cannot let a newer one reach a shared connector first, even
        for a different device. Delivery to other relay groups never waits.
        """
        loop = asyncio.get_running_loop()
        relay = _PendingRelay(resolved=loop.create_future(), queued=loop.create_future())
        in_flight = self._relays_in_flight.setdefault(notification.stream, [])
        earlier = list(in_flight)
        in_flight.append(relay)
        tasks: list[asyncio.Task[None]] = []
        try:
            targets: list[tuple[object, str, BaseConnector]] = []
            try:
                targets = await self._resolve_relay_targets(lfdis, notification)
            finally:
                relay.groups = {group for group, _, _ in targets}
                relay.resolved.set_result(None)
            for other in earlier:
                # asyncio.wait does not raise when the other relay failed.
                await asyncio.wait({other.resolved})
                if other.groups & relay.groups:
                    await asyncio.wait({other.queued})
            tasks = [
                self._queue_notification(group, lfdi, connector, notification)
                for group, lfdi, connector in targets
            ]
        finally:
            relay.queued.set_result(None)
            in_flight.remove(relay)
            if not in_flight:
                del self._relays_in_flight[notification.stream]
        if tasks:
            await asyncio.gather(*tasks)

    async def _resolve_relay_targets(
        self, lfdis: list[str], notification: ScheduleNotification
    ) -> list[tuple[object, str, BaseConnector]]:
        """Return the de-duplicated ``(group, lfdi, connector)`` targets of a relay."""
        from py20305.diagnostics import report

        seen: set[object] = set()
        targets: list[tuple[object, str, BaseConnector]] = []
        for lfdi in lfdis:
            try:
                connector = await self._resolve_connector_by_lfdi(lfdi)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Resolution (e.g. LazyConnectorProxy.aresolve permanent errors)
                # must not abort the whole relay -- isolate and keep going.
                report(
                    "warnings",
                    (
                        f"Resolving connector for {lfdi} failed during schedule relay "
                        f"({notification.stream}/{notification.transition}): {exc}"
                    ),
                    source="dispatcher",
                    dedup_key=f"schedule_notify_resolve:{lfdi}:{notification.stream}",
                    details={"lfdi": lfdi, "stream": notification.stream, "error": str(exc)},
                )
                continue
            if connector is None:
                continue
            group = getattr(connector, "relay_group", None) or id(connector)
            if group in seen:
                continue
            seen.add(group)
            targets.append((group, lfdi, connector))
        return targets

    def _queue_notification(
        self,
        group: object,
        lfdi: str,
        connector: BaseConnector,
        notification: ScheduleNotification,
    ) -> asyncio.Task[None]:
        """Start a delivery that runs after the previous one of its stream to *group*."""
        key = (group, notification.stream)
        previous = self._relay_tails.get(key)
        task = asyncio.create_task(self._notify_after(previous, lfdi, connector, notification))
        self._relay_tails[key] = task

        def _forget(finished: asyncio.Task[None]) -> None:
            if self._relay_tails.get(key) is finished:
                del self._relay_tails[key]

        task.add_done_callback(_forget)
        return task

    async def _notify_after(
        self,
        previous: asyncio.Task[None] | None,
        lfdi: str,
        connector: BaseConnector,
        notification: ScheduleNotification,
    ) -> None:
        """Wait for *previous* to finish, however it ends, then deliver *notification*."""
        if previous is not None:
            # asyncio.wait does not raise when previous failed or was cancelled.
            await asyncio.wait({previous})
        await self._notify_one(lfdi, connector, notification)

    async def _notify_one(
        self,
        lfdi: str,
        connector: BaseConnector,
        notification: ScheduleNotification,
    ) -> None:
        """Relay to a single connector, isolating any error.

        An informational relay must never propagate into event processing or
        affect the other connectors (gather sees no exception).
        """
        from py20305.diagnostics import report

        logger.debug(
            "relay %s/%s mrid=%s -> %s (lfdi=%s, affects=%d)",
            notification.stream,
            notification.transition,
            notification.mrid,
            connector.connector_name,
            lfdi,
            len(notification.affected_lfdis),
        )
        try:
            await connector.on_schedule_notification(notification)
        except asyncio.CancelledError:
            # Shutdown cancels in-flight relay tasks -- a cancellation is not a
            # connector failure; stay quiet and propagate.
            raise
        except Exception as exc:
            report(
                "warnings",
                (
                    f"Connector {connector.connector_name} raised in "
                    f"on_schedule_notification ({notification.stream}/"
                    f"{notification.transition}): {exc}"
                ),
                source="dispatcher",
                dedup_key=f"schedule_notify:{lfdi}:{notification.stream}:{notification.mrid}",
                details={
                    "lfdi": lfdi,
                    "stream": notification.stream,
                    "mrid": notification.mrid,
                    "transition": notification.transition,
                    "error": str(exc),
                },
            )

    @staticmethod
    def _report_not_commanding(lfdi: str, control: str, origin: str) -> None:
        """Surface a write refused because its origin does not command the device.

        Reported rather than raised: a 2030.5 server posting events to a device
        another interface commands is a configuration statement being honored, not a
        fault, and raising would turn every such event into an error the event
        engine has to interpret. Silence is the wrong answer too -- an operator
        seeing a posted control never arrive needs this row to know why.
        """
        from py20305.diagnostics import report

        report(
            "warnings",
            f"{origin} may not command {lfdi[:8]}: another interface holds "
            f"the command role. '{control}' was not applied.",
            source="dispatcher",
            dedup_key=f"not-commanding-{origin}-{lfdi}",
            details={"device": lfdi, "origin": str(origin), "control": control},
        )

    @staticmethod
    def control_support(
        connector: object, method_name: str
    ) -> tuple[Callable[[dict[str, Any]], Any] | None, str | None]:
        """Return ``(bound method, reason)``. ``reason`` is None when implemented.

        ``BaseConnector`` declares every ``update_*`` method as a concrete method that
        return ``None``, so ``getattr`` finds one whether or not the connector
        implements it. Reading that as support makes a connector look like it
        accepted a command it never carried out: the dispatch succeeds, the
        commanded plane records it, and a Modbus master is acknowledged for a
        write that reached no device.

        The two ways a mode can be unsupported need telling apart, because only
        one of them is anybody's mistake:

        ``BY_DESIGN``
            The connector inherits the base no-op, as a connector does for every
            mode its device has no way to carry out -- the base defaults exist
            for exactly that. Expected, and not something an operator can act on.

        ``OFFER_MISSING``
            No implementation resolves at all. For a plugin-backed connector,
            whose modes arrive through ``__getattr__`` from a live offer, that
            means the offer lacks a mode it should carry -- typically a plugin
            built against an older SDK. Actionable, and what the unimplemented
            diagnostic was written for.
        """
        own = getattr(type(connector), method_name, None)
        if own is not None and own is getattr(BaseConnector, method_name, None):
            return None, BY_DESIGN
        bound: Callable[[dict[str, Any]], Any] | None = getattr(connector, method_name, None)
        if bound is None:
            return None, OFFER_MISSING
        return bound, None

    @staticmethod
    def _report_unimplemented_mode(
        connector: BaseConnector,
        *,
        lfdi: str | None,
        device_href: str | None,
        method_name: str,
    ) -> None:
        """Surface a translated mode the connector can't accept.

        When a server-issued DERControl translates to ``method_name`` but the
        resolved connector doesn't expose that method, the control has nowhere
        to go. Dropping it silently is the wrong answer: the operator sees the
        post land at the client and never reach the device, with nothing
        saying why. The usual cause is a connector built against an older
        revision of this package that predates the mode.

        Routed through ``diagnostics.report`` so it surfaces alongside
        ``no_connector`` and ``unresolved_href``. The dedup key is scoped per
        (LFDI-or-href, method), so a device polled repeatedly collapses to one
        entry with ``count`` ticking up rather than flooding the log.
        """
        from py20305.diagnostics import report

        identifier = lfdi or device_href or "<unknown>"
        report(
            "warnings",
            (
                f"Connector {connector.connector_name} for {identifier} "
                f"does not implement {method_name}; control dropped. "
                "A connector supplied outside this package may predate "
                "this mode -- rebuild it against the current version."
            ),
            source="dispatcher",
            dedup_key=f"unimplemented_mode:{identifier}:{method_name}",
            details={
                "lfdi": lfdi,
                "device_href": device_href,
                "method": method_name,
                "connector": connector.connector_name,
            },
        )

    async def clear_control(
        self,
        device_href: str,
        *,
        cause_mrid: bytes | None = None,
    ) -> None:
        """Clear active control from a device by sending disable params.

        Prefers the connector's own ``clear_control`` when it has one. A
        connector talking to a remote device should implement it as a single
        round-trip rather than paying for the per-mode fan-out below; the
        bundled connectors talk to the device directly, so they don't
        override it and take the fan-out.
        """
        logger.debug("Clearing all controls on %s", device_href)
        if self._skips_meter(self._lfdi_resolver(device_href), "clear"):
            return
        connector = await self._resolve_connector(device_href)
        await self._clear_control_on_connector(
            connector,
            lfdi=self._lfdi_resolver(device_href),
            label=device_href,
            cause_mrid=cause_mrid,
        )

    async def clear_control_by_lfdi(
        self,
        lfdi: str,
        *,
        cause_mrid: bytes | None = None,
    ) -> None:
        """Clear active control from a device identified by LFDI.

        The by-LFDI counterpart of ``clear_control`` (the comms-loss
        safe-default when dispatching by LFDI). Skips the href->LFDI
        resolution step.
        """
        logger.debug("Clearing all controls on LFDI %s", lfdi)
        if self._skips_meter(lfdi, "clear"):
            return
        connector = await self._resolve_connector_by_lfdi(lfdi)
        await self._clear_control_on_connector(
            connector, lfdi=lfdi, label=lfdi, cause_mrid=cause_mrid
        )

    async def disable_modes(
        self,
        device_href: str,
        modes: frozenset[str],
        *,
        cause_mrid: bytes | None = None,
    ) -> bool:
        """Disable the named control modes on a device.

        ``modes`` are DERControlBase field names (``op_mod_fixed_w``) or the
        CSIP-AUS limit element names (``opModExpLimW``), as the event processor
        tracks them. Called at event end for the modes the ended event set and
        the DefaultDERControl does not carry. A meter is skipped. Returns False
        when a command gate refused one of the writes.
        """
        if self._skips_meter(self._lfdi_resolver(device_href), "mode disable"):
            return True
        connector = await self._resolve_connector(device_href)
        return await self._disable_modes_on_connector(
            connector,
            modes,
            lfdi=self._lfdi_resolver(device_href),
            label=device_href,
            cause_mrid=cause_mrid,
        )

    async def disable_modes_by_lfdi(
        self,
        lfdi: str,
        modes: frozenset[str],
        *,
        cause_mrid: bytes | None = None,
    ) -> bool:
        """The by-LFDI counterpart of ``disable_modes``."""
        if self._skips_meter(lfdi, "mode disable"):
            return True
        connector = await self._resolve_connector_by_lfdi(lfdi)
        return await self._disable_modes_on_connector(
            connector, modes, lfdi=lfdi, label=lfdi, cause_mrid=cause_mrid
        )

    async def _disable_modes_on_connector(
        self,
        connector: BaseConnector | None,
        modes: frozenset[str],
        *,
        lfdi: str | None,
        label: str,
        cause_mrid: bytes | None,
    ) -> bool:
        if connector is None:
            return True
        accepted = True
        calls: dict[str, dict[str, Any]] = {}
        for mode in sorted(modes):
            entry = FIELD_DISABLE_CALLS.get(mode)
            if entry is not None:
                calls.setdefault(entry[0], entry[1])
        for method_name, params in calls.items():
            method, _reason = self.control_support(connector, method_name)
            if method is None:
                continue
            logger.debug("  %s: %s disabled at event end", label, method_name)
            if not await self._apply_one(
                method,
                method_name,
                params,
                lfdi=lfdi,
                origin=CommandOrigin.EVENT_END,
                # Withdrawing a mode is a clear, whatever caused it.
                kind="clear",
                label=label,
                cause_mrid=cause_mrid,
            ):
                accepted = False
        return accepted

    async def _clear_control_on_connector(
        self,
        connector: BaseConnector | None,
        *,
        lfdi: str | None = None,
        label: str = "",
        cause_mrid: bytes | None = None,
    ) -> None:
        """Disable every active control on a device.

        Both branches route through ``_apply_one`` so a clear is recorded like
        any other write. It reaches the device the same way, and it is the
        comms-loss safe default -- the one control action most worth being able
        to account for after the fact -- so leaving it out of the audit trail
        and the monitoring stream would be the wrong asymmetry.
        """
        if connector is None:
            return

        native_clear = getattr(connector, "clear_control", None)
        if callable(native_clear):
            # One round-trip that clears everything, so it is one record
            # rather than the fan-out's per-mode ones.
            await self._apply_one(
                lambda _params: native_clear(),
                "clear_control",
                {},
                lfdi=lfdi,
                origin=CommandOrigin.COMMS_LOSS,
                kind="clear",
                label=label,
                # The lambda has no ``__self__``; without this the clear would
                # report as generic with no destination -- losing exactly the
                # attribution this path most needs.
                connector=connector,
                cause_mrid=cause_mrid,
            )
            return

        for method_name, params in DISABLE_CALLS:
            # Same distinction the translation loops draw, and it matters more
            # here: this fan-out touches every mode, and a clear is recorded like
            # any other write. Taking an inherited no-op for an implementation
            # would file twenty commands that reached no register, for a device
            # that implements a handful of modes.
            method, _reason = self.control_support(connector, method_name)
            if method is not None:
                await self._apply_one(
                    method,
                    method_name,
                    params,
                    lfdi=lfdi,
                    origin=CommandOrigin.COMMS_LOSS,
                    kind="clear",
                    label=label,
                    cause_mrid=cause_mrid,
                )
