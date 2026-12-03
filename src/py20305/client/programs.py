"""DERPrograms that one client process reads for the others.

A host application that runs several client processes for one certificate can
have one process read the DERPrograms and the others take them from the host,
so a DERProgram that serves EndDevices in several processes is fetched, polled
and subscribed to once instead of once per process.

The process that reads them is built with ``CsipClient(assignments=...)``: it
walks no EndDevice and reads the FunctionSetAssignments it is given by href,
the DERProgramList each one names, and each DERProgram with its
DERControlList, DefaultDERControl and DERCurveList. The other processes are
built with ``CsipClient(program_source=...)``: they walk their own EndDevices
and FunctionSetAssignments as before, and take the DERPrograms each
FunctionSetAssignments names from a :class:`ProgramSource` instead of the
server.

A ``CsipClient`` built with ``assignments`` is itself a :class:`ProgramSource`.
Across processes, :func:`program_record` and :func:`program_from_record`
convert a DERProgram's state to and from a dict of JSON types.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

from py20305.client.state import DerProgramState
from py20305.models.sep.sep import DefaultDercontrol, Dercontrol1, Dercurve1, Derprogram1
from py20305.xml.serialization import from_xml, to_xml

__all__ = ["ProgramSource", "program_from_record", "program_record"]


@runtime_checkable
class ProgramSource(Protocol):
    """Where a client process takes its DERPrograms from instead of the server."""

    async def programs_for(self, assignment_href: str) -> Sequence[DerProgramState] | None:
        """Return the DERPrograms an assignment names, in DERProgramList order.

        ``assignment_href`` is the href of a FunctionSetAssignments, or, for an
        EndDevice with no FunctionSetAssignments, the DeviceCapability's
        DERProgramListLink. Return None when the programs are not known: the
        client then treats the DERProgramList as unread, keeps what it held
        for it, and asks again at its next program poll.

        The client copies what it is given and does not modify it.
        """
        ...


def program_record(state: DerProgramState) -> dict[str, Any]:
    """Return a DERProgram's state as a dict of JSON types.

    The DERProgram, DefaultDERControl, DERControls and DERCurves are kept as
    IEEE 2030.5 XML text. :func:`program_from_record` reverses it.
    """
    return {
        "href": state.href,
        "primacy": state.primacy,
        "program": _text(state.program),
        "default_dercontrol": (
            _text(state.default_dercontrol) if state.default_dercontrol is not None else None
        ),
        "der_controls": [_text(derc) for derc in state.der_controls],
        "der_curves": [_text(curve) for curve in state.der_curves],
        "discovered_from_fsa_href": state.discovered_from_fsa_href,
        "derc_list_subscribable": state.derc_list_subscribable,
        "dderc_subscribable": state.dderc_subscribable,
        "der_controls_complete": state.der_controls_complete,
        "der_controls_pages": state.der_controls_pages,
    }


def program_from_record(entry: dict[str, Any]) -> DerProgramState:
    """Build a DERProgram's state from a :func:`program_record` dict."""
    default = entry.get("default_dercontrol")
    return DerProgramState(
        program=from_xml(entry["program"], Derprogram1),
        href=entry["href"],
        primacy=entry["primacy"],
        default_dercontrol=from_xml(default, DefaultDercontrol) if default else None,
        der_controls=[from_xml(text, Dercontrol1) for text in entry.get("der_controls", [])],
        der_curves=[from_xml(text, Dercurve1) for text in entry.get("der_curves", [])],
        discovered_from_fsa_href=entry.get("discovered_from_fsa_href"),
        derc_list_subscribable=entry.get("derc_list_subscribable", False),
        dderc_subscribable=entry.get("dderc_subscribable", False),
        der_controls_complete=entry.get("der_controls_complete", False),
        der_controls_pages=entry.get("der_controls_pages", 0),
    )


def provided_copy(state: DerProgramState, fsa_href: str | None) -> DerProgramState:
    """Return a copy of a provided DERProgram's state for this process to hold.

    The lists are copied, so the provider's state is never changed, and
    ``discovered_from_fsa_href`` is the assignment this process reached the
    program through.
    """
    return dataclasses.replace(
        state,
        der_controls=list(state.der_controls),
        der_curves=list(state.der_curves),
        discovered_from_fsa_href=fsa_href,
        read_tickets={},
    )


def _text(model: object) -> str:
    return to_xml(model).decode("utf-8")
