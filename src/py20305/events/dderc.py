"""Default DER Control (DDERC) fallback tracking.

Tracks which (lfdi, derp_path) pairs have had DDERC applied and at what
primacy, so that DDERC is only reapplied when the completing event has
equal or higher priority (lower primacy number).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class _DdercEntry:
    mrid: bytes
    primacy: int
    #: The control modes the writes of this default carried, or None when the
    #: caller did not say. A default can be written without the modes an event
    #: held at the time, so the mRID alone does not say what the device has.
    modes: frozenset[str] | None = None
    #: A digest of the default's content, or None when the caller did not give
    #: one. A server can change a default in place and keep its mRID, so the
    #: mRID alone does not say whether the device has the current values.
    content: bytes | None = None


class DdercTracker:
    """Tracks DDERC application state per (lfdi, derp_path)."""

    def __init__(self) -> None:
        self._applied: dict[tuple[bytes, str], _DdercEntry] = {}

    def should_apply(self, lfdi: bytes, derp_path: str, primacy: int) -> bool:
        """Check if DDERC should be applied for this (lfdi, derp_path).

        Used by the fallback path after event completion. Only checks
        same-program primacy (no cross-program blocking). Returns True if:
        - First time for this (lfdi, derp_path), OR
        - Current primacy <= previously applied primacy (equal or higher priority)
        """
        key = (lfdi, derp_path)
        existing = self._applied.get(key)
        if existing is None:
            return True
        return primacy <= existing.primacy

    def should_apply_initial(
        self,
        lfdi: bytes,
        derp_path: str,
        mrid: bytes,
        primacy: int,
        modes: frozenset[str] | None = None,
        content: bytes | None = None,
    ) -> bool:
        """Check if initial DDERC should be applied for this (lfdi, derp_path).

        Used at startup/rediscovery. Blocks application when:
        - Programs of higher priority have already applied every mode this
          write carries to the same device (cross-program check), OR
        - This program already applied this exact DDERC (same mrid and
          content) at this primacy (no redundant re-apply).

        A DDERC update on the same program (a different mrid, or the same mrid
        with changed content) is allowed through even at the same primacy:
        fresh defaults from the utility replace the ones it previously published.

        ``modes`` is what this write would carry. The same default is written
        again when that includes a mode no earlier write of it carried, which is
        what happens when a mode an event was holding is released. It is also
        written once when the earlier write recorded no modes, as one restored
        from an older saved state does, so that its modes are known to the
        cross-program check. Without ``modes``, only the mRID decides.

        ``content`` is a digest of the default's content. The default is written
        again when it differs from the digest recorded for the same mRID: the
        server modified the default in place. It is also written once when the
        earlier write recorded no digest, as one restored from an older saved
        state does, so that the next check has a digest to compare.
        """
        # Cross-program check: block this write when programs of higher priority
        # already applied the modes it carries. IEEE 2030.5-2023 §10.10.4.2.1
        # selects the default per mode, so a mode that no higher-priority write
        # carried is still this program's to write. When either side did not
        # record its modes, or this write names none, the whole default is
        # blocked by any higher-priority write.
        higher = [
            other
            for (other_lfdi, other_path), other in self._applied.items()
            if other_lfdi == lfdi and other_path != derp_path and other.primacy < primacy
        ]
        if higher:
            if modes is None or not modes or any(other.modes is None for other in higher):
                return False
            applied_above = frozenset().union(*(other.modes or frozenset() for other in higher))
            if modes <= applied_above:
                return False

        key = (lfdi, derp_path)
        existing = self._applied.get(key)
        if existing is None:
            return True
        if primacy < existing.primacy:
            return True
        # Same primacy: re-dispatch when the DDERC content has changed, or when
        # this write carries a mode the earlier writes of it did not.
        if primacy != existing.primacy:
            return False
        if mrid != existing.mrid:
            return True
        if content is not None and content != existing.content:
            return True
        if modes is None:
            return False
        return existing.modes is None or not modes <= existing.modes

    def record_application(
        self,
        lfdi: bytes,
        derp_path: str,
        mrid: bytes,
        primacy: int,
        modes: frozenset[str] | None = None,
        content: bytes | None = None,
    ) -> None:
        """Record that DDERC was applied for this (lfdi, derp_path).

        ``modes`` are the control modes the write carried. Writes of one default
        add up: a later write of the same mRID and content keeps the modes the
        earlier ones carried. ``content`` is the digest of the default written.
        """
        existing = self._applied.get((lfdi, derp_path))
        if (
            existing is not None
            and existing.mrid == mrid
            and (content is None or existing.content is None or existing.content == content)
            and existing.modes is not None
            and modes is not None
        ):
            modes = existing.modes | modes
        self._applied[(lfdi, derp_path)] = _DdercEntry(
            mrid=mrid, primacy=primacy, modes=modes, content=content
        )

    def forget(self, lfdi: bytes, derp_path: str) -> None:
        """Forget what the default of ``derp_path`` applied to ``lfdi``.

        Called when the program no longer serves a default, so a record of its
        writes cannot hold back a lower-priority default or the same default
        when it returns.
        """
        self._applied.pop((lfdi, derp_path), None)

    def forget_modes(self, lfdi: bytes, derp_path: str, modes: frozenset[str]) -> None:
        """Drop ``modes`` from what the default of ``derp_path`` applied to ``lfdi``.

        Called when the server removes those values from the default. An entry
        left with no modes is dropped; one that recorded no modes is dropped
        too, since what it covered is unknown.
        """
        key = (lfdi, derp_path)
        entry = self._applied.get(key)
        if entry is None:
            return
        if entry.modes is None:
            del self._applied[key]
            return
        remaining = entry.modes - modes
        if remaining:
            entry.modes = remaining
        else:
            del self._applied[key]

    def clear_devices(self, lfdis: set[bytes]) -> None:
        """Clear all tracking state for a set of devices across all programs.

        Called when new events affect these devices, signalling that all
        DDERC state for them should be re-evaluated (including cross-program).
        """
        to_remove = [key for key in self._applied if key[0] in lfdis]
        for key in to_remove:
            del self._applied[key]

    def entries_for(
        self, lfdi: bytes
    ) -> list[tuple[str, bytes, int, bytes | None, frozenset[str] | None]]:
        """Return ``(derp_path, mrid, primacy, content, modes)`` per DDERC applied to ``lfdi``."""
        return [
            (path, entry.mrid, entry.primacy, entry.content, entry.modes)
            for (who, path), entry in self._applied.items()
            if who == lfdi
        ]

    def clear(self) -> None:
        """Clear all tracking state."""
        self._applied.clear()

    def __len__(self) -> int:
        return len(self._applied)
