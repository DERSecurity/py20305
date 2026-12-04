"""Tests for the per-link lock that devices on one serial port share.

They drive :class:`SharedLink` from real threads, because connector I/O runs on
worker threads. Ordering is made deterministic by waiting for a thread to be
queued on the link before the next step, never by sleeping for a guessed time.
"""

from __future__ import annotations

import sys
import threading
import time
from types import SimpleNamespace

import pytest

from py20305.connectors import shared_link as shared_link_module
from py20305.connectors.shared_link import (
    SharedLink,
    serial_link,
    serial_link_key,
    shared_link,
)

pytestmark = pytest.mark.timeout(20)


@pytest.fixture(autouse=True)
def _fresh_registry(monkeypatch):
    """Give each test an empty link registry.

    The registry is process-wide. A link a test leaves behind would be returned
    to a later test, in any file, that names the same port.
    """
    monkeypatch.setattr(shared_link_module, "_LINKS", {})
    monkeypatch.setattr(shared_link_module, "_KEY_OF_SPELLING", {})


def _join(thread: threading.Thread) -> None:
    """Wait for a worker, and fail the test if it never finishes.

    A broken hand-off parks a waiter for good. The workers are daemon threads
    and every join is bounded, so that defect fails its test here instead of
    holding the interpreter open after the run.
    """
    thread.join(timeout=10)
    assert not thread.is_alive(), "a worker is still waiting on the link"


def _wait_until(condition, seconds: float = 5.0) -> None:
    """Poll ``condition`` until it holds, failing the test after ``seconds``."""
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "condition not reached in time"
        time.sleep(0.001)


class TestExclusion:
    def test_one_thread_holds_the_link_at_a_time(self):
        link = SharedLink("exclusion")
        inside = 0
        overlaps = 0

        def exchange() -> None:
            nonlocal inside, overlaps
            for _ in range(200):
                with link:
                    if inside:
                        overlaps += 1
                    inside += 1
                    time.sleep(0)  # let another thread run mid-exchange
                    inside -= 1

        threads = [threading.Thread(daemon=True, target=exchange) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            _join(thread)

        assert overlaps == 0
        assert not link.locked()

    def test_links_with_different_keys_are_held_at_the_same_time(self):
        # Each thread waits at the barrier while holding its own link. The
        # barrier fills only if both links are held at once.
        both_inside = threading.Barrier(2, timeout=5)
        failures: list[BaseException] = []

        def exchange(link: SharedLink) -> None:
            try:
                with link:
                    both_inside.wait()
            except threading.BrokenBarrierError as exc:
                failures.append(exc)

        threads = [
            threading.Thread(daemon=True, target=exchange, args=(SharedLink(key),))
            for key in ("port-a", "port-b")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            _join(thread)

        assert failures == []


class TestFairness:
    def test_waiters_take_the_link_in_the_order_they_asked(self):
        link = SharedLink("fifo")
        order: list[int] = []
        link.acquire()

        def exchange(number: int) -> None:
            with link:
                order.append(number)

        threads = []
        for number in range(6):
            thread = threading.Thread(daemon=True, target=exchange, args=(number,))
            thread.start()
            threads.append(thread)
            _wait_until(lambda queued=number + 1: link.waiting() == queued)

        link.release()
        for thread in threads:
            _join(thread)

        assert order == [0, 1, 2, 3, 4, 5]

    def test_releasing_thread_cannot_retake_the_link_ahead_of_a_waiter(self):
        # A device that keeps the port busy releases and asks again at once. The
        # device already waiting must get its turn first.
        link = SharedLink("no-barging")
        waiter_had_its_turn = threading.Event()
        link.acquire()

        def waiter() -> None:
            with link:
                waiter_had_its_turn.set()

        thread = threading.Thread(daemon=True, target=waiter)
        thread.start()
        _wait_until(lambda: link.waiting() == 1)

        link.release()
        assert link.acquire(timeout=5)
        try:
            assert waiter_had_its_turn.is_set()
        finally:
            link.release()
        _join(thread)


class TestRelease:
    def test_acquire_gives_up_after_its_timeout_and_leaves_the_queue(self):
        link = SharedLink("timeout")
        link.acquire()
        outcome: list[bool] = []

        thread = threading.Thread(
            daemon=True, target=lambda: outcome.append(link.acquire(timeout=0.05))
        )
        thread.start()
        _join(thread)

        assert outcome == [False]
        assert link.waiting() == 0
        # The caller that gave up holds nothing: one release frees the link.
        link.release()
        assert not link.locked()
        assert link.acquire(timeout=0)
        link.release()

    def test_guarded_exchange_that_raises_frees_the_link(self):
        link = SharedLink("raises")

        def exchange() -> None:
            raise TimeoutError("Response timeout")

        with pytest.raises(TimeoutError):
            link.guard(exchange)()

        assert not link.locked()

    def test_guarded_exchange_holds_the_link_and_returns_its_result(self):
        link = SharedLink("guard")

        def exchange(request: bytes, *, count: int) -> tuple[bool, bytes]:
            return link.locked(), request * count

        assert link.guard(exchange)(b"\x01", count=2) == (True, b"\x01\x01")
        assert not link.locked()

    def test_release_of_a_link_nobody_holds_is_an_error(self):
        with pytest.raises(RuntimeError, match="not held"):
            SharedLink("unheld").release()


class _InterruptedGate:
    """A waiter's gate whose wait is interrupted, as KeyboardInterrupt does.

    ``on_wait`` runs just before the interrupt, so a test can have the holder
    hand the link over first.
    """

    def __init__(self, real_lock, on_wait) -> None:
        self._lock = real_lock()
        self._on_wait = on_wait
        self._waits = 0

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        self._waits += 1
        if self._waits == 1:
            # SharedLink closes a new gate before it queues on it.
            return self._lock.acquire()
        self._on_wait()
        raise KeyboardInterrupt

    def release(self) -> None:
        self._lock.release()


class TestInterruptedWait:
    @pytest.fixture
    def interrupt_wait(self, monkeypatch):
        """Make the next wait for a link raise KeyboardInterrupt after ``on_wait``."""
        real_lock = threading.Lock

        def install(on_wait) -> None:
            monkeypatch.setattr(
                shared_link_module,
                "threading",
                SimpleNamespace(Lock=lambda: _InterruptedGate(real_lock, on_wait)),
            )

        return install

    def test_waiter_interrupted_in_the_queue_leaves_it(self, interrupt_wait):
        link = SharedLink("interrupted-queued")
        link.acquire()
        interrupt_wait(lambda: None)

        with pytest.raises(KeyboardInterrupt):
            link.acquire()

        assert link.waiting() == 0
        link.release()
        assert not link.locked()

    def test_waiter_interrupted_after_the_hand_off_passes_the_link_on(self, interrupt_wait):
        link = SharedLink("interrupted-handed-over")
        link.acquire()
        # The holder releases while the waiter is between its gate opening and
        # its return, so the link is handed to a waiter that then raises.
        interrupt_wait(link.release)

        with pytest.raises(KeyboardInterrupt):
            link.acquire()

        assert link.waiting() == 0
        assert not link.locked()


class TestRegistry:
    def test_one_link_per_key_for_every_caller_in_the_process(self):
        key = "registry-one-per-key"
        start = threading.Barrier(8, timeout=5)
        found: list[SharedLink] = []

        def look_up() -> None:
            start.wait()
            found.append(shared_link(key))

        threads = [threading.Thread(daemon=True, target=look_up) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            _join(thread)

        assert len(found) == 8
        assert all(link is found[0] for link in found)
        assert shared_link("registry-another-key") is not found[0]

    @pytest.mark.skipif(
        sys.platform == "win32", reason="serial ports are not symbolic links on Windows"
    )
    def test_two_names_for_one_posix_port_share_a_link(self, tmp_path):
        port = tmp_path / "ttyUSB0"
        port.touch()
        by_id = tmp_path / "usb-adapter-if00-port0"
        by_id.symlink_to(port)

        assert serial_link(str(by_id)) is serial_link(str(port))
        assert serial_link(str(port)) is not serial_link(str(tmp_path / "ttyUSB1"))

    def test_windows_port_names_ignore_case_and_the_device_prefix(self, monkeypatch):
        monkeypatch.setattr(shared_link_module, "os", SimpleNamespace(name="nt"))

        assert serial_link_key("com3") == "serial:COM3"
        assert serial_link_key("\\\\.\\COM3") == "serial:COM3"
        assert serial_link_key("COM4") != serial_link_key("COM3")

    def test_spelling_keeps_the_link_it_first_resolved_to(self, monkeypatch):
        # A /dev/serial/by-id/ name that moves to another device node between
        # two lookups must not split one pysunspec2 client across two links.
        keys = iter(["serial:/dev/ttyUSB0", "serial:/dev/ttyUSB1"])
        monkeypatch.setattr(shared_link_module, "serial_link_key", lambda _: next(keys))
        monkeypatch.setattr(shared_link_module, "_spelling_is_resolved", lambda _: True)
        spelling = "/dev/serial/by-id/registry-moves-if00-port0"

        assert serial_link(spelling) is serial_link(spelling)

    def test_spelling_of_a_missing_port_is_resolved_again_once_it_appears(self, monkeypatch):
        # A by-id link looked up before its adapter is plugged in resolves to
        # itself. Once the adapter appears, it must share its device node's link.
        present = False
        monkeypatch.setattr(shared_link_module, "_spelling_is_resolved", lambda _: present)
        monkeypatch.setattr(
            shared_link_module,
            "serial_link_key",
            lambda spelling: "serial:/dev/ttyUSB0" if present else f"serial:{spelling}",
        )
        by_id = "/dev/serial/by-id/registry-late-if00-port0"
        before = serial_link(by_id)

        present = True

        assert serial_link(by_id) is serial_link("/dev/ttyUSB0")
        assert serial_link(by_id) is not before

    @pytest.mark.skipif(
        sys.platform == "win32", reason="serial ports are not symbolic links on Windows"
    )
    def test_posix_link_created_after_its_first_lookup_shares_the_port_link(self, tmp_path):
        port = tmp_path / "ttyUSB0"
        by_id = tmp_path / "usb-adapter-if00-port0"
        serial_link(str(by_id))  # the adapter is not plugged in yet

        port.touch()
        by_id.symlink_to(port)

        assert serial_link(str(by_id)) is serial_link(str(port))

    def test_link_opens_the_port_under_its_first_spelling(self, monkeypatch):
        monkeypatch.setattr(
            shared_link_module, "serial_link_key", lambda _: "serial:registry-first-spelling"
        )

        first = serial_link("/dev/serial/by-id/registry-first-spelling")
        second = serial_link("/dev/registry-first-spelling")

        assert second is first
        assert second.port_name == "/dev/serial/by-id/registry-first-spelling"
        assert shared_link("registry-not-a-port").port_name is None

    def test_pyserial_url_is_kept_as_written(self):
        assert serial_link_key("rfc2217://192.0.2.10:4001") == "serial:rfc2217://192.0.2.10:4001"
