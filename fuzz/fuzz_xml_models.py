"""Fuzz the XML deserialization of IEEE 2030.5 resources a server returns.

The first byte of the input selects the model to parse into, as a client asks for
one type and the server may send anything. The rest is the response body.
``from_xml`` documents :class:`~py20305.xml.serialization.XmlParseError` for any
body it cannot deserialize. Any other exception, a hang or unbounded memory use is
a defect.
"""

from __future__ import annotations

import contextlib
import logging
import sys

import atheris

with atheris.instrument_imports(include=["py20305", "xsdata", "xsdata_pydantic"]):
    from py20305.models.sep.sep import (
        DefaultDercontrol,
        DercontrolList,
        Derlist,
        DerprogramList,
        DeviceCapability,
        EndDevice,
        EndDeviceList,
        FunctionSetAssignmentsList,
        MirrorUsagePoint,
        Notification,
        Registration,
        SelfDevice,
        Time,
    )
    from py20305.xml.serialization import XmlParseError, from_xml

#: The resources the client reads from a server. Keep the order stable: a stored
#: corpus entry selects its model by index.
MODELS: tuple[type, ...] = (
    DeviceCapability,
    Time,
    EndDeviceList,
    EndDevice,
    Registration,
    FunctionSetAssignmentsList,
    DerprogramList,
    DercontrolList,
    DefaultDercontrol,
    Derlist,
    MirrorUsagePoint,
    SelfDevice,
    Notification,
)


def test_one_input(data: bytes) -> None:
    """Parse one response body into the model its first byte selects."""
    if not data:
        return
    model = MODELS[data[0] % len(MODELS)]
    with contextlib.suppress(XmlParseError):
        from_xml(data[1:], model)


def main() -> None:
    """Run the fuzzer with libFuzzer's command-line arguments."""
    logging.disable(logging.CRITICAL)
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
