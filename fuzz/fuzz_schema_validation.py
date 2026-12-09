"""Fuzz the schema checks the client runs on XML it receives.

Three paths read a received body with lxml:

- ``validate_xml`` validates it against the packaged IEEE 2030.5 and CSIP-AUS
  schemas when schema validation is configured. It returns the errors it finds
  and raises nothing.
- ``ServerProfile.resolve_from_device_capability`` reads ``schemaVer`` from a
  DeviceCapability to pick the server's edition. It raises nothing.
- ``ServerProfile.borrowed_in`` lists the IEEE 2030.5-2023 items in a body from a
  server on the 2018 edition. A body that is not well-formed XML, or that has a
  name with an undeclared namespace prefix or a namespace that is not a valid URI,
  raises ``lxml.etree.XMLSyntaxError``.

Any other exception, a hang or unbounded memory use is a defect.
"""

from __future__ import annotations

import contextlib
import logging
import sys

import atheris
from lxml import etree

with atheris.instrument_imports(include=["py20305"]):
    from py20305.server_profile import Edition, ServerProfile
    from py20305.xml.serialization import validate_xml

AUTO_PROFILE = ServerProfile()
PROFILE_2018 = ServerProfile(base=Edition.E2018)


def test_one_input(data: bytes) -> None:
    """Run one received body through each schema check."""
    validate_xml(data)
    AUTO_PROFILE.resolve_from_device_capability(data)
    with contextlib.suppress(etree.XMLSyntaxError):
        PROFILE_2018.borrowed_in(data)


def main() -> None:
    """Run the fuzzer with libFuzzer's command-line arguments."""
    logging.disable(logging.CRITICAL)
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
