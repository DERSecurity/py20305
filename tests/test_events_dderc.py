"""Tests for DdercTracker."""

from __future__ import annotations

from py20305.events.dderc import DdercTracker


class TestDdercTrackerShouldApply:
    """Tests for should_apply (used by fallback after event completion)."""

    def test_first_application_allowed(self):
        t = DdercTracker()
        assert t.should_apply(b"\x01" * 20, "/derp/1", primacy=5)

    def test_same_primacy_allowed(self):
        t = DdercTracker()
        t.record_application(b"\x01" * 20, "/derp/1", b"\xaa" * 16, primacy=5)
        assert t.should_apply(b"\x01" * 20, "/derp/1", primacy=5)

    def test_higher_priority_allowed(self):
        """Lower primacy number = higher priority."""
        t = DdercTracker()
        t.record_application(b"\x01" * 20, "/derp/1", b"\xaa" * 16, primacy=5)
        assert t.should_apply(b"\x01" * 20, "/derp/1", primacy=3)

    def test_lower_priority_blocked(self):
        t = DdercTracker()
        t.record_application(b"\x01" * 20, "/derp/1", b"\xaa" * 16, primacy=3)
        assert not t.should_apply(b"\x01" * 20, "/derp/1", primacy=5)

    def test_different_lfdi_independent(self):
        t = DdercTracker()
        t.record_application(b"\x01" * 20, "/derp/1", b"\xaa" * 16, primacy=0)
        assert t.should_apply(b"\x02" * 20, "/derp/1", primacy=5)

    def test_different_program_independent(self):
        """Fallback path treats different programs independently (no cross-program blocking)."""
        t = DdercTracker()
        t.record_application(b"\x01" * 20, "/derp/1", b"\xaa" * 16, primacy=0)
        assert t.should_apply(b"\x01" * 20, "/derp/2", primacy=5)


class TestDdercTrackerShouldApplyInitial:
    """Tests for should_apply_initial (used at startup/rediscovery)."""

    MRID_A = b"\xaa" * 16
    MRID_B = b"\xbb" * 16

    def test_first_application_allowed(self):
        t = DdercTracker()
        assert t.should_apply_initial(b"\x01" * 20, "/derp/1", self.MRID_A, primacy=5)

    def test_same_primacy_same_mrid_blocked(self):
        """Initial re-application of the same DDERC at same primacy is redundant and blocked."""
        t = DdercTracker()
        t.record_application(b"\x01" * 20, "/derp/1", self.MRID_A, primacy=5)
        assert not t.should_apply_initial(b"\x01" * 20, "/derp/1", self.MRID_A, primacy=5)

    def test_same_primacy_different_mrid_allowed(self):
        """A DDERC update on the same program (different mrid) must re-dispatch."""
        t = DdercTracker()
        t.record_application(b"\x01" * 20, "/derp/1", self.MRID_A, primacy=5)
        assert t.should_apply_initial(b"\x01" * 20, "/derp/1", self.MRID_B, primacy=5)

    def test_higher_priority_allowed(self):
        t = DdercTracker()
        t.record_application(b"\x01" * 20, "/derp/1", self.MRID_A, primacy=5)
        assert t.should_apply_initial(b"\x01" * 20, "/derp/1", self.MRID_A, primacy=3)

    def test_lower_priority_blocked(self):
        t = DdercTracker()
        t.record_application(b"\x01" * 20, "/derp/1", self.MRID_A, primacy=3)
        assert not t.should_apply_initial(b"\x01" * 20, "/derp/1", self.MRID_A, primacy=5)

    def test_cross_program_lower_priority_blocked(self):
        """Lower-priority program's DDERC blocked when higher-priority already applied."""
        t = DdercTracker()
        t.record_application(b"\x01" * 20, "/derp/1", self.MRID_A, primacy=0)
        assert not t.should_apply_initial(b"\x01" * 20, "/derp/2", self.MRID_B, primacy=5)

    def test_cross_program_a_mode_the_higher_priority_write_lacks_is_allowed(self):
        """IEEE 2030.5-2023 10.10.4.2.1 selects per mode: the other program still owns mode b."""
        t = DdercTracker()
        t.record_application(b"" * 20, "/derp/1", self.MRID_A, 0, frozenset({"a"}))
        assert t.should_apply_initial(b"" * 20, "/derp/2", self.MRID_B, 5, frozenset({"b"}))

    def test_cross_program_modes_all_applied_by_the_higher_priority_write_are_blocked(self):
        t = DdercTracker()
        t.record_application(b"" * 20, "/derp/1", self.MRID_A, 0, frozenset({"a", "b"}))
        assert not t.should_apply_initial(
            b"" * 20, "/derp/2", self.MRID_B, 5, frozenset({"a"})
        )

    def test_cross_program_unrecorded_modes_block_the_whole_default(self):
        t = DdercTracker()
        t.record_application(b"" * 20, "/derp/1", self.MRID_A, 0)
        assert not t.should_apply_initial(
            b"" * 20, "/derp/2", self.MRID_B, 5, frozenset({"b"})
        )

    def test_cross_program_higher_priority_allowed(self):
        """Higher-priority program's DDERC allowed even when lower-priority already applied."""
        t = DdercTracker()
        t.record_application(b"\x01" * 20, "/derp/1", self.MRID_A, primacy=5)
        assert t.should_apply_initial(b"\x01" * 20, "/derp/2", self.MRID_B, primacy=0)

    def test_cross_program_equal_primacy_allowed(self):
        """Equal-primacy program's DDERC is not blocked cross-program."""
        t = DdercTracker()
        t.record_application(b"\x01" * 20, "/derp/1", self.MRID_A, primacy=3)
        assert t.should_apply_initial(b"\x01" * 20, "/derp/2", self.MRID_B, primacy=3)

    def test_different_lfdi_independent(self):
        t = DdercTracker()
        t.record_application(b"\x01" * 20, "/derp/1", self.MRID_A, primacy=0)
        assert t.should_apply_initial(b"\x02" * 20, "/derp/1", self.MRID_A, primacy=5)


class TestDdercTrackerRecordAndClear:
    def test_record_updates_entry(self):
        t = DdercTracker()
        t.record_application(b"\x01" * 20, "/derp/1", b"\xaa" * 16, primacy=0)
        t.record_application(b"\x01" * 20, "/derp/1", b"\xbb" * 16, primacy=5)
        # Now primacy=5 is recorded, so primacy=10 should be blocked
        assert not t.should_apply(b"\x01" * 20, "/derp/1", primacy=10)
        # But primacy=5 should still be allowed
        assert t.should_apply(b"\x01" * 20, "/derp/1", primacy=5)

    def test_clear(self):
        t = DdercTracker()
        t.record_application(b"\x01" * 20, "/derp/1", b"\xaa" * 16, primacy=0)
        assert len(t) == 1
        t.clear()
        assert len(t) == 0
        assert t.should_apply(b"\x01" * 20, "/derp/1", primacy=5)

    def test_clear_devices_removes_matching_lfdis(self):
        """clear_devices removes all entries for the given LFDIs across programs."""
        t = DdercTracker()
        lfdi_a = b"\x01" * 20
        lfdi_b = b"\x02" * 20
        t.record_application(lfdi_a, "/derp/1", b"\xaa" * 16, primacy=0)
        t.record_application(lfdi_a, "/derp/2", b"\xbb" * 16, primacy=3)
        t.record_application(lfdi_b, "/derp/1", b"\xcc" * 16, primacy=0)
        assert len(t) == 3

        t.clear_devices({lfdi_a})

        assert len(t) == 1
        # lfdi_a entries cleared — should_apply_initial allows re-application
        assert t.should_apply_initial(lfdi_a, "/derp/1", b"\xaa" * 16, primacy=0)
        assert t.should_apply_initial(lfdi_a, "/derp/2", b"\xbb" * 16, primacy=3)
        # lfdi_b entry still intact — same-primacy blocked when mrid matches
        assert not t.should_apply_initial(lfdi_b, "/derp/1", b"\xcc" * 16, primacy=0)

    def test_clear_devices_no_match_is_noop(self):
        t = DdercTracker()
        t.record_application(b"\x01" * 20, "/derp/1", b"\xaa" * 16, primacy=0)
        t.clear_devices({b"\xff" * 20})
        assert len(t) == 1

    def test_clear_devices_multiple_lfdis(self):
        t = DdercTracker()
        lfdi_a = b"\x01" * 20
        lfdi_b = b"\x02" * 20
        lfdi_c = b"\x03" * 20
        t.record_application(lfdi_a, "/derp/1", b"\xaa" * 16, primacy=0)
        t.record_application(lfdi_b, "/derp/1", b"\xbb" * 16, primacy=0)
        t.record_application(lfdi_c, "/derp/1", b"\xcc" * 16, primacy=0)

        t.clear_devices({lfdi_a, lfdi_b})

        assert len(t) == 1
        assert t.should_apply_initial(lfdi_a, "/derp/1", b"\xaa" * 16, primacy=0)
        assert t.should_apply_initial(lfdi_b, "/derp/1", b"\xbb" * 16, primacy=0)
        assert not t.should_apply_initial(lfdi_c, "/derp/1", b"\xcc" * 16, primacy=0)


class TestInitialModes:
    """The same default is written again when it carries a mode the earlier writes did not."""

    LFDI = b"\x01" * 20
    MRID = b"\xaa" * 16

    def test_a_freed_mode_is_written_again(self):
        t = DdercTracker()
        t.record_application(self.LFDI, "/derp/1", self.MRID, 5, frozenset({"a"}))
        assert t.should_apply_initial(self.LFDI, "/derp/1", self.MRID, 5, frozenset({"a", "b"}))

    def test_modes_already_written_are_not_written_again(self):
        t = DdercTracker()
        t.record_application(self.LFDI, "/derp/1", self.MRID, 5, frozenset({"a", "b"}))
        assert not t.should_apply_initial(self.LFDI, "/derp/1", self.MRID, 5, frozenset({"a"}))

    def test_earlier_writes_of_one_default_add_up(self):
        t = DdercTracker()
        t.record_application(self.LFDI, "/derp/1", self.MRID, 5, frozenset({"a"}))
        t.record_application(self.LFDI, "/derp/1", self.MRID, 5, frozenset({"b"}))
        assert not t.should_apply_initial(self.LFDI, "/derp/1", self.MRID, 5, frozenset({"a", "b"}))

    def test_a_new_mrid_replaces_the_recorded_modes(self):
        t = DdercTracker()
        t.record_application(self.LFDI, "/derp/1", self.MRID, 5, frozenset({"a", "b"}))
        t.record_application(self.LFDI, "/derp/1", b"\xbb" * 16, 5, frozenset({"a"}))
        assert t.should_apply_initial(self.LFDI, "/derp/1", b"\xbb" * 16, 5, frozenset({"b"}))

    def test_without_modes_to_compare_only_the_mrid_decides(self):
        t = DdercTracker()
        t.record_application(self.LFDI, "/derp/1", self.MRID, 5, frozenset({"a"}))
        assert not t.should_apply_initial(self.LFDI, "/derp/1", self.MRID, 5)


class TestInitialContent:
    """A default modified in place keeps its mRID, so its content decides."""

    LFDI = b"\x01" * 20
    MRID = b"\xaa" * 16

    def test_a_default_whose_content_changes_under_the_same_mrid_is_written_again(self):
        t = DdercTracker()
        t.record_application(self.LFDI, "/derp/1", self.MRID, 5, content=b"old")
        assert t.should_apply_initial(self.LFDI, "/derp/1", self.MRID, 5, content=b"new")

    def test_a_default_with_unchanged_content_is_not_written_again(self):
        t = DdercTracker()
        t.record_application(self.LFDI, "/derp/1", self.MRID, 5, content=b"same")
        assert not t.should_apply_initial(self.LFDI, "/derp/1", self.MRID, 5, content=b"same")

    def test_new_content_does_not_keep_the_modes_written_with_the_old_content(self):
        t = DdercTracker()
        t.record_application(self.LFDI, "/derp/1", self.MRID, 5, frozenset({"a"}), b"old")
        t.record_application(self.LFDI, "/derp/1", self.MRID, 5, frozenset({"b"}), b"new")
        assert t.should_apply_initial(self.LFDI, "/derp/1", self.MRID, 5, frozenset({"a"}), b"new")

    def test_a_default_restored_without_a_digest_is_written_once_when_a_digest_is_given(self):
        """A default restored from an older saved state has no digest or modes.

        It is written once, then the recorded digest stops further writes.
        """
        t = DdercTracker()
        t.record_application(self.LFDI, "/derp/1", self.MRID, 5)
        assert t.should_apply_initial(self.LFDI, "/derp/1", self.MRID, 5, content=b"new")
        t.record_application(self.LFDI, "/derp/1", self.MRID, 5, content=b"new")
        assert not t.should_apply_initial(self.LFDI, "/derp/1", self.MRID, 5, content=b"new")


class TestRestoredModes:
    """A default handed over keeps the modes it wrote, or records them once."""

    LFDI = b"\x01" * 20
    MRID = b"\xaa" * 16

    def test_entries_report_the_modes_each_default_wrote(self):
        t = DdercTracker()
        t.record_application(self.LFDI, "/derp/1", self.MRID, 5, frozenset({"a"}), b"c")
        assert t.entries_for(self.LFDI) == [("/derp/1", self.MRID, 5, b"c", frozenset({"a"}))]

    def test_a_default_restored_without_modes_is_written_once_to_record_them(self):
        t = DdercTracker()
        t.record_application(self.LFDI, "/derp/1", self.MRID, 5, content=b"c")
        assert t.should_apply_initial(self.LFDI, "/derp/1", self.MRID, 5, frozenset({"a"}), b"c")
        t.record_application(self.LFDI, "/derp/1", self.MRID, 5, frozenset({"a"}), b"c")
        assert not t.should_apply_initial(
            self.LFDI, "/derp/1", self.MRID, 5, frozenset({"a"}), b"c"
        )

    def test_a_restored_higher_priority_default_lets_a_disjoint_lower_one_through(self):
        """The higher-priority default keeps its modes, so the cross-program check passes."""
        t = DdercTracker()
        t.record_application(self.LFDI, "/derp/high", self.MRID, 1, frozenset({"a"}), b"h")
        assert t.should_apply_initial(
            self.LFDI, "/derp/low", b"\xbb" * 16, 5, frozenset({"b"}), b"l"
        )
