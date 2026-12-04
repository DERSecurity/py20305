"""Tests for the one-line logging that every py20305 logger applies (CWE-117).

A peer controls much of what the client logs: hrefs, response bodies, exception
messages, mDNS names. These tests log such values through the package's real module
loggers and check what a handler with an ordinary formatter writes.
"""

from __future__ import annotations

import ast
import io
import logging
import pathlib
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace as NS
from typing import Any

import pytest

import py20305
from py20305.client import discovery
from py20305.client.discovery import _discover_tariff_profile
from py20305.client.errors import Sep2PayloadError

_SRC = pathlib.Path(py20305.__file__).parent


@contextmanager
def _formatted_output(logger_name: str, level: int = logging.DEBUG) -> Iterator[io.StringIO]:
    """Attach a formatting stream handler to a package logger and yield its output."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
    logger = logging.getLogger(logger_name)
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(level)
    try:
        yield stream
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)


class _TariffClient:
    """Sep2Client stub whose get_list returns or raises the response for a path."""

    def __init__(self, responses: dict[str, Any]) -> None:
        self._responses = responses

    async def get_list(self, path: str, _model_type: type) -> list[Any]:
        response = self._responses[path]
        if isinstance(response, BaseException):
            raise response
        return [response]


def _tariff_profile(rc_list_href: str) -> NS:
    return NS(href="/tp/1", primacy=NS(value=1), rate_component_list_link=NS(href=rc_list_href))


def _chained_peer_error() -> RuntimeError:
    """Return an exception chained from another, both carrying CR and LF from a peer."""
    try:
        try:
            raise ValueError("inner body\nFORGED inner line")
        except ValueError as inner:
            raise RuntimeError("server said\r\nERROR FORGED outer line") from inner
    except RuntimeError as exc:
        return exc


async def test_peer_href_and_exception_traceback_stay_on_one_formatted_line() -> None:
    tti_href = "/tp/1/rc/1/tti\r\nERROR FORGED href line"
    client = _TariffClient(
        {
            "/tp/1/rc": NS(
                rate_component=[
                    NS(href="/tp/1/rc/1", time_tariff_interval_list_link=NS(href=tti_href))
                ]
            ),
            tti_href: _chained_peer_error(),
        }
    )

    with _formatted_output("py20305.client.discovery") as output:
        await _discover_tariff_profile(client, _tariff_profile("/tp/1/rc"), "/tp/1", None)

    text = output.getvalue()
    assert text.count("\n") == 1
    assert text.startswith(
        "py20305.client.discovery WARNING Failed to parse TimeTariffInterval list at "
        "/tp/1/rc/1/tti\\r\\nERROR FORGED href line\\nTraceback (most recent call last):"
    )
    assert "RuntimeError: server said\\r\\nERROR FORGED outer line" in text
    assert "ValueError: inner body\\nFORGED inner line" in text
    assert "direct cause of the following exception" in text


async def test_peer_payload_error_message_stays_on_one_formatted_line() -> None:
    error = Sep2PayloadError("bad body\nERROR FORGED", path="/tp/1/rc", body_length=9)
    client = _TariffClient({"/tp/1/rc": error})

    with _formatted_output("py20305.client.discovery") as output:
        await _discover_tariff_profile(client, _tariff_profile("/tp/1/rc"), "/tp/1", None)

    assert output.getvalue() == (
        "py20305.client.discovery WARNING Skipping RateComponent list for tariff /tp/1: "
        "bad body\\nERROR FORGED\n"
    )


def test_logger_exception_with_a_chained_peer_error_is_one_formatted_line() -> None:
    with _formatted_output("py20305.client.http") as output:
        try:
            raise _chained_peer_error()
        except RuntimeError:
            logging.getLogger("py20305.client.http").exception("GET %s failed", "/dcap\r\nX")

    text = output.getvalue()
    assert text.count("\n") == 1
    assert text.startswith("py20305.client.http ERROR GET /dcap\\r\\nX failed\\nTraceback")
    assert "server said\\r\\nERROR FORGED outer line" in text
    assert "inner body\\nFORGED inner line" in text


def test_exc_info_exception_instance_is_one_formatted_line() -> None:
    with _formatted_output("py20305.client.http") as output:
        logging.getLogger("py20305.client.http").warning(
            "request failed", exc_info=_chained_peer_error()
        )

    text = output.getvalue()
    assert text.count("\n") == 1
    assert "server said\\r\\nERROR FORGED outer line" in text


def test_stack_info_is_one_formatted_line() -> None:
    with _formatted_output("py20305.client.http") as output:
        logging.getLogger("py20305.client.http").warning("peer %s", "a\nb", stack_info=True)

    text = output.getvalue()
    assert text.count("\n") == 1
    assert text.startswith(
        "py20305.client.http WARNING peer a\\nb\\nStack (most recent call last):"
    )


def test_record_keeps_logger_name_level_and_caller(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="py20305.client.discovery"):
        discovery.logger.warning("value %s", "a\r\nb")

    [record] = caplog.records
    assert record.name == "py20305.client.discovery"
    assert record.levelno == logging.WARNING
    assert record.funcName == "test_record_keeps_logger_name_level_and_caller"
    assert record.getMessage() == "value a\\r\\nb"


class _CountingValue:
    """A log argument that counts how often it is formatted."""

    def __init__(self) -> None:
        self.formatted = 0

    def __str__(self) -> str:
        self.formatted += 1
        return "counted\nvalue"


def test_disabled_level_formats_nothing() -> None:
    value = _CountingValue()
    with _formatted_output("py20305.client.http", level=logging.INFO) as output:
        logging.getLogger("py20305.client.http").debug("value %s", value)

    assert value.formatted == 0
    assert output.getvalue() == ""


def test_enabled_level_formats_the_message_once() -> None:
    value = _CountingValue()
    with _formatted_output("py20305.client.http") as output:
        logging.getLogger("py20305.client.http").debug("value %s", value)

    assert value.formatted == 1
    assert output.getvalue() == "py20305.client.http DEBUG value counted\\nvalue\n"


def test_message_that_cannot_interpolate_does_not_raise_from_the_log_call(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    logger = logging.getLogger("py20305.client.http")
    # pytest's own capture handler raises on a logging error; keep the record from it.
    monkeypatch.setattr(logger, "propagate", False)
    with _formatted_output("py20305.client.http") as output:
        logger.warning("count %d", "not a number")

    # The handler reports the formatting error on stderr, as logging does without the filter.
    assert output.getvalue() == ""
    assert "--- Logging error ---" in capsys.readouterr().err


def test_every_package_logger_escapes_line_breaks() -> None:
    """Import every module, then check each py20305 logger escapes CR and LF."""
    script = """
import logging, pkgutil, importlib, py20305
for m in pkgutil.walk_packages(py20305.__path__, "py20305."):
    if not m.name.endswith("__main__"):
        importlib.import_module(m.name)
loggers = [
    obj for name, obj in logging.Logger.manager.loggerDict.items()
    if name.startswith("py20305") and isinstance(obj, logging.Logger)
]
assert loggers, "no py20305 loggers were created"
for logger in loggers:
    record = logger.makeRecord(logger.name, logging.WARNING, "f", 1, "%s", ("a\\nb",), None)
    logger.filter(record)
    if record.getMessage() != "a\\\\nb":
        print(logger.name)
"""
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=300, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "", f"loggers that do not escape line breaks:\n{result.stdout}"


def _direct_get_logger_calls(source: str) -> list[int]:
    """Return the line numbers where ``source`` creates a py20305 logger without get_logger.

    A call to ``logging.getLogger`` (or a ``getLogger`` imported from ``logging``) is
    reported unless its argument is a string naming a logger outside the package, such
    as ``"aiohttp.access"``.
    """
    tree = ast.parse(source)
    direct_names = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "logging"
        for alias in node.names
        if alias.name == "getLogger"
    }
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_get_logger = (
            isinstance(func, ast.Attribute)
            and func.attr == "getLogger"
            and isinstance(func.value, ast.Name)
            and func.value.id == "logging"
        ) or (isinstance(func, ast.Name) and func.id in direct_names)
        if not is_get_logger:
            continue
        arg = node.args[0] if node.args else None
        names_other_package = (
            isinstance(arg, ast.Constant)
            and isinstance(arg.value, str)
            and arg.value != "py20305"
            and not arg.value.startswith("py20305.")
        )
        if not names_other_package:
            lines.append(node.lineno)
    return lines


@pytest.mark.parametrize(
    "source",
    [
        "import logging\nlogger = logging.getLogger(__name__)\n",
        "import logging\nlogger = logging.getLogger('py20305.cli')\n",
        "import logging\nlogger = logging.getLogger()\n",
        "from logging import getLogger as gl\nlogger = gl(__name__)\n",
    ],
)
def test_direct_get_logger_check_finds_a_bypassing_logger(source: str) -> None:
    assert _direct_get_logger_calls(source) == [2]


def test_direct_get_logger_check_allows_a_third_party_logger() -> None:
    source = "import logging\nlogging.getLogger('aiohttp.access').setLevel(30)\n"
    assert not _direct_get_logger_calls(source)


def test_no_module_creates_a_package_logger_without_get_logger() -> None:
    found = {
        str(path.relative_to(_SRC)): lines
        for path in sorted(_SRC.rglob("*.py"))
        if path.name != "_log.py"
        and (lines := _direct_get_logger_calls(path.read_text(encoding="utf-8")))
    }
    assert found == {}, (
        "use py20305._log.get_logger instead of logging.getLogger, so the logger "
        f"escapes CR and LF: {found}"
    )
