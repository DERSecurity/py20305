"""One exchange at a time on a link that several devices share.

An RS-485 trunk is half duplex: every device on it hears every request, and
only the addressed one answers. A second request sent before that answer has
arrived corrupts both exchanges, so a process that drives several devices on
one serial port must send one request, wait for its response or its timeout,
and only then send the next. pysunspec2 keeps one RTU client per port name and
documents that client as not supporting concurrent device requests, so the
ordering has to come from its caller.

:func:`serial_link` returns the :class:`SharedLink` of a serial port. There is
one per port in a process, whichever connector asks, so two connector types
that take their link from here cannot interleave on the port. A connector
holds the link around each exchange:

```python
link = serial_link("/dev/ttyUSB0")
with link:
    response = exchange(request)
```

**The lock is a thread lock, not an asyncio one.** Connector I/O is blocking
and runs on worker threads (``asyncio.to_thread`` or an executor), a connector
is constructed on a thread before any loop awaits it, and a process may run
more than one event loop. An ``asyncio.Lock`` belongs to one loop and cannot
be held by a thread. Do not hold the link while awaiting on an event loop:
waiting for it blocks the calling thread.

**The lock is fair.** Waiters take the link in the order they asked for it, so
a device that answers slowly, or not at all, takes one turn per exchange like
every other device and cannot starve them. ``threading.Lock`` makes no such
promise. What this costs is a handover to a thread that may not be running
yet, which is small next to a serial exchange.

**The lock is not reentrant.** Reentrancy needs the identity of the holding
thread, and one connector call may run on a different worker thread from the
last. Take the link around a single exchange, never around code that takes it
again.

This module uses the standard library only.
"""

from __future__ import annotations

import functools
import os
import threading
from collections import deque
from collections.abc import Callable
from types import TracebackType
from typing import ParamSpec, TypeVar

__all__ = ["SharedLink", "serial_link", "serial_link_key", "shared_link"]

_P = ParamSpec("_P")
_R = TypeVar("_R")


class SharedLink:
    """A fair lock that admits one exchange at a time on a shared link.

    Get one from :func:`serial_link` or :func:`shared_link` so that every user
    of the link holds the same lock. Use it as a context manager, or call
    :meth:`acquire` and :meth:`release`.
    """

    def __init__(self, key: str, port_name: str | None = None) -> None:
        """Create the lock for the link named ``key``.

        Args:
            key: The name of the link.
            port_name: For a serial port, the spelling of the port that every
                user of the link opens. None for a link that is not a port.
        """
        self._key = key
        self._port_name = port_name
        # Guards ``_held`` and ``_waiters``. Held for a few instructions only,
        # never while waiting for the link.
        self._state = threading.Lock()
        self._held = False
        # One gate per waiting thread, oldest first. A waiter blocks on its
        # own gate, and release opens the oldest, which is what makes the
        # order first in, first out.
        self._waiters: deque[threading.Lock] = deque()

    @property
    def key(self) -> str:
        """Return the name of the link this lock serializes."""
        return self._key

    @property
    def port_name(self) -> str | None:
        """Return the spelling of the serial port to open, or None for another link.

        :func:`serial_link` sets it to the first spelling it was given for the
        port. Every user of the link opens the port under this spelling, so a
        library that keeps one handle per spelling keeps one handle per port.
        """
        return self._port_name

    def __repr__(self) -> str:
        return f"SharedLink({self._key!r})"

    def acquire(self, timeout: float | None = None) -> bool:
        """Wait for the link and take it, in the order callers asked.

        Args:
            timeout: Seconds to wait. None waits until the link is free.

        Returns:
            True when the caller holds the link. False when ``timeout`` passed
            first; the caller then does not hold it and has left the queue.
        """
        with self._state:
            if not self._held:
                self._held = True
                return True
            gate = threading.Lock()
            gate.acquire()
            self._waiters.append(gate)
        try:
            acquired = gate.acquire(timeout=-1 if timeout is None else max(timeout, 0.0))
        except BaseException:
            # The wait was interrupted (KeyboardInterrupt on the main thread).
            # Leave the queue, and if release() already handed the link to
            # this waiter, pass it on so the link is not held by nobody.
            with self._state:
                handed_over = gate not in self._waiters
                if not handed_over:
                    self._waiters.remove(gate)
            if handed_over:
                self.release()
            raise
        if acquired:
            return True
        with self._state:
            try:
                self._waiters.remove(gate)
            except ValueError:
                # release() handed the link to this waiter between the timeout
                # and here, so the caller holds it.
                return True
        return False

    def release(self) -> None:
        """Give up the link, handing it to the caller that has waited longest."""
        with self._state:
            if not self._held:
                raise RuntimeError(f"release of {self!r}, which is not held")
            if self._waiters:
                # ``_held`` stays True: the link passes straight to the waiter,
                # so a thread arriving now queues behind the others.
                self._waiters.popleft().release()
            else:
                self._held = False

    def locked(self) -> bool:
        """Return whether a caller holds the link now."""
        with self._state:
            return self._held

    def waiting(self) -> int:
        """Return how many callers are waiting for the link now."""
        with self._state:
            return len(self._waiters)

    def __enter__(self) -> SharedLink:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()

    def guard(self, exchange: Callable[_P, _R]) -> Callable[_P, _R]:
        """Return ``exchange`` wrapped to hold the link for the length of each call.

        The link is released when the call returns or raises, so an exchange
        that times out frees the link for the next device.
        """

        @functools.wraps(exchange)
        def guarded(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            with self:
                return exchange(*args, **kwargs)

        return guarded


_LINKS: dict[str, SharedLink] = {}
#: The key each serial port spelling resolved to the first time it was asked for
#: while the port existed.
_KEY_OF_SPELLING: dict[str, str] = {}
_LINKS_GUARD = threading.Lock()


def shared_link(key: str) -> SharedLink:
    """Return the process-wide :class:`SharedLink` for ``key``, creating it once.

    Every call with the same key returns the same object. For a serial port,
    use :func:`serial_link`, which names the port the same way for every caller.
    """
    with _LINKS_GUARD:
        link = _LINKS.get(key)
        if link is None:
            link = _LINKS[key] = SharedLink(key)
        return link


def serial_link_key(serial_port: str) -> str:
    """Return the key that names ``serial_port``, the same for every spelling of it.

    A POSIX path is resolved through its symbolic links, so ``/dev/ttyUSB0``
    and a ``/dev/serial/by-id/`` name for the same adapter give one key. A
    Windows port name is compared without its ``\\\\.\\`` prefix and without
    regard to case. A pyserial URL (``rfc2217://host:port``) is kept as written.
    """
    name = serial_port.strip()
    if "://" in name:
        return f"serial:{name}"
    if os.name == "nt":
        if name.startswith("\\\\.\\"):
            name = name[4:]
        return f"serial:{name.upper()}"
    return f"serial:{os.path.realpath(name)}"


def _spelling_is_resolved(serial_port: str) -> bool:
    """Return whether ``serial_port`` resolves to its final key now.

    A POSIX path that does not exist yet, such as a ``/dev/serial/by-id/`` link
    whose adapter is not plugged in, cannot be followed to its device node, so
    its key is provisional. A Windows name or a pyserial URL does not depend on
    the port being present.
    """
    name = serial_port.strip()
    if "://" in name or os.name == "nt":
        return True
    return os.path.exists(name)


def serial_link(serial_port: str) -> SharedLink:
    """Return the process-wide :class:`SharedLink` of a serial port.

    Hold it around every request and response on the port, and around opening
    and closing the port. Open the port under the link's
    :attr:`~SharedLink.port_name`, not under ``serial_port``, so that every
    spelling of the port reaches one handle.

    A spelling is resolved to its key once, the first time it is asked for
    while the port exists. If a ``/dev/serial/by-id/`` link later points at
    another device node, the spelling keeps its first link, as a library that
    keeps one handle per spelling keeps its first handle. A spelling asked for
    while the port is missing is resolved again on the next call, so once the
    adapter appears it shares the link of the device node it names. Opening a
    port that is missing fails, so no handle is left on the provisional link.
    """
    with _LINKS_GUARD:
        key = _KEY_OF_SPELLING.get(serial_port)
        if key is None:
            key = serial_link_key(serial_port)
            if _spelling_is_resolved(serial_port):
                _KEY_OF_SPELLING[serial_port] = key
        link = _LINKS.get(key)
        if link is None:
            link = _LINKS[key] = SharedLink(key, port_name=serial_port)
        return link
