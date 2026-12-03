"""Tests for several SunSpec devices on one serial port.

The real pysunspec2 RTU client runs against a simulated RS-485 trunk that
stands in for pyserial. The trunk is half duplex like the real one: a request
sent before the previous response was collected replaces that response, so the
earlier reader sees a timeout, a CRC error or another unit's registers. Each
unit reports a different ``WMaxRtg``, written out here by hand, so a response
taken by the wrong device shows as a wrong value.

No serial hardware is involved; what a real adapter and real devices do with
line turnaround is outside what this suite can show.
"""

from __future__ import annotations

import asyncio
import struct
import threading
import time
from types import SimpleNamespace

import pytest

serial = pytest.importorskip("serial", reason="needs the sunspec extra (pyserial)")
mb = pytest.importorskip("sunspec2.modbus.modbus", reason="needs the sunspec extra (pysunspec2)")

from py20305.connectors.errors import ConnectorConnectionError  # noqa: E402
from py20305.connectors.shared_link import serial_link  # noqa: E402
from py20305.connectors.sunspec._modbus import SunSpecModbusConnector  # noqa: E402

pytestmark = pytest.mark.timeout(30)

#: Seconds a request waits for a response, for every device on a simulated port.
_RESPONSE_TIMEOUT = 0.05


def _rated_watts(unit: int) -> int:
    """Return the WMaxRtg the simulated device at ``unit`` reports."""
    return 1000 * unit


def _sunspec_map(unit: int) -> dict[int, int]:
    """Return the holding registers of a device with models 1 and 702.

    Layout per the SunSpec Modbus information models: the ``SunS`` marker at
    40000, each model as its ID, its length and that many registers, and the
    end model 0xFFFF. Model 1 is 66 registers and model 702 is 50; ``WMaxRtg``
    is the first point of 702. Every other point is zero.
    """
    registers = {40000: 0x5375, 40001: 0x6E53, 40002: 1, 40003: 66}
    registers.update(dict.fromkeys(range(40004, 40070), 0))
    registers.update({40070: 702, 40071: 50})
    registers.update(dict.fromkeys(range(40072, 40122), 0))
    registers[40072] = _rated_watts(unit)
    registers.update({40122: 0xFFFF, 40123: 0})
    return registers


class _Trunk:
    """A simulated half-duplex serial trunk with one device per unit ID."""

    def __init__(self, units: tuple[int, ...]) -> None:
        self.devices = {unit: _sunspec_map(unit) for unit in units}
        #: Units that hear requests and do not answer.
        self.silent: set[int] = set()
        #: The adapter is gone: the port cannot be opened or used.
        self.unplugged = False
        #: Times the port was opened.
        self.opens = 0
        #: Requests sent while an earlier exchange was still in progress.
        self.overlaps = 0
        #: Called with the unit of each request, on the sending thread.
        self.on_request = None
        self._busy = False
        self._response = b""

    def request(self, frame: bytes) -> None:
        if self._busy:
            self.overlaps += 1
        self._busy = True
        unit, function, address, count = struct.unpack(">BBHH", frame[:6])
        if self.on_request is not None:
            self.on_request(unit)
        registers = self.devices.get(unit)
        if registers is None or unit in self.silent:
            self._response = b""
            return
        try:
            values = [registers[address + offset] for offset in range(count)]
        except KeyError:
            body = struct.pack(">BBB", unit, function | 0x80, 2)  # illegal data address
        else:
            body = struct.pack(f">BBB{count}H", unit, function, count * 2, *values)
        self._response = body + struct.pack(">H", mb.computeCRC(body))

    def collect(self, size: int, timeout: float) -> bytes:
        if not self._response:
            time.sleep(timeout)
            self._busy = False
            return b""
        time.sleep(0.001)  # device turnaround
        data, self._response = self._response[:size], self._response[size:]
        if not self._response:
            self._busy = False
        return data


class _TrunkPort:
    """What pysunspec2 uses of ``serial.Serial``, attached to a :class:`_Trunk`."""

    def __init__(self, trunk: _Trunk, timeout: float) -> None:
        if trunk.unplugged:
            raise serial.SerialException("could not open port: no such device")
        trunk.opens += 1
        self._trunk = trunk
        self._timeout = timeout
        self.is_open = True

    def _check(self) -> None:
        if self._trunk.unplugged or not self.is_open:
            raise serial.SerialException("device disconnected")

    def flushInput(self) -> None:  # noqa: N802 - pyserial's name
        self._check()

    def write(self, frame: bytes) -> None:
        self._check()
        self._trunk.request(bytes(frame))

    def read(self, size: int) -> bytes:
        self._check()
        return self._trunk.collect(size, self._timeout)

    def close(self) -> None:
        self.is_open = False


@pytest.fixture
def trunks(monkeypatch, request):
    """Return a function that attaches a simulated trunk and gives its port name."""
    by_port: dict[str, _Trunk] = {}

    def open_port(**kwargs):
        return _TrunkPort(by_port[kwargs["port"]], kwargs["timeout"])

    monkeypatch.setattr(serial, "Serial", open_port)
    # pysunspec2 keeps its RTU clients for the life of the process.
    monkeypatch.setattr(mb, "modbus_rtu_clients", {})

    def attach(name: str, units: tuple[int, ...]) -> SimpleNamespace:
        # The link registry is also process-wide, so each test names its own ports.
        port = f"/dev/tty-{request.node.name}-{name}"
        by_port[port] = _Trunk(units)
        return SimpleNamespace(port=port, trunk=by_port[port])

    return attach


def _connect(port: str, unit: int) -> SunSpecModbusConnector:
    return SunSpecModbusConnector(
        transport="rtu",
        serial_port=port,
        baudrate=115200,
        unit_id=unit,
        timeout=_RESPONSE_TIMEOUT,
        scan_retries=1,
        scan_retry_delay=0,
    )


async def _rating(connector: SunSpecModbusConnector) -> float:
    return (await connector.fetch_nameplate())["WMaxRtg"]["value"]


async def test_devices_on_one_port_do_not_interleave_requests(trunks):
    """Scans and reads of three devices on one port each get their own exchange."""
    line = trunks("shared", (1, 2, 3))

    # Constructed at once, as a registry resolving several devices does, so the
    # scans compete for the port as well.
    connectors = await asyncio.gather(
        *(asyncio.to_thread(_connect, line.port, unit) for unit in (1, 2, 3))
    )

    async def poll(connector: SunSpecModbusConnector) -> list[float]:
        return [await _rating(connector) for _ in range(40)]

    ratings = await asyncio.gather(*(poll(connector) for connector in connectors))

    assert line.trunk.overlaps == 0
    assert ratings == [[1000] * 40, [2000] * 40, [3000] * 40]


async def test_device_that_stops_answering_frees_the_port_for_the_others(trunks):
    line = trunks("absent", (1, 2, 3))
    absent, *present = (_connect(line.port, unit) for unit in (1, 2, 3))
    line.trunk.silent.add(1)

    async def poll_absent() -> list[BaseException]:
        return await asyncio.gather(
            *(absent.fetch_nameplate() for _ in range(3)), return_exceptions=True
        )

    async def poll(connector: SunSpecModbusConnector) -> list[float]:
        return [await _rating(connector) for _ in range(20)]

    failures, *ratings = await asyncio.gather(poll_absent(), *(poll(c) for c in present))

    assert [type(failure) for failure in failures] == [ConnectorConnectionError] * 3
    assert ratings == [[2000] * 20, [3000] * 20]
    assert line.trunk.overlaps == 0
    assert not serial_link(line.port).locked()
    # A timeout is the device's fault, not the port's: the port stays open.
    assert line.trunk.opens == 1


async def test_port_that_drops_is_reopened_once_it_returns(trunks):
    line = trunks("dropped", (1, 2))
    first, second = (_connect(line.port, unit) for unit in (1, 2))
    assert [await _rating(first), await _rating(second)] == [1000, 2000]

    line.trunk.unplugged = True
    failures = await asyncio.gather(
        first.fetch_nameplate(), second.fetch_nameplate(), return_exceptions=True
    )
    assert [type(failure) for failure in failures] == [ConnectorConnectionError] * 2
    assert not serial_link(line.port).locked()

    line.trunk.unplugged = False
    ratings = await asyncio.gather(_rating(first), _rating(second))

    assert ratings == [1000, 2000]
    assert line.trunk.opens == 2
    assert line.trunk.overlaps == 0


async def test_device_configured_while_the_port_is_down_connects_once_it_returns(trunks):
    line = trunks("late", (1, 2))
    first = _connect(line.port, 1)
    line.trunk.unplugged = True
    with pytest.raises(ConnectorConnectionError):
        await first.fetch_nameplate()

    line.trunk.unplugged = False
    # pysunspec2 still holds the client whose port failed; the scan reopens it.
    second = SunSpecModbusConnector(
        transport="rtu",
        serial_port=line.port,
        baudrate=115200,
        unit_id=2,
        timeout=_RESPONSE_TIMEOUT,
        scan_retries=2,
        scan_retry_delay=0,
    )

    assert await _rating(second) == 2000
    assert await _rating(first) == 1000


async def test_devices_on_different_ports_exchange_at_the_same_time(trunks):
    east = trunks("east", (1,))
    west = trunks("west", (1,))
    connectors = [_connect(east.port, 1), _connect(west.port, 1)]

    # Each request waits here, mid-exchange, for a request on the other port.
    # The barrier fills only if both ports are in an exchange at once.
    both_in_flight = threading.Barrier(2, timeout=5)
    east.trunk.on_request = west.trunk.on_request = lambda unit: both_in_flight.wait()

    ratings = await asyncio.gather(*(_rating(connector) for connector in connectors))

    assert ratings == [1000, 1000]
    assert not both_in_flight.broken


def test_tcp_device_takes_no_serial_link():
    """A Modbus TCP device has its own socket, so nothing is shared to serialize."""
    from unittest.mock import MagicMock, patch

    target = MagicMock()
    model = MagicMock()
    target.models = {702: [model]}
    read, write = target.read, target.write
    with patch("sunspec2.modbus.client.SunSpecModbusClientDeviceTCP", return_value=target):
        connector = SunSpecModbusConnector(transport="tcp", host="127.0.0.1", port=8502)

    assert connector._link is None
    assert (target.read, target.write) == (read, write)
