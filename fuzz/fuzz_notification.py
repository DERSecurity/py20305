"""Fuzz the body handling of the notification listener.

The listener parses each POST body with ``parse_notification`` and then checks
it with ``validate_notification``. The body comes from whoever can reach the
listener's port.
``parse_notification`` documents :class:`~py20305.xml.serialization.XmlParseError`
for a malformed body, and ``validate_notification`` returns a bool and raises
nothing. Any other exception, a hang or unbounded memory use is a defect.
"""

from __future__ import annotations

import logging
import sys

import atheris

with atheris.instrument_imports(include=["py20305", "xsdata", "xsdata_pydantic"]):
    from py20305.subscription.notification_server import (
        parse_notification,
        validate_notification,
    )
    from py20305.xml.serialization import XmlParseError


def test_one_input(data: bytes) -> None:
    """Parse and validate one notification body as the listener does."""
    try:
        notification = parse_notification(data)
    except XmlParseError:
        return
    validate_notification(notification, data)


def main() -> None:
    """Run the fuzzer with libFuzzer's command-line arguments."""
    logging.disable(logging.CRITICAL)
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
