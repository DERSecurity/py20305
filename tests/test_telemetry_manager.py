"""Tests for TelemetryManager."""

from __future__ import annotations

import logging
import re
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from py20305.client.errors import Sep2ConnectionError, Sep2ProtocolError
from py20305.client.timebase import ServerTimebase
from py20305.connectors.base import BaseConnector, ConnectorConnectionError, Reading
from py20305.connectors.reading import reading_identity
from py20305.models.sep import (
    MirrorUsagePoint,
    MirrorUsagePointList,
    MRidtype,
    RoleFlagsType,
    ServiceKind,
)
from py20305.readings import DirectConnectorSource, Quality
from py20305.server_profile import Edition, ServerProfile
from py20305.telemetry.manager import DeviceTelemetryState, TelemetryManager
from py20305.telemetry.mup import mup_mrid
from tests.legacy_readings import KEYS, readings_from

#: The identity a connector declares for system real power.
DECLARED_W = reading_identity(readings_from({"W": 1.0})[0])

SAMPLE_LFDI = "1234567890abcdef1234567890abcdef12345678"
MUP_LIST_HREF = "/mup"


@pytest.fixture
def mock_client():
    """Mock Sep2Client."""
    client = AsyncMock()
    client.profile = ServerProfile(base=Edition.E2023)
    client.post = AsyncMock(return_value="/mup/device1")
    client.post_bytes = AsyncMock(return_value="/mup/device1")
    client.put_bytes = AsyncMock(return_value=204)
    client.get_list = AsyncMock(return_value=[])
    return client


@pytest.fixture
def mock_connector():
    """Mock connector with monitoring data."""
    connector = AsyncMock(spec=BaseConnector)
    connector.fetch_monitoring = AsyncMock(
        return_value=readings_from(
            {
                "W": 1000.0,
                "Var": 200.0,
                "Hz": 60.0,
                "V": 240.0,
                "PF": 0.98,
                "VA": 1020.0,
                "A": 4.25,
            }
        )
    )
    connector.fetch_status = AsyncMock(
        return_value={
            "alarmStatus": 0,
            "genConnectStatus": {"dateTime": 1700000000, "value": 1},
            "inverterStatus": {"dateTime": 1700000000, "value": 3},
            "readingTime": 1700000000,
        }
    )
    connector.fetch_availability = AsyncMock(
        return_value={
            "availabilityDuration": 86400,
            "readingTime": 1700000000,
            "statWAvail": {"value": 10000, "multiplier": 0},
        }
    )
    return connector


@pytest.fixture
def connector_resolver(mock_connector):
    """Async connector resolver that returns the mock.

    Async signature is required: TelemetryManager offloads
    first-touch construction to a worker via ``aresolve``.
    """

    async def resolver(lfdi: str) -> BaseConnector:
        return mock_connector

    return resolver


@pytest.fixture
def manager(mock_client, connector_resolver):
    """TelemetryManager instance."""
    return TelemetryManager(mock_client, MUP_LIST_HREF, connector_resolver)


class TestDeviceTelemetryState:
    """Tests for DeviceTelemetryState dataclass."""

    def test_default_values(self):
        state = DeviceTelemetryState(lfdi=SAMPLE_LFDI)
        assert state.lfdi == SAMPLE_LFDI
        assert state.mup_posted is False
        assert state.mup_href is None
        assert state.post_rate == 300
        assert state.log_event_list_href is None
        assert state.der_availability_href is None
        assert state.log_event_id_counter == 0


class TestTelemetryManagerInit:
    """Tests for TelemetryManager initialization."""

    def test_init(self, mock_client, connector_resolver):
        manager = TelemetryManager(mock_client, MUP_LIST_HREF, connector_resolver)
        # Held behind a callable now, so a rediscovered path is picked up
        # rather than snapshotted at construction.
        assert manager._mup_list_href_source() == MUP_LIST_HREF
        assert manager.active_devices == []


class TestStartMetering:
    """Tests for start_metering."""

    @pytest.mark.asyncio
    async def test_starts_polling(self, manager):
        manager.start_metering(SAMPLE_LFDI, post_rate=300)

        assert SAMPLE_LFDI.lower() in manager.active_devices
        assert f"metering_{SAMPLE_LFDI.lower()}" in manager._scheduler.active_keys

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_lfdi_normalized_to_lowercase(self, manager):
        manager.start_metering(SAMPLE_LFDI.upper(), post_rate=300)

        assert SAMPLE_LFDI.lower() in manager.active_devices

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_creates_device_state(self, manager):
        manager.start_metering(SAMPLE_LFDI, post_rate=600)

        state = manager.get_device_state(SAMPLE_LFDI)
        assert state is not None
        assert state.post_rate == 600
        assert state.mup_posted is False

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_stores_hrefs(self, manager):
        manager.start_metering(
            SAMPLE_LFDI,
            post_rate=300,
            log_event_list_href="/edev/1/log",
            der_availability_href="/der/1/avail",
        )

        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.log_event_list_href == "/edev/1/log"
        assert state.der_availability_href == "/der/1/avail"

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_cleanup_on_shutdown(self, manager):
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager.shutdown()

        assert manager.active_devices == []


class TestMeteringCycle:
    """Tests for the metering cycle."""

    @pytest.mark.asyncio
    async def test_first_cycle_posts_mup(self, manager, mock_client, mock_connector):
        manager.start_metering(SAMPLE_LFDI, post_rate=300)

        # Manually trigger the cycle
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        # Should have posted to MUP list
        mock_client.post_bytes.assert_called_once()
        call_args = mock_client.post_bytes.call_args
        assert call_args[0][0] == MUP_LIST_HREF

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_first_cycle_does_not_post_readings(self, manager, mock_client, mock_connector):
        manager.start_metering(SAMPLE_LFDI, post_rate=300)

        await manager._metering_cycle(SAMPLE_LFDI.lower())

        # Only one call (MUP), not readings
        assert mock_client.post_bytes.call_count == 1

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_second_cycle_posts_readings(self, manager, mock_client, mock_connector):
        manager.start_metering(SAMPLE_LFDI, post_rate=300)

        # First cycle: posts MUP
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        # Second cycle: posts readings
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        assert mock_client.post_bytes.call_count == 2
        # Second call should be to the MUP location
        second_call = mock_client.post_bytes.call_args_list[1]
        assert second_call[0][0] == "/mup/device1"

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_stores_mup_location_from_response(self, manager, mock_client, mock_connector):
        mock_client.post_bytes.return_value = "/mup/my-device-123"
        manager.start_metering(SAMPLE_LFDI, post_rate=300)

        await manager._metering_cycle(SAMPLE_LFDI.lower())

        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.mup_href == "/mup/my-device-123"

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_handles_no_location_header(self, manager, mock_client, mock_connector):
        mock_client.post_bytes.return_value = None
        manager.start_metering(SAMPLE_LFDI, post_rate=300)

        await manager._metering_cycle(SAMPLE_LFDI.lower())

        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.mup_posted is True
        assert state.mup_href is None

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_readback_post_rate(self, manager, mock_client, mock_connector):
        """IEEE B.17.1: server-preferred postRate is adopted after MUP POST."""
        server_mup = MagicMock()
        server_mup.post_rate = 600
        mock_client.get = AsyncMock(return_value=server_mup)

        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.post_rate == 600

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_readback_post_rate_unchanged(self, manager, mock_client, mock_connector):
        """postRate not updated when server returns same value."""
        server_mup = MagicMock()
        server_mup.post_rate = 300
        mock_client.get = AsyncMock(return_value=server_mup)

        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.post_rate == 300

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_readback_post_rate_failure_ignored(self, manager, mock_client, mock_connector):
        """Readback failure should not prevent MUP from being recorded."""
        mock_client.get = AsyncMock(side_effect=Exception("network error"))

        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.mup_posted is True
        assert state.post_rate == 300  # Unchanged

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_readback_post_rate_retunes_schedule_and_acquisition(
        self, manager, mock_client, mock_connector
    ):
        """The adopted postRate drives the posting loop, not just the state."""
        server_mup = MagicMock()
        server_mup.post_rate = 30
        mock_client.get = AsyncMock(return_value=server_mup)

        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        with (
            patch.object(manager._scheduler, "set_interval") as set_interval,
            patch.object(manager._source, "declare") as declare,
        ):
            await manager._metering_cycle(SAMPLE_LFDI.lower())

        set_interval.assert_called_once_with(f"metering_{SAMPLE_LFDI.lower()}", 30)
        declare.assert_called_once_with(SAMPLE_LFDI.lower(), 30.0)

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_readback_post_rate_is_floored(
        self, manager, mock_client, mock_connector, caplog
    ):
        """The adopted rate sets how often the device is read; 1 s is not taken as given."""
        server_mup = MagicMock()
        server_mup.post_rate = 1
        mock_client.get = AsyncMock(return_value=server_mup)

        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        with (
            caplog.at_level(logging.WARNING),
            patch.object(manager._scheduler, "set_interval") as set_interval,
        ):
            await manager._metering_cycle(SAMPLE_LFDI.lower())

        assert manager.get_device_state(SAMPLE_LFDI).post_rate == 30
        set_interval.assert_called_once_with(f"metering_{SAMPLE_LFDI.lower()}", 30)
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("postRate" in m for m in warnings)

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_readback_echo_of_a_fast_client_rate_is_kept(
        self, manager, mock_client, mock_connector, caplog
    ):
        """A server echoing the client's own sub-minimum rate is agreeing with it."""
        server_mup = MagicMock()
        server_mup.post_rate = 5
        mock_client.get = AsyncMock(return_value=server_mup)

        manager.start_metering(SAMPLE_LFDI, post_rate=5)
        with (
            caplog.at_level(logging.WARNING),
            patch.object(manager._scheduler, "set_interval") as set_interval,
        ):
            await manager._metering_cycle(SAMPLE_LFDI.lower())

        assert manager.get_device_state(SAMPLE_LFDI).post_rate == 5
        set_interval.assert_not_called()
        assert not [r for r in caplog.records if "postRate" in r.getMessage()]

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_readback_never_faster_than_the_client_chose(
        self, manager, mock_client, mock_connector
    ):
        """Below the client's own sub-minimum rate, the client's rate is the floor."""
        server_mup = MagicMock()
        server_mup.post_rate = 3
        mock_client.get = AsyncMock(return_value=server_mup)

        manager.start_metering(SAMPLE_LFDI, post_rate=5)
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        assert manager.get_device_state(SAMPLE_LFDI).post_rate == 5

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_readback_non_positive_post_rate_ignored(
        self, manager, mock_client, mock_connector
    ):
        """A postRate of 0 would spin the loop; keep the current rate."""
        server_mup = MagicMock()
        server_mup.post_rate = 0
        mock_client.get = AsyncMock(return_value=server_mup)

        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        assert manager.get_device_state(SAMPLE_LFDI).post_rate == 300

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_restart_keeps_server_post_rate(self, manager, mock_client, mock_connector):
        """A start_metering re-call does not fall back to the caller's rate.

        The MUP is not re-POSTed on a re-call, so its postRate is not read back
        again; the rate adopted the first time has to carry over.
        """
        server_mup = MagicMock()
        server_mup.post_rate = 30
        mock_client.get = AsyncMock(return_value=server_mup)

        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        with patch.object(manager._scheduler, "schedule") as schedule:
            manager.start_metering(SAMPLE_LFDI, post_rate=300)

        assert manager.get_device_state(SAMPLE_LFDI).post_rate == 30
        assert schedule.call_args[0][1] == 30

        await manager.shutdown()


class TestMupDiscovery:
    """Tests for MUP href discovery."""

    @pytest.mark.asyncio
    async def test_discovers_mup_from_server_list(self, manager, mock_client, mock_connector):
        # Setup: MUP was posted but no location returned
        mock_client.post_bytes.return_value = None
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        # Setup discovery response
        mup = MagicMock()
        mup.device_lfdi = bytes.fromhex(SAMPLE_LFDI)
        mup.m_rid.value = mup_mrid(SAMPLE_LFDI)
        mup.href = "/mup/discovered-123"
        mup_list = MagicMock(spec=MirrorUsagePointList)
        mup_list.mirror_usage_point = [mup]
        mock_client.get_list.return_value = [mup_list]

        # Second cycle should discover the href
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.mup_href == "/mup/discovered-123"

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_discovery_handles_empty_list(self, manager, mock_client, mock_connector):
        mock_client.post_bytes.return_value = None
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        mup_list = MagicMock(spec=MirrorUsagePointList)
        mup_list.mirror_usage_point = []
        mock_client.get_list.return_value = [mup_list]

        # Should not raise
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        await manager.shutdown()


class Test404Recovery:
    """Tests for 404 response handling."""

    @pytest.mark.asyncio
    async def test_404_resets_mup_state(self, manager, mock_client, mock_connector):
        manager.start_metering(SAMPLE_LFDI, post_rate=300)

        # First cycle: posts MUP
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.mup_posted is True
        assert state.mup_href == "/mup/device1"

        # Simulate 404 on readings POST
        mock_client.post_bytes.side_effect = Sep2ProtocolError("Not found", 404)
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        # State should be reset
        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.mup_posted is False
        assert state.mup_href is None

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_404_allows_mup_recreation(self, manager, mock_client, mock_connector):
        manager.start_metering(SAMPLE_LFDI, post_rate=300)

        # First cycle: posts MUP
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        # Second cycle: 404
        mock_client.post_bytes.side_effect = Sep2ProtocolError("Not found", 404)
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        # Third cycle: should post MUP again (not readings)
        mock_client.post_bytes.side_effect = None
        mock_client.post_bytes.return_value = "/mup/new-device"
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.mup_posted is True
        assert state.mup_href == "/mup/new-device"

        await manager.shutdown()


class Test400Recovery:
    """Tests for 400 Bad Request response handling.

    a server's IEEE 2030.5-2023 §10.11.3 Rule h.3 enforcement on
    POST /mup/{N} produces 400 in two recoverable scenarios:

    1. Version skew (server upgraded ahead of an aggregator still using
       unstable / timestamp-baked mRIDs).
    2. Server-side state loss where /upt/{N}/mr was wiped but /mup/{N}
       survived.

    Both recover via re-POST /mup -- the same recovery path as 404. So
    the 400 branch resets ``mup_posted`` / ``mup_href`` and the next
    cycle re-creates the MUP from scratch, just like the 404 branch.
    """

    @pytest.mark.asyncio
    async def test_400_resets_mup_state(self, manager, mock_client, mock_connector):
        manager.start_metering(SAMPLE_LFDI, post_rate=300)

        # First cycle: posts MUP successfully.
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.mup_posted is True
        assert state.mup_href == "/mup/device1"

        # Second cycle: server rejects readings POST with the Rule h.3
        # 400 message a server emits on a non-matching mRID without
        # ReadingType.
        mock_client.post_bytes.side_effect = Sep2ProtocolError(
            "MirrorMeterReading <mrid> has no readingType and "
            "doesn't match a prior MirrorMeterReading",
            400,
        )
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.mup_posted is False
        assert state.mup_href is None
        # And the device is NOT marked as blocked -- 400 is recoverable,
        # unlike 403 (Rule e creator mismatch). The next cycle will
        # re-POST /mup, not skip silently.
        assert state.telemetry_blocked is False

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_400_allows_mup_recreation(self, manager, mock_client, mock_connector):
        """After a 400 reset, the next cycle re-creates the MUP and the
        cycle after that posts readings again -- end-to-end recovery."""
        manager.start_metering(SAMPLE_LFDI, post_rate=300)

        # Cycle 1: posts MUP.
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        # Cycle 2: 400 on readings -> resets state.
        mock_client.post_bytes.side_effect = Sep2ProtocolError(
            "doesn't match a prior MirrorMeterReading", 400
        )
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        # Cycle 3: should POST MUP again (not readings).
        mock_client.post_bytes.side_effect = None
        mock_client.post_bytes.return_value = "/mup/recreated"
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.mup_posted is True
        assert state.mup_href == "/mup/recreated"

        await manager.shutdown()


class TestErrorHandling:
    """Tests for error handling."""

    @pytest.mark.asyncio
    async def test_handles_connector_error(self, manager, mock_client, mock_connector):
        mock_connector.fetch_monitoring.side_effect = RuntimeError("Connection failed")
        manager.start_metering(SAMPLE_LFDI, post_rate=300)

        # Should not raise
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        # MUP should not be posted
        mock_client.post_bytes.assert_not_called()

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_handles_post_error(self, manager, mock_client, mock_connector):
        mock_client.post_bytes.side_effect = Sep2ProtocolError("Server error", 500)
        manager.start_metering(SAMPLE_LFDI, post_rate=300)

        # Should not raise
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        # State should not be marked as posted
        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.mup_posted is False

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_handles_unknown_device(self, manager):
        # Cycle for device that was never started
        await manager._metering_cycle("unknown_device")
        # Should not raise

    @pytest.mark.asyncio
    async def test_2018_schema_400_carries_compat_hint(self, monkeypatch, manager, mock_client):
        """A 400 from a 2030.5-2018 server should append a "try
        server.schema.base: 2018" suffix to the operator-facing message
        so the operator can act on it from the UI."""
        from py20305 import diagnostics
        from py20305.diagnostics import DiagnosticsStore

        fresh = DiagnosticsStore()
        monkeypatch.setattr(diagnostics, "_store", fresh)

        mock_client.profile = ServerProfile(base=Edition.E2023)
        mock_client.post_bytes.side_effect = Sep2ProtocolError(
            "POST /mup returned 400: 'schemaVer' attribute is not declared.",
            400,
        )
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        warnings = fresh.snapshot()["warnings"]
        mup_warnings = [w for w in warnings if w["details"].get("op") == "mup_post"]
        assert len(mup_warnings) == 1
        assert "server.schema.base: 2018" in mup_warnings[0]["message"]

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_non_2018_400_omits_compat_hint(self, monkeypatch, manager, mock_client):
        """A generic 4xx that doesn't match the 2018 signature must NOT
        suggest a 2018 base -- false positives would send the
        operator chasing the wrong fix."""
        from py20305 import diagnostics
        from py20305.diagnostics import DiagnosticsStore

        fresh = DiagnosticsStore()
        monkeypatch.setattr(diagnostics, "_store", fresh)

        mock_client.profile = ServerProfile(base=Edition.E2023)
        mock_client.post_bytes.side_effect = Sep2ProtocolError(
            "POST /mup returned 400: payload too large", 400
        )
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        warnings = fresh.snapshot()["warnings"]
        mup_warnings = [w for w in warnings if w["details"].get("op") == "mup_post"]
        assert len(mup_warnings) == 1
        assert "server.schema.base" not in mup_warnings[0]["message"]

        await manager.shutdown()


class Test403RuleEBlocking:
    """A 403 from the server (enforcing IEEE 2030.5-2023
    §10.11.3 Rule e -- only the MUP creator may POST to it) is unrecoverable
    by retry. The aggregator must mark the device as blocked, surface the
    failure to the operator at error level, and stop retrying so the server
    isn't hammered every cycle."""

    @pytest.mark.asyncio
    async def test_403_on_readings_marks_state_blocked(
        self, monkeypatch, manager, mock_client, mock_connector
    ):
        from py20305 import diagnostics
        from py20305.diagnostics import DiagnosticsStore

        fresh = DiagnosticsStore()
        monkeypatch.setattr(diagnostics, "_store", fresh)

        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        # First cycle creates the MUP successfully.
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.mup_posted is True
        assert state.telemetry_blocked is False

        # Second cycle: server enforces Rule e and rejects the readings POST.
        mock_client.post_bytes.side_effect = Sep2ProtocolError(
            "Only the creator of /mup/1 may POST to it", 403
        )
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.telemetry_blocked is True
        assert state.blocked_reason is not None
        assert "Rule e" in state.blocked_reason

        # The 403 surfaced as an error-level diagnostic, not a warning, so
        # operators see it as actionable rather than buried among transient
        # failures.
        errors = fresh.snapshot()["errors"]
        rule_e = [e for e in errors if e["details"].get("op") == "readings_post"]
        assert len(rule_e) == 1
        assert rule_e[0]["details"]["status_code"] == 403
        assert "Rule e" in rule_e[0]["message"]

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_blocked_state_skips_subsequent_cycles(
        self, monkeypatch, manager, mock_client, mock_connector
    ):
        """Once blocked, subsequent metering cycles must NOT attempt
        another POST. Otherwise the server gets hammered every cycle and
        the operator sees a flood of duplicate diagnostics."""
        from py20305 import diagnostics
        from py20305.diagnostics import DiagnosticsStore

        fresh = DiagnosticsStore()
        monkeypatch.setattr(diagnostics, "_store", fresh)

        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        # Cycle 1: create MUP (success).
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        # Cycle 2: server returns 403 -> blocked.
        mock_client.post_bytes.side_effect = Sep2ProtocolError("Forbidden", 403)
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        # Reset the post counter; cycles after the block must not call it.
        mock_client.post_bytes.reset_mock()
        mock_client.post_bytes.side_effect = None

        # Cycles 3 and 4: still blocked.
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        mock_client.post_bytes.assert_not_called()

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_403_on_initial_mup_post_blocks_too(
        self, monkeypatch, manager, mock_client, mock_connector
    ):
        """If the very first POST /mup returns 403 (the body's mRID is
        already owned by a different LFDI on the server), the same blocked
        semantics apply -- retry can't help."""
        from py20305 import diagnostics
        from py20305.diagnostics import DiagnosticsStore

        fresh = DiagnosticsStore()
        monkeypatch.setattr(diagnostics, "_store", fresh)

        mock_client.post_bytes.side_effect = Sep2ProtocolError(
            "mRID already owned by a different LFDI", 403
        )
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.telemetry_blocked is True
        assert state.mup_posted is False  # never reached "posted" state

        errors = fresh.snapshot()["errors"]
        rule_e = [e for e in errors if e["details"].get("op") == "mup_post"]
        assert len(rule_e) == 1
        assert rule_e[0]["details"]["status_code"] == 403

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_restart_metering_clears_blocked_state(
        self, monkeypatch, manager, mock_client, mock_connector
    ):
        """``stop_metering`` followed by ``start_metering`` constructs a
        fresh DeviceTelemetryState, which clears the blocked flag. This
        is the documented way for an operator to recover after fixing
        the server-side identity issue."""
        from py20305 import diagnostics
        from py20305.diagnostics import DiagnosticsStore

        fresh = DiagnosticsStore()
        monkeypatch.setattr(diagnostics, "_store", fresh)

        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())  # create MUP
        mock_client.post_bytes.side_effect = Sep2ProtocolError("Forbidden", 403)
        await manager._metering_cycle(SAMPLE_LFDI.lower())  # 403 -> blocked
        assert manager.get_device_state(SAMPLE_LFDI).telemetry_blocked is True

        # Operator clears the server-side issue and restarts metering.
        manager.stop_metering(SAMPLE_LFDI)
        manager.start_metering(SAMPLE_LFDI, post_rate=300)

        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.telemetry_blocked is False
        assert state.blocked_reason is None

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_idempotent_start_metering_preserves_block(
        self, monkeypatch, manager, mock_client, mock_connector
    ):
        """A bare ``start_metering`` re-call (no ``stop_metering`` first)
        must NOT silently clear the block -- otherwise a config reload
        or an idempotent ``Aggregator.start_device_telemetry`` re-run for
        an already-started device would resume hammering the unaccepting
        server. The carry-over in ``start_metering`` mirrors the existing
        treatment of ``mup_posted`` / ``mup_href``."""
        from py20305 import diagnostics
        from py20305.diagnostics import DiagnosticsStore

        fresh = DiagnosticsStore()
        monkeypatch.setattr(diagnostics, "_store", fresh)

        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())  # create MUP
        mock_client.post_bytes.side_effect = Sep2ProtocolError("Forbidden", 403)
        await manager._metering_cycle(SAMPLE_LFDI.lower())  # 403 -> blocked

        blocked_before = manager.get_device_state(SAMPLE_LFDI)
        assert blocked_before.telemetry_blocked is True
        assert blocked_before.blocked_reason is not None
        original_reason = blocked_before.blocked_reason

        # Re-call start_metering for the same device (no stop_metering first).
        manager.start_metering(SAMPLE_LFDI, post_rate=300)

        state_after = manager.get_device_state(SAMPLE_LFDI)
        assert state_after.telemetry_blocked is True
        assert state_after.blocked_reason == original_reason

        # And the next cycle still skips the POST (the block is honoured).
        mock_client.post_bytes.reset_mock()
        mock_client.post_bytes.side_effect = None
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        mock_client.post_bytes.assert_not_called()

        await manager.shutdown()


class TestShutdown:
    """Tests for shutdown behavior."""

    @pytest.mark.asyncio
    async def test_shutdown_cancels_all_tasks(self, manager):
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        manager.start_metering("abcd" * 10, post_rate=300)

        await manager.shutdown()

        assert manager.active_devices == []
        assert manager._scheduler.active_keys == []

    @pytest.mark.asyncio
    async def test_shutdown_idempotent(self, manager):
        manager.start_metering(SAMPLE_LFDI, post_rate=300)

        await manager.shutdown()
        await manager.shutdown()  # Should not raise


class TestStopMetering:
    """Tests for stop_metering."""

    @pytest.mark.asyncio
    async def test_removes_device(self, manager):
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        manager.stop_metering(SAMPLE_LFDI)

        assert manager.get_device_state(SAMPLE_LFDI) is None

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_stop_nonexistent_device_no_error(self, manager):
        # Should not raise
        manager.stop_metering("nonexistent")

        await manager.shutdown()


class TestLogEventPosting:
    """Tests for LogEvent POST in metering cycle."""

    @pytest.mark.asyncio
    async def test_posts_log_event_when_alarm_nonzero(self, manager, mock_client, mock_connector):
        mock_connector.fetch_status.return_value = {"alarmStatus": 1}

        manager.start_metering(
            SAMPLE_LFDI,
            post_rate=300,
            log_event_list_href="/edev/1/log",
        )

        await manager._metering_cycle(SAMPLE_LFDI.lower())

        # Should have posted MUP + LogEvent = 2 post_bytes calls
        assert mock_client.post_bytes.call_count == 2
        log_call = mock_client.post_bytes.call_args_list[1]
        assert log_call[0][0] == "/edev/1/log"

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_no_log_event_when_alarm_zero(self, manager, mock_client, mock_connector):
        mock_connector.fetch_status.return_value = {"alarmStatus": 0}

        manager.start_metering(
            SAMPLE_LFDI,
            post_rate=300,
            log_event_list_href="/edev/1/log",
        )

        await manager._metering_cycle(SAMPLE_LFDI.lower())

        # Only MUP post
        assert mock_client.post_bytes.call_count == 1

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_no_log_event_when_href_none(self, manager, mock_client, mock_connector):
        mock_connector.fetch_status.return_value = {"alarmStatus": 5}

        manager.start_metering(SAMPLE_LFDI, post_rate=300)

        await manager._metering_cycle(SAMPLE_LFDI.lower())

        # Only MUP post (no log event since no href)
        assert mock_client.post_bytes.call_count == 1
        mock_connector.fetch_status.assert_not_called()

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_log_event_id_increments(self, manager, mock_client, mock_connector):
        mock_connector.fetch_status.return_value = {"alarmStatus": 3}

        manager.start_metering(
            SAMPLE_LFDI,
            post_rate=300,
            log_event_list_href="/edev/1/log",
        )

        await manager._metering_cycle(SAMPLE_LFDI.lower())
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.log_event_id_counter == 2

        await manager.shutdown()


class TestDerAvailabilityPut:
    """Tests for DERAvailability PUT in metering cycle."""

    @pytest.mark.asyncio
    async def test_puts_availability_when_href_present(self, manager, mock_client, mock_connector):
        manager.start_metering(
            SAMPLE_LFDI,
            post_rate=300,
            der_availability_href="/der/1/avail",
        )

        await manager._metering_cycle(SAMPLE_LFDI.lower())

        mock_client.put_bytes.assert_called_once()
        put_call = mock_client.put_bytes.call_args
        assert put_call[0][0] == "/der/1/avail"
        assert isinstance(put_call[0][1], bytes)

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_skips_availability_when_no_href(self, manager, mock_client, mock_connector):
        manager.start_metering(SAMPLE_LFDI, post_rate=300)

        await manager._metering_cycle(SAMPLE_LFDI.lower())

        mock_client.put_bytes.assert_not_called()

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_availability_calls_fetch_availability(
        self, manager, mock_client, mock_connector
    ):
        manager.start_metering(
            SAMPLE_LFDI,
            post_rate=300,
            der_availability_href="/der/1/avail",
        )

        await manager._metering_cycle(SAMPLE_LFDI.lower())

        mock_connector.fetch_availability.assert_called_once()

        await manager.shutdown()


class TestErrorIsolation:
    """Tests that failures in one posting stage don't affect others."""

    @pytest.mark.asyncio
    async def test_log_event_failure_does_not_break_availability(
        self, manager, mock_client, mock_connector
    ):
        mock_connector.fetch_status.side_effect = RuntimeError("Status fetch failed")

        manager.start_metering(
            SAMPLE_LFDI,
            post_rate=300,
            log_event_list_href="/edev/1/log",
            der_availability_href="/der/1/avail",
        )

        await manager._metering_cycle(SAMPLE_LFDI.lower())

        # MUP should still be posted
        assert mock_client.post_bytes.call_count == 1
        # DERAvailability should still be PUT
        mock_client.put_bytes.assert_called_once()

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_availability_failure_does_not_break_mup(
        self, manager, mock_client, mock_connector
    ):
        mock_connector.fetch_availability.side_effect = RuntimeError("Avail fetch failed")

        manager.start_metering(
            SAMPLE_LFDI,
            post_rate=300,
            der_availability_href="/der/1/avail",
        )

        await manager._metering_cycle(SAMPLE_LFDI.lower())

        # MUP should still be posted
        assert mock_client.post_bytes.call_count == 1

        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.mup_posted is True

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_all_three_stages_execute_independently(
        self, manager, mock_client, mock_connector
    ):
        mock_connector.fetch_status.return_value = {"alarmStatus": 5}

        manager.start_metering(
            SAMPLE_LFDI,
            post_rate=300,
            log_event_list_href="/edev/1/log",
            der_availability_href="/der/1/avail",
        )

        await manager._metering_cycle(SAMPLE_LFDI.lower())

        # MUP POST + one LogEvent POST per set alarm bit. alarmStatus=5 is
        # bits 0 and 2 (Over Current + Under Voltage), which CSIP s5.2.5.3
        # reports as two separate LogEvents -> 1 + 2 = 3 post_bytes calls.
        assert mock_client.post_bytes.call_count == 3
        # DERAvailability PUT = 1 put_bytes call
        mock_client.put_bytes.assert_called_once()

        await manager.shutdown()


class TestLogEventBurst:
    """Tests for post_log_event_burst and find_device_with_log_events."""

    @pytest.mark.asyncio
    async def test_posts_five_events(self, manager, mock_client):
        """Burst posts 5 events and increments counter by 5."""
        mock_client.profile = ServerProfile(base=Edition.E2023)
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/lel")

        posted = await manager.post_log_event_burst(SAMPLE_LFDI, alarm_status=1, interval=0)

        assert posted == 5
        assert mock_client.post_bytes.await_count == 5
        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.log_event_id_counter == 5

    @pytest.mark.asyncio
    async def test_burst_increments_counter_across_calls(self, manager, mock_client):
        """Counter persists across multiple burst calls."""
        mock_client.profile = ServerProfile(base=Edition.E2023)
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/lel")

        await manager.post_log_event_burst(SAMPLE_LFDI, interval=0)
        await manager.post_log_event_burst(SAMPLE_LFDI, interval=0)

        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.log_event_id_counter == 10

    @pytest.mark.asyncio
    async def test_burst_with_interval_spacing(self, manager, mock_client):
        """Events are spaced by the interval parameter."""
        import asyncio

        mock_client.profile = ServerProfile(base=Edition.E2023)
        # Insert device state directly to avoid metering scheduler interference
        manager._devices[SAMPLE_LFDI.lower()] = DeviceTelemetryState(
            lfdi=SAMPLE_LFDI.lower(), post_rate=300, log_event_list_href="/edev/1/lel"
        )

        post_times = []

        async def record_time(*args, **kwargs):
            post_times.append(asyncio.get_event_loop().time())

        mock_client.post_bytes = AsyncMock(side_effect=record_time)

        await manager.post_log_event_burst(SAMPLE_LFDI, interval=0.05)

        assert len(post_times) == 5
        for i in range(1, len(post_times)):
            gap = post_times[i] - post_times[i - 1]
            assert gap >= 0.04, f"Gap between POST {i - 1} and {i} was {gap:.3f}s"

    @pytest.mark.asyncio
    async def test_burst_stops_on_post_failure(self, manager, mock_client):
        """Burst stops after first failed POST and returns partial count."""
        mock_client.profile = ServerProfile(base=Edition.E2023)
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/lel")

        call_count = 0

        async def fail_on_third(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 3:
                raise Exception("POST failed")
            return "/edev/1/lel/1"

        mock_client.post_bytes = AsyncMock(side_effect=fail_on_third)

        posted = await manager.post_log_event_burst(SAMPLE_LFDI, interval=0)
        assert posted == 2

    @pytest.mark.asyncio
    async def test_burst_unknown_device_raises(self, manager):
        """ValueError raised for unknown LFDI."""
        with pytest.raises(ValueError, match="not found"):
            await manager.post_log_event_burst("unknown_lfdi")

    @pytest.mark.asyncio
    async def test_burst_no_href_raises(self, manager):
        """ValueError raised when device has no log_event_list_href."""
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href=None)

        with pytest.raises(ValueError, match="no log_event_list_href"):
            await manager.post_log_event_burst(SAMPLE_LFDI)

    @pytest.mark.asyncio
    async def test_find_device_with_log_events(self, manager):
        """Returns LFDI of first device with log_event_list_href."""
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/lel")

        result = manager.find_device_with_log_events()
        assert result == SAMPLE_LFDI.lower()

    @pytest.mark.asyncio
    async def test_find_device_with_log_events_none(self, manager):
        """Returns None when no device has log_event_list_href."""
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href=None)

        result = manager.find_device_with_log_events()
        assert result is None

    def test_find_device_with_log_events_empty(self, manager):
        """Returns None when no devices registered."""
        result = manager.find_device_with_log_events()
        assert result is None


class TestOnlyMirrorDiscoveredDevices:
    """``is_provisioned`` gate (only_mirror_discovered_devices).

    When set, the metering cycle mirrors a device only if the gate returns True
    (e.g. the LFDI is in the server's EndDeviceList). The check runs each cycle,
    so mirroring starts/stops as the device is provisioned/removed.
    """

    @pytest.mark.asyncio
    async def test_gate_skips_unprovisioned_device(
        self, mock_client, connector_resolver, mock_connector
    ):
        manager = TelemetryManager(
            mock_client, MUP_LIST_HREF, connector_resolver, is_provisioned=lambda _: False
        )
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI)
        # Gate returns before reading the device or posting the MUP.
        mock_connector.fetch_monitoring.assert_not_awaited()
        mock_client.post_bytes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_gate_allows_provisioned_device(
        self, mock_client, connector_resolver, mock_connector
    ):
        manager = TelemetryManager(
            mock_client, MUP_LIST_HREF, connector_resolver, is_provisioned=lambda _: True
        )
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI)
        mock_connector.fetch_monitoring.assert_awaited()

    @pytest.mark.asyncio
    async def test_no_gate_mirrors_every_device(
        self, mock_client, connector_resolver, mock_connector
    ):
        # Default (is_provisioned=None) preserves prior behavior: mirror always.
        manager = TelemetryManager(mock_client, MUP_LIST_HREF, connector_resolver)
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI)
        mock_connector.fetch_monitoring.assert_awaited()

    @pytest.mark.asyncio
    async def test_gate_is_dynamic_across_cycles(
        self, mock_client, connector_resolver, mock_connector
    ):
        # A device absent at first, then provisioned -> starts mirroring without restart.
        provisioned = {"v": False}
        manager = TelemetryManager(
            mock_client,
            MUP_LIST_HREF,
            connector_resolver,
            is_provisioned=lambda _: provisioned["v"],
        )
        manager.start_metering(SAMPLE_LFDI, post_rate=300)

        await manager._metering_cycle(SAMPLE_LFDI)
        mock_connector.fetch_monitoring.assert_not_awaited()

        provisioned["v"] = True
        await manager._metering_cycle(SAMPLE_LFDI)
        mock_connector.fetch_monitoring.assert_awaited()


class TestConnectorReadings:
    """The connector's readings flow through to the MUP and readings builders."""

    @pytest.mark.asyncio
    async def test_readings_reach_the_mup_builder(self, manager, mock_connector):
        from py20305.telemetry import manager as mgr_mod

        reading = Reading(uom=38, value=1000.0, accumulation_behaviour=9)
        mock_connector.fetch_monitoring.return_value = [reading]
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        with patch.object(mgr_mod, "create_mup", wraps=mgr_mod.create_mup) as spy:
            await manager._metering_cycle(SAMPLE_LFDI)
        assert spy.call_args.args[1] == [reading]
        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_a_reading_quality_reaches_the_posted_reading(
        self, manager, mock_client, mock_connector
    ):
        mock_connector.fetch_monitoring.return_value = [
            Reading(uom=38, value=1000.0, quality_flags=0x10)
        ]
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI)  # cycle 1: MUP
        await manager._metering_cycle(SAMPLE_LFDI)  # cycle 2: readings
        body = mock_client.post_bytes.call_args_list[-1].args[1].decode()
        assert "<qualityFlags>0010</qualityFlags>" in body
        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_a_monitoring_result_that_is_not_a_list_posts_nothing(
        self, manager, mock_client, mock_connector
    ):
        mock_connector.fetch_monitoring.return_value = {"W": 1000.0}
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI)
        mock_client.post_bytes.assert_not_called()
        await manager.shutdown()


class TestTimebaseAdoption:
    def test_manager_adopts_real_client_timebase(self):
        client = AsyncMock()
        client.profile = ServerProfile(base=Edition.E2023)
        client.timebase = ServerTimebase()
        mgr = TelemetryManager(client, MUP_LIST_HREF, lambda lfdi: MagicMock())
        assert mgr._timebase is client.timebase

    def test_mock_client_falls_back_to_identity_timebase(self, mock_client):
        mgr = TelemetryManager(mock_client, MUP_LIST_HREF, lambda lfdi: MagicMock())
        assert isinstance(mgr._timebase, ServerTimebase)
        assert mgr._timebase is not mock_client.timebase  # Mock attr, not adopted


class TestAlarmLogEventTransitions:
    """CSIP s4.6.3 / s5.2.5.3: alarms and their return-to-normal messages are
    reported as they occur, each with its IEEE-assigned LogEvent code."""

    @staticmethod
    def _codes_posted(mock_client) -> list[int]:
        """LogEvent codes from the POSTed bodies, in order."""
        codes = []
        for call in mock_client.post_bytes.call_args_list:
            body = call.args[1] if len(call.args) > 1 else call.kwargs.get("body", b"")
            text = body.decode("utf-8") if isinstance(body, bytes) else str(body)
            m = re.search(r"<logEventCode>(\d+)</logEventCode>", text)
            if m:
                codes.append(int(m.group(1)))
        return codes

    async def _cycle(self, manager, mock_connector, alarm: int) -> None:
        mock_connector.fetch_status.return_value = {"alarmStatus": alarm}
        await manager._metering_cycle(SAMPLE_LFDI.lower())

    @pytest.mark.asyncio
    async def test_local_emergency_bit_reports_code_14(self, manager, mock_client, mock_connector):
        """The reported case: SunSpec bit 7 (0x80) must report Local Emergency
        as logEventCode 14 -- not the raw bitmap 128."""
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/log")
        await self._cycle(manager, mock_connector, 0x80)

        assert 14 in self._codes_posted(mock_client)
        assert 128 not in self._codes_posted(mock_client)
        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_clearing_alarm_reports_rtn_code(self, manager, mock_client, mock_connector):
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/log")
        await self._cycle(manager, mock_connector, 0x80)
        mock_client.post_bytes.reset_mock()

        await self._cycle(manager, mock_connector, 0)

        # Local Emergency RTN = 15
        assert self._codes_posted(mock_client) == [15]
        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_persisting_alarm_is_not_reposted(self, manager, mock_client, mock_connector):
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/log")
        await self._cycle(manager, mock_connector, 0x80)
        mock_client.post_bytes.reset_mock()

        await self._cycle(manager, mock_connector, 0x80)

        assert self._codes_posted(mock_client) == []
        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_multi_bit_alarm_fans_out(self, manager, mock_client, mock_connector):
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/log")
        # bits 7 and 8 -> Local Emergency (14) + Remote Emergency (16)
        await self._cycle(manager, mock_connector, 0x180)

        assert self._codes_posted(mock_client) == [14, 16]
        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_reserved_bits_emit_no_log_event(self, manager, mock_client, mock_connector):
        """SunSpec populates bits 11+, which IEEE reserves; they ride in
        DERStatus alarmStatus but have no LogEvent code."""
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/log")
        await self._cycle(manager, mock_connector, 1 << 11)

        assert self._codes_posted(mock_client) == []
        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_posted_events_recorded_for_api(self, manager, mock_client, mock_connector):
        """Automatically-posted alarms must show up in GET /api/v1/logevents --
        previously only the manual trigger path recorded them."""
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/log")
        await self._cycle(manager, mock_connector, 0x80)

        recorded = manager.get_all_posted_log_events()
        assert [e["logEventCode"] for e in recorded] == [14]
        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_alarm_state_survives_idempotent_restart(
        self, manager, mock_client, mock_connector
    ):
        """A config-reload style re-start_metering must not re-announce an
        already-active alarm."""
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/log")
        await self._cycle(manager, mock_connector, 0x80)
        mock_client.post_bytes.reset_mock()

        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/log")
        await self._cycle(manager, mock_connector, 0x80)

        assert self._codes_posted(mock_client) == []
        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_failed_post_leaves_transition_pending_for_retry(
        self, manager, mock_client, mock_connector
    ):
        """A POST failure must not advance the baseline past the undelivered
        transition -- CSIP s4.6.3 requires the alarm to be reported, so the next
        cycle has to retry it."""
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/log")
        mock_client.post_bytes.side_effect = Sep2ConnectionError("server down")

        await self._cycle(manager, mock_connector, 0x80)

        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.last_alarm_status == 0, "baseline advanced despite failed POST"

        # Server recovers: the same alarm is still active and must now be sent.
        mock_client.post_bytes.side_effect = None
        mock_client.post_bytes.reset_mock()
        await self._cycle(manager, mock_connector, 0x80)

        assert self._codes_posted(mock_client) == [14]
        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_partial_failure_retries_only_undelivered_bit(
        self, manager, mock_client, mock_connector
    ):
        """Bits already delivered stay synced; only the failed one retries."""
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/log")
        # side_effect ordering for this first metering cycle: call 1 is stage
        # 1's MUP POST (mup_posted is False, so readings don't start until the
        # next cycle -- manager.py stage 1), then one LogEvent POST per alarm
        # bit. So call 2 = code 14 (succeeds), call 3 = code 16 (fails).
        mock_client.post_bytes.side_effect = [None, None, Sep2ConnectionError("boom")]

        # bits 7 and 8 -> codes 14 then 16; 16 fails.
        await self._cycle(manager, mock_connector, 0x180)

        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.last_alarm_status == 0x80, "delivered bit 7 should be synced, bit 8 not"

        mock_client.post_bytes.side_effect = None
        mock_client.post_bytes.reset_mock()
        await self._cycle(manager, mock_connector, 0x180)

        assert self._codes_posted(mock_client) == [16], "only the undelivered bit retries"
        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_reserved_bit_change_does_not_wedge_the_diff(
        self, manager, mock_client, mock_connector
    ):
        """Reserved bits produce no LogEvent, so they sync into the baseline
        immediately rather than re-appearing in the diff forever."""
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/log")
        await self._cycle(manager, mock_connector, 1 << 11)

        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.last_alarm_status == 1 << 11
        await manager.shutdown()


class TestBurstPostCountAccuracy:
    """The burst's return value feeds the management API's ``posted`` count and
    its ``log_event_ids`` range, so it must equal the number of POSTs actually
    made -- and BASIC-027 wants exactly _LOG_EVENT_BURST_COUNT events."""

    @pytest.mark.asyncio
    async def test_single_bit_posts_exactly_five_with_one_code(
        self, manager, mock_client, mock_connector
    ):
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/log")

        posted = await manager.post_log_event_burst(SAMPLE_LFDI, alarm_status=0x80, interval=0)

        assert posted == 5
        assert mock_client.post_bytes.await_count == 5, "posted count must equal real POSTs"
        codes = TestAlarmLogEventTransitions._codes_posted(mock_client)
        assert codes == [14] * 5
        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_multi_bit_rejected(self, manager, mock_client, mock_connector):
        """Previously this posted 5x2 events while reporting 5, so the API's
        log_event_ids range was short by half."""
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/log")

        with pytest.raises(ValueError, match="exactly one IEEE-mapped alarm bit"):
            await manager.post_log_event_burst(SAMPLE_LFDI, alarm_status=0x180, interval=0)

        assert mock_client.post_bytes.await_count == 0
        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_zero_alarm_rejected(self, manager, mock_client, mock_connector):
        """alarm_status=0 has no mapped bit: it used to report 5 posted while
        sending nothing."""
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/log")

        with pytest.raises(ValueError, match="exactly one IEEE-mapped alarm bit"):
            await manager.post_log_event_burst(SAMPLE_LFDI, alarm_status=0, interval=0)

        assert mock_client.post_bytes.await_count == 0
        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_reserved_only_alarm_rejected(self, manager, mock_client, mock_connector):
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/log")

        with pytest.raises(ValueError, match="exactly one IEEE-mapped alarm bit"):
            await manager.post_log_event_burst(SAMPLE_LFDI, alarm_status=1 << 11, interval=0)

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_log_event_ids_match_posted_events(self, manager, mock_client, mock_connector):
        """The API derives log_event_ids as range(first_id, first_id + posted);
        that range must line up with the IDs actually sent."""
        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/log")
        state = manager.get_device_state(SAMPLE_LFDI)
        first_id = state.log_event_id_counter

        posted = await manager.post_log_event_burst(SAMPLE_LFDI, alarm_status=0x80, interval=0)

        recorded = [e["logEventID"] for e in manager.get_all_posted_log_events()]
        assert recorded == list(range(first_id, first_id + posted))
        await manager.shutdown()


class TestRunsWithoutAStore:
    """The telemetry path must work with no point store behind it.

    A deployment with one upstream interface has nothing to coalesce: one
    consumer, one cadence, no second reader to share a cached value with. The
    manager must therefore be constructible and drivable without the store,
    demand registry or planner existing at all -- that is what keeps the
    fan-out machinery an aggregator concern rather than a telemetry dependency.
    """

    async def test_metering_cycle_needs_no_store(self) -> None:
        """A default-constructed manager reads its connector and posts."""
        connector = AsyncMock(spec=BaseConnector)
        connector.fetch_monitoring = AsyncMock(
            return_value=readings_from({"W": 1000, "W__quality": 0})
        )

        client = AsyncMock()

        client.profile = ServerProfile(base=Edition.E2023)
        client.get_bytes = AsyncMock(return_value=b"")
        client.post_bytes = AsyncMock(return_value="/mup/1")
        client.put_bytes = AsyncMock()

        manager = TelemetryManager(
            client=client,
            mup_list_href=MUP_LIST_HREF,
            connector_resolver=lambda _lfdi: connector,
        )
        # No store, no acquisition service, no demand registry were supplied,
        # and none is reachable from the manager.
        assert not hasattr(manager, "_store")
        assert not hasattr(manager, "_acquisition")
        assert not hasattr(manager, "_demand")

        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI)  # creates the MirrorUsagePoint
        await manager._metering_cycle(SAMPLE_LFDI)  # posts a reading

        assert connector.fetch_monitoring.await_count >= 1
        assert client.post_bytes.await_count >= 1
        await manager.shutdown()

    async def test_default_source_reads_every_cycle(self) -> None:
        """Caching is the store's job, so the direct source must not do it."""
        connector = AsyncMock(spec=BaseConnector)
        connector.fetch_monitoring = AsyncMock(return_value=readings_from({"W": 1000}))

        source = DirectConnectorSource(lambda _lfdi: connector)
        source.declare(SAMPLE_LFDI, 300.0)  # inert, but part of the contract

        first = await source.read(SAMPLE_LFDI)
        second = await source.read(SAMPLE_LFDI)

        assert connector.fetch_monitoring.await_count == 2
        assert second.sequence > first.sequence

    async def test_direct_source_reports_comm_lost_against_history(self) -> None:
        """A failed read keeps the last known values rather than emptying out."""
        connector = AsyncMock(spec=BaseConnector)
        connector.fetch_monitoring = AsyncMock(return_value=readings_from({"W": 1000}))
        source = DirectConnectorSource(lambda _lfdi: connector)

        good = await source.read(SAMPLE_LFDI)
        assert good.quality is Quality.GOOD

        connector.fetch_monitoring = AsyncMock(side_effect=ConnectorConnectionError("down"))
        lost = await source.read(SAMPLE_LFDI)

        assert lost.quality is Quality.COMM_LOST
        assert lost.entries[KEYS["W"]].value == 1000
        assert lost.last_success == good.last_success
        assert isinstance(lost.error, ConnectorConnectionError)

    async def test_direct_source_carries_the_declared_readings(self) -> None:
        """Kept through a failed read, like the overrides: it describes the device."""
        connector = AsyncMock(spec=BaseConnector)
        connector.fetch_monitoring = AsyncMock(return_value=[])
        connector.reading_overrides = MagicMock(return_value=None)
        connector.declared_readings = MagicMock(return_value={DECLARED_W})
        source = DirectConnectorSource(lambda _lfdi: connector)

        good = await source.read(SAMPLE_LFDI)
        connector.fetch_monitoring = AsyncMock(side_effect=ConnectorConnectionError("down"))
        lost = await source.read(SAMPLE_LFDI)

        assert good.declared_readings == frozenset({DECLARED_W})
        assert lost.declared_readings == frozenset({DECLARED_W})

    @pytest.mark.parametrize("raw", [None, "W", 7, {"W": True}, ["W", 1], MagicMock()])
    async def test_a_malformed_declaration_is_no_declaration(self, raw) -> None:
        connector = AsyncMock(spec=BaseConnector)
        connector.fetch_monitoring = AsyncMock(return_value=readings_from({"W": 1}))
        connector.reading_overrides = MagicMock(return_value=None)
        connector.declared_readings = MagicMock(return_value=raw)

        snapshot = await DirectConnectorSource(lambda _lfdi: connector).read(SAMPLE_LFDI)

        assert snapshot.declared_readings is None

    async def test_a_declaration_that_raises_keeps_the_read_good(self) -> None:
        connector = AsyncMock(spec=BaseConnector)
        connector.fetch_monitoring = AsyncMock(return_value=readings_from({"W": 1}))
        connector.reading_overrides = MagicMock(return_value=None)
        connector.declared_readings = MagicMock(side_effect=RuntimeError("bug"))

        snapshot = await DirectConnectorSource(lambda _lfdi: connector).read(SAMPLE_LFDI)

        assert snapshot.quality is Quality.GOOD
        assert snapshot.declared_readings is None

    async def test_comm_lost_entries_carry_comm_lost_quality(self) -> None:
        """A retained value must not still claim GOOD under a COMM_LOST snapshot.

        Matches PointStore.record_failure: value and source_timestamp are kept
        so the age grows through the outage, but the per-entry verdict moves
        with the snapshot's.
        """
        connector = AsyncMock(spec=BaseConnector)
        connector.fetch_monitoring = AsyncMock(return_value=readings_from({"W": 1000}))
        source = DirectConnectorSource(lambda _lfdi: connector)

        good = await source.read(SAMPLE_LFDI)
        connector.fetch_monitoring = AsyncMock(side_effect=ConnectorConnectionError("down"))
        lost = await source.read(SAMPLE_LFDI)

        assert lost.quality is Quality.COMM_LOST
        assert lost.entries[KEYS["W"]].quality is Quality.COMM_LOST
        assert lost.entries[KEYS["W"]].value == 1000
        assert lost.entries[KEYS["W"]].source_timestamp == good.entries[KEYS["W"]].source_timestamp

    async def test_timestamp_excludes_connector_resolution(self) -> None:
        """First-touch construction must not be counted against the sample's age.

        A real connector's first resolution runs a device scan and readiness
        retries; charging that to source_timestamp would report the reading as
        seconds older than it is.
        """
        clock = iter([100.0, 200.0, 300.0])
        connector = AsyncMock(spec=BaseConnector)
        connector.fetch_monitoring = AsyncMock(return_value=readings_from({"W": 1}))

        async def slow_resolve(_lfdi: str) -> BaseConnector:
            return connector

        source = DirectConnectorSource(slow_resolve, clock=lambda: next(clock))
        snapshot = await source.read(SAMPLE_LFDI)

        # The first clock read happens after resolution, not before it.
        assert snapshot.last_success == 100.0

    async def test_direct_source_drops_invalid_readings(self) -> None:
        """An invalid reading never reaches the snapshot; the valid ones do.

        The MUP path checks readings again downstream, so carrying a bad one
        through would log the same complaint once per cycle forever. Every
        acquisition path applies the same check, so a deployment without a
        store behaves the same as one with it.
        """
        good = Reading(uom=33, value=60.0, quality_flags=8)
        connector = AsyncMock(spec=BaseConnector)
        connector.fetch_monitoring = AsyncMock(
            return_value=[
                Reading(uom=38, value=1000.0, quality_flags=True),  # type: ignore[arg-type]
                Reading(uom=29, value=float("nan")),
                "not a reading",
                good,
            ]
        )
        source = DirectConnectorSource(lambda _lfdi: connector)

        snapshot = await source.read(SAMPLE_LFDI)

        assert [entry.reading for entry in snapshot.entries.values()] == [good]
        assert snapshot.entries[KEYS["Hz"]].protocol_quality == 8

    async def test_direct_source_reports_a_non_list_result_as_comm_lost(self) -> None:
        """A connector returning the wrong type entirely is a failed read."""
        connector = MagicMock(spec=BaseConnector)
        connector.fetch_monitoring = AsyncMock(return_value={"W": 1000})
        source = DirectConnectorSource(lambda _lfdi: connector)

        snapshot = await source.read(SAMPLE_LFDI)

        assert snapshot.quality is Quality.COMM_LOST
        assert isinstance(snapshot.error, TypeError)


class _RecordingForwarder:
    """Keeps every device record the emitter reports."""

    def __init__(self):
        self.events = []

    def __call__(self, record):
        self.events.append(record)


def _make_telemetry():
    """A live DeviceTelemetryEmitter reporting to a recording observer."""
    from py20305.connectors.device_telemetry import DeviceTelemetryEmitter

    fw = _RecordingForwarder()
    return DeviceTelemetryEmitter(fw), fw


def _points_of(record):
    return dict(record.values)


class TestManagerReadsAreReported:
    """The status and availability reads the manager issues itself do not pass
    through the measurement source, so without this seam they are southbound
    traffic a monitoring system never sees.

    The source is passed explicitly without telemetry so the assertions see
    only the manager's own reads, not the metering poll's.
    """

    @pytest.mark.asyncio
    async def test_log_event_status_read_is_reported(
        self, mock_client, mock_connector, connector_resolver
    ):
        emitter, fw = _make_telemetry()
        manager = TelemetryManager(
            mock_client,
            MUP_LIST_HREF,
            connector_resolver,
            source=DirectConnectorSource(connector_resolver),
            device_telemetry=emitter,
        )

        manager.start_metering(SAMPLE_LFDI, post_rate=300, log_event_list_href="/edev/1/log")
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        assert len(fw.events) == 1
        assert fw.events[0].operation == "read"
        assert "alarmStatus" in _points_of(fw.events[0])

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_availability_read_is_reported(
        self, mock_client, mock_connector, connector_resolver
    ):
        emitter, fw = _make_telemetry()
        manager = TelemetryManager(
            mock_client,
            MUP_LIST_HREF,
            connector_resolver,
            source=DirectConnectorSource(connector_resolver),
            device_telemetry=emitter,
        )

        manager.start_metering(SAMPLE_LFDI, post_rate=300, der_availability_href="/der/1/avail")
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        assert len(fw.events) == 1
        assert "availabilityDuration" in _points_of(fw.events[0])

        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_without_the_kwarg_the_cycle_runs_unchanged(
        self, manager, mock_client, mock_connector
    ):
        """No emitter, no reporting -- and no change to the posting path."""
        manager.start_metering(
            SAMPLE_LFDI,
            post_rate=300,
            log_event_list_href="/edev/1/log",
            der_availability_href="/der/1/avail",
        )

        await manager._metering_cycle(SAMPLE_LFDI.lower())

        mock_connector.fetch_status.assert_called_once()
        mock_connector.fetch_availability.assert_called_once()
        mock_client.put_bytes.assert_called_once()

        await manager.shutdown()


class TestPowerDirection:
    """The manager registers and posts W and var in the configured PowerDirection."""

    async def test_the_manager_registers_and_posts_net_power(
        self, mock_client, connector_resolver, mock_connector
    ):
        from py20305.models.sep import MirrorMeterReadingList, MirrorUsagePoint
        from py20305.telemetry.mup import PowerDirection
        from py20305.xml.serialization import from_xml

        manager = TelemetryManager(
            mock_client, MUP_LIST_HREF, connector_resolver, power_direction=PowerDirection.NET
        )
        mock_connector.fetch_monitoring.return_value = readings_from(
            {
                "W": -800.0,
                "Var": 100.0,
                "Hz": 60.0,
                "V": 240.0,
            }
        )
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        posts = mock_client.post_bytes.call_args_list
        mup = from_xml(posts[0].args[1], MirrorUsagePoint)
        readings = from_xml(posts[-1].args[1], MirrorMeterReadingList)
        assert any(
            m.reading_type.flow_direction.value == 4 and m.description == "Real Power (net)"
            for m in mup.mirror_meter_reading
        )
        assert any(
            m.description == "Real Power (net)" and m.reading.value == -800
            for m in readings.mirror_meter_reading
        )
        await manager.shutdown()


class TestDeclaredReadings:
    """Under SIGNED_AS_REPORTED a connector's declared readings shape the MUP from
    the first cycle, and that MUP is the only one posted."""

    @pytest.fixture
    def declaring_connector(self, mock_connector):
        mock_connector.declared_readings = MagicMock(return_value=frozenset({DECLARED_W}))
        mock_connector.reading_overrides = MagicMock(return_value=None)
        mock_connector.fetch_monitoring.return_value = []
        return mock_connector

    @pytest.fixture
    def as_reported(self, mock_client, connector_resolver):
        from py20305.telemetry.mup import ReadingProfile

        return TelemetryManager(
            mock_client,
            MUP_LIST_HREF,
            connector_resolver,
            reading_profile=ReadingProfile.SIGNED_AS_REPORTED,
        )

    @staticmethod
    def _posts(mock_client, href):
        return [c.args[1] for c in mock_client.post_bytes.call_args_list if c.args[0] == href]

    @pytest.mark.asyncio
    async def test_unplugged_start_posts_one_mup_with_the_declared_reading(
        self, mock_client, declaring_connector, as_reported
    ):
        from py20305.models.sep import MirrorMeterReadingList, MirrorUsagePoint
        from py20305.xml.serialization import from_xml

        as_reported.start_metering(SAMPLE_LFDI, post_rate=300)
        await as_reported._metering_cycle(SAMPLE_LFDI.lower())  # unplugged: MUP only
        await as_reported._metering_cycle(SAMPLE_LFDI.lower())  # still unplugged
        declaring_connector.fetch_monitoring.return_value = readings_from(
            {"W": -7000.0, "Var": 50.0}
        )
        await as_reported._metering_cycle(SAMPLE_LFDI.lower())  # plugged in

        (mup_body,) = self._posts(mock_client, MUP_LIST_HREF)
        mup = from_xml(mup_body, MirrorUsagePoint)
        assert [m.description for m in mup.mirror_meter_reading] == ["Real Power"]
        (readings_body,) = self._posts(mock_client, "/mup/device1")
        readings = from_xml(readings_body, MirrorMeterReadingList)
        assert [m.reading.value for m in readings.mirror_meter_reading] == [-7000]

    @pytest.mark.asyncio
    async def test_an_undeclared_reading_is_warned_about_once(
        self, mock_client, declaring_connector, as_reported, caplog
    ):
        declaring_connector.fetch_monitoring.return_value = readings_from(
            {"W": 1000.0, "Var": 50.0}
        )
        as_reported.start_metering(SAMPLE_LFDI, post_rate=300)

        with caplog.at_level(logging.WARNING, logger="py20305.telemetry.manager"):
            for _ in range(3):
                await as_reported._metering_cycle(SAMPLE_LFDI.lower())

        warnings = [r for r in caplog.records if "not declared" in r.getMessage()]
        assert len(warnings) == 1
        assert "uom=63" in warnings[0].getMessage()

    @pytest.mark.asyncio
    async def test_a_restart_keeps_the_registered_declaration(
        self, mock_client, declaring_connector, as_reported
    ):
        """A rediscovery restarts metering and keeps the MUP; its readings must
        still be limited to what that MUP registered."""
        from py20305.models.sep import MirrorMeterReadingList
        from py20305.xml.serialization import from_xml

        as_reported.start_metering(SAMPLE_LFDI, post_rate=300)
        await as_reported._metering_cycle(SAMPLE_LFDI.lower())

        as_reported.start_metering(SAMPLE_LFDI, post_rate=300)
        declaring_connector.fetch_monitoring.return_value = readings_from(
            {"W": 1000.0, "Var": 50.0}
        )
        await as_reported._metering_cycle(SAMPLE_LFDI.lower())

        (readings_body,) = self._posts(mock_client, "/mup/device1")
        readings = from_xml(readings_body, MirrorMeterReadingList)
        assert [m.description for m in readings.mirror_meter_reading] == ["Real Power"]


class TestEmptyCycle:
    """A cycle with no reading to post: SIGNED_AS_REPORTED sends nothing (CSIP
    G27: when a DER cannot provide monitoring data, it SHALL not be sent); the
    DEFAULT profile keeps posting an empty list."""

    @staticmethod
    def _readings_posts(mock_client):
        return [c for c in mock_client.post_bytes.call_args_list if c.args[0] == "/mup/device1"]

    async def _empty_second_cycle(self, mock_client, mock_connector, connector_resolver, profile):
        manager = TelemetryManager(
            mock_client, MUP_LIST_HREF, connector_resolver, reading_profile=profile
        )
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        mock_connector.fetch_monitoring.return_value = []
        mock_client.post_bytes.reset_mock()
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        return manager

    @pytest.mark.asyncio
    async def test_signed_as_reported_skips_the_readings_post(
        self, mock_client, mock_connector, connector_resolver
    ):
        from py20305.telemetry.mup import ReadingProfile

        manager = await self._empty_second_cycle(
            mock_client, mock_connector, connector_resolver, ReadingProfile.SIGNED_AS_REPORTED
        )

        assert self._readings_posts(mock_client) == []
        state = manager.get_device_state(SAMPLE_LFDI.lower())
        assert state is not None and state.mup_posted

    @pytest.mark.asyncio
    async def test_default_profile_still_posts_the_empty_list(
        self, mock_client, mock_connector, connector_resolver
    ):
        from py20305.telemetry.mup import ReadingProfile

        await self._empty_second_cycle(
            mock_client, mock_connector, connector_resolver, ReadingProfile.DEFAULT
        )

        assert len(self._readings_posts(mock_client)) == 1


class TestSignedLoadRegistration:
    """SIGNED_LOAD_CONVENTION re-POSTs the MUP when a new reading appears."""

    @pytest.fixture
    def signed_manager(self, mock_client, connector_resolver):
        from py20305.telemetry.mup import ReadingProfile

        return TelemetryManager(
            mock_client,
            MUP_LIST_HREF,
            connector_resolver,
            reading_profile=ReadingProfile.SIGNED_LOAD_CONVENTION,
        )

    @staticmethod
    def _mup_posts(mock_client):
        from py20305.models.sep import MirrorUsagePoint
        from py20305.xml.serialization import from_xml

        return [
            from_xml(call.args[1], MirrorUsagePoint)
            for call in mock_client.post_bytes.call_args_list
            if call.args[0] == MUP_LIST_HREF
        ]

    @staticmethod
    def _descriptions(mup):
        return {m.description for m in mup.mirror_meter_reading}

    @staticmethod
    def _monitoring(**extra):
        return {
            "W": 1000.0,
            "Var": 200.0,
            "Hz": 60.0,
            "V": 240.0,
            "PF": 0.98,
            "VA": 1020.0,
            "A": 4.25,
            "ACType": 2,
            **extra,
        }

    async def test_new_reading_reposts_mup_before_readings(
        self, signed_manager, mock_client, mock_connector
    ):
        mock_connector.fetch_monitoring.return_value = readings_from(self._monitoring())
        signed_manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await signed_manager._metering_cycle(SAMPLE_LFDI.lower())

        mock_connector.fetch_monitoring.return_value = readings_from(self._monitoring(WHAvail=5000))
        mock_client.post_bytes.reset_mock()
        await signed_manager._metering_cycle(SAMPLE_LFDI.lower())

        targets = [call.args[0] for call in mock_client.post_bytes.call_args_list]
        assert targets == [MUP_LIST_HREF, "/mup/device1"]
        assert "State of Energy" in self._descriptions(self._mup_posts(mock_client)[0])

        await signed_manager.shutdown()

    async def test_repost_happens_once(self, signed_manager, mock_client, mock_connector):
        mock_connector.fetch_monitoring.return_value = readings_from(self._monitoring())
        signed_manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await signed_manager._metering_cycle(SAMPLE_LFDI.lower())
        mock_connector.fetch_monitoring.return_value = readings_from(self._monitoring(WHAvail=5000))
        await signed_manager._metering_cycle(SAMPLE_LFDI.lower())

        mock_client.post_bytes.reset_mock()
        await signed_manager._metering_cycle(SAMPLE_LFDI.lower())

        assert self._mup_posts(mock_client) == []

        await signed_manager.shutdown()

    async def test_repost_keeps_a_reading_absent_this_cycle(
        self, signed_manager, mock_client, mock_connector
    ):
        mock_connector.fetch_monitoring.return_value = readings_from(self._monitoring(WHAvail=5000))
        signed_manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await signed_manager._metering_cycle(SAMPLE_LFDI.lower())

        # State of Energy drops out in the same cycle a line-to-line voltage appears.
        mock_connector.fetch_monitoring.return_value = readings_from(self._monitoring(VL1L2=240.0))
        mock_client.post_bytes.reset_mock()
        await signed_manager._metering_cycle(SAMPLE_LFDI.lower())

        descriptions = self._descriptions(self._mup_posts(mock_client)[0])
        assert {"State of Energy", "Voltage L1-L2"} <= descriptions

        await signed_manager.shutdown()

    async def test_default_profile_reposts_with_the_registered_reading_types(
        self, manager, mock_client, mock_connector
    ):
        mock_connector.fetch_monitoring.return_value = readings_from(self._monitoring(W=-1000.0))
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        first = self._mup_posts(mock_client)[0]

        # The sign flips and a new reading appears in the same cycle.
        mock_connector.fetch_monitoring.return_value = readings_from(
            self._monitoring(W=1000.0, WHAvail=5000)
        )
        mock_client.post_bytes.reset_mock()
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        (repost,) = self._mup_posts(mock_client)
        before = {m.m_rid.value: m.reading_type for m in first.mirror_meter_reading}
        after = {m.m_rid.value: m.reading_type for m in repost.mirror_meter_reading}
        assert len(after) == len(before) + 1
        assert all(after[mrid] == reading_type for mrid, reading_type in before.items())

        await manager.shutdown()


class TestSignedLoadFailedRepost:
    async def test_failed_repost_does_not_post_the_unregistered_reading(
        self, mock_client, connector_resolver, mock_connector
    ):
        from py20305.models.sep import MirrorMeterReadingList
        from py20305.telemetry.mup import ReadingProfile, _create_mrid
        from py20305.xml.serialization import from_xml

        manager = TelemetryManager(
            mock_client,
            MUP_LIST_HREF,
            connector_resolver,
            reading_profile=ReadingProfile.SIGNED_LOAD_CONVENTION,
        )
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        async def post(href, body):
            if href == MUP_LIST_HREF:
                raise Sep2ProtocolError("server error", status_code=500)
            return "/mup/device1"

        mock_client.post_bytes.side_effect = post
        mock_connector.fetch_monitoring.return_value = readings_from(
            {
                **mock_connector.fetch_monitoring.return_value.source,
                "WHAvail": 5000,
            }
        )
        mock_client.post_bytes.reset_mock()
        await manager._metering_cycle(SAMPLE_LFDI.lower())

        readings_bodies = [
            call.args[1]
            for call in mock_client.post_bytes.call_args_list
            if call.args[0] == "/mup/device1"
        ]
        assert len(readings_bodies) == 1
        posted = from_xml(readings_bodies[0], MirrorMeterReadingList)
        mrids = {m.m_rid.value for m in posted.mirror_meter_reading}
        assert _create_mrid(SAMPLE_LFDI.lower(), index=8).value not in mrids
        assert _create_mrid(SAMPLE_LFDI.lower(), index=1).value in mrids

        await manager.shutdown()


class TestSignedLoadRefusedRepost:
    """A refused re-POST leaves the registered readings posting."""

    @pytest.fixture
    def signed_manager(self, mock_client, connector_resolver):
        from py20305.telemetry.mup import ReadingProfile

        return TelemetryManager(
            mock_client,
            MUP_LIST_HREF,
            connector_resolver,
            reading_profile=ReadingProfile.SIGNED_LOAD_CONVENTION,
        )

    async def test_403_on_a_repost_does_not_block_the_device(
        self, signed_manager, mock_client, mock_connector
    ):
        """A refused re-POST is a rejected registration, not a Rule e block.

        The registered readings keep posting on this cycle and the next ones,
        and the refused registration is not retried.
        """
        signed_manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await signed_manager._metering_cycle(SAMPLE_LFDI.lower())

        async def post(href, body):
            if href == MUP_LIST_HREF:
                raise Sep2ProtocolError("forbidden", status_code=403)
            return "/mup/device1"

        mock_client.post_bytes.side_effect = post
        mock_connector.fetch_monitoring.return_value = readings_from(
            {
                **mock_connector.fetch_monitoring.return_value.source,
                "WHAvail": 5000,
            }
        )
        mock_client.post_bytes.reset_mock()
        await signed_manager._metering_cycle(SAMPLE_LFDI.lower())
        assert [c.args[0] for c in mock_client.post_bytes.call_args_list] == [
            MUP_LIST_HREF,
            "/mup/device1",
        ]

        for _ in range(3):
            mock_client.post_bytes.reset_mock()
            await signed_manager._metering_cycle(SAMPLE_LFDI.lower())
            assert [c.args[0] for c in mock_client.post_bytes.call_args_list] == ["/mup/device1"]

        state = signed_manager._devices[SAMPLE_LFDI.lower()]
        assert state.telemetry_blocked is False

        await signed_manager.shutdown()


class TestSignedLoadRepostAdoptsRate:
    @pytest.fixture
    def signed_manager(self, mock_client, connector_resolver):
        from py20305.telemetry.mup import ReadingProfile

        return TelemetryManager(
            mock_client,
            MUP_LIST_HREF,
            connector_resolver,
            reading_profile=ReadingProfile.SIGNED_LOAD_CONVENTION,
        )

    async def test_readings_after_repost_advertise_adopted_rate(
        self, signed_manager, mock_client, mock_connector
    ):
        """A rate adopted on a re-POST governs that cycle's nextUpdateTime."""
        now = 1_700_000_000
        signed_manager._timebase.now = MagicMock(return_value=float(now))
        mock_client.get = AsyncMock(return_value=MagicMock(post_rate=300))
        signed_manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await signed_manager._metering_cycle(SAMPLE_LFDI.lower())

        mock_client.get = AsyncMock(return_value=MagicMock(post_rate=30))
        mock_connector.fetch_monitoring.return_value = readings_from(
            {
                **mock_connector.fetch_monitoring.return_value.source,
                "WHAvail": 5000,
            }
        )
        mock_client.post_bytes.reset_mock()
        await signed_manager._metering_cycle(SAMPLE_LFDI.lower())

        targets = [c.args[0] for c in mock_client.post_bytes.call_args_list]
        assert targets == [MUP_LIST_HREF, "/mup/device1"]
        body = mock_client.post_bytes.call_args_list[1].args[1].decode()
        advertised = {int(v) for v in re.findall(r"nextUpdateTime>(\d+)<", body)}
        assert advertised == {now + 30}

        await signed_manager.shutdown()


class TestSignedLoadRejectedRepost:
    @pytest.fixture
    def signed_manager(self, mock_client, connector_resolver):
        from py20305.telemetry.mup import ReadingProfile

        return TelemetryManager(
            mock_client,
            MUP_LIST_HREF,
            connector_resolver,
            reading_profile=ReadingProfile.SIGNED_LOAD_CONVENTION,
        )

    @staticmethod
    def _rejecting(status_code):
        async def post(href, body):
            if href == MUP_LIST_HREF:
                raise Sep2ProtocolError("rejected", status_code=status_code)
            return "/mup/device1"

        return post

    async def _register_then_grow(self, manager, mock_client, mock_connector, status_code):
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        mock_client.post_bytes.side_effect = self._rejecting(status_code)
        mock_connector.fetch_monitoring.return_value = readings_from(
            {
                **mock_connector.fetch_monitoring.return_value.source,
                "WHAvail": 5000,
            }
        )
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        mock_client.post_bytes.reset_mock()
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        return [c.args[0] for c in mock_client.post_bytes.call_args_list]

    async def test_4xx_rejection_is_not_retried(self, signed_manager, mock_client, mock_connector):
        targets = await self._register_then_grow(signed_manager, mock_client, mock_connector, 405)

        assert targets == ["/mup/device1"]

        await signed_manager.shutdown()

    async def test_5xx_failure_is_retried(self, signed_manager, mock_client, mock_connector):
        targets = await self._register_then_grow(signed_manager, mock_client, mock_connector, 503)

        assert targets == [MUP_LIST_HREF, "/mup/device1"]

        await signed_manager.shutdown()

    async def test_a_further_change_retries_after_a_rejection(
        self, signed_manager, mock_client, mock_connector
    ):
        await self._register_then_grow(signed_manager, mock_client, mock_connector, 405)

        mock_connector.fetch_monitoring.return_value = readings_from(
            {
                **mock_connector.fetch_monitoring.return_value.source,
                "ACType": 2,
                "VL1L2": 240.0,
            }
        )
        mock_client.post_bytes.reset_mock()
        await signed_manager._metering_cycle(SAMPLE_LFDI.lower())

        assert [c.args[0] for c in mock_client.post_bytes.call_args_list][0] == MUP_LIST_HREF

        await signed_manager.shutdown()


SITE_LFDI = "5e" * 20


class TestMeterDevices:
    """A meter's MUP carries its role, is posted where configured, and sends no DER resources."""

    @pytest.mark.asyncio
    async def test_the_provisioning_gate_checks_the_lfdi_the_mup_is_posted_under(
        self, mock_client, connector_resolver, mock_connector
    ):
        from py20305.telemetry.mup import DeviceRole

        asked: list[str] = []

        def provisioned(lfdi: str) -> bool:
            asked.append(lfdi)
            return lfdi == SITE_LFDI

        manager = TelemetryManager(
            mock_client, MUP_LIST_HREF, connector_resolver, is_provisioned=provisioned
        )
        manager.start_metering(
            SAMPLE_LFDI, post_rate=300, role=DeviceRole.SITE_METER, mirror_lfdi=SITE_LFDI
        )

        await manager._metering_cycle(SAMPLE_LFDI)

        assert asked == [SITE_LFDI]
        mock_connector.fetch_monitoring.assert_awaited()

    @pytest.mark.asyncio
    async def test_a_site_meter_mup_is_posted_under_the_site_with_site_role_flags(
        self, mock_client, connector_resolver
    ):
        from py20305.models.sep import MirrorUsagePoint
        from py20305.telemetry.mup import DeviceRole
        from py20305.xml.serialization import from_xml

        manager = TelemetryManager(mock_client, MUP_LIST_HREF, connector_resolver)
        manager.start_metering(
            SAMPLE_LFDI, post_rate=300, role=DeviceRole.SITE_METER, mirror_lfdi=SITE_LFDI
        )

        await manager._metering_cycle(SAMPLE_LFDI)

        body = mock_client.post_bytes.await_args.args[1]
        mup = from_xml(body, MirrorUsagePoint)
        assert mup.device_lfdi == bytes.fromhex(SITE_LFDI)
        assert mup.role_flags.value == b"\x00\x03"

    @staticmethod
    async def _signed_load_readings(mock_client, connector_resolver, role) -> dict[int, int]:
        """Run two cycles under SIGNED_LOAD_CONVENTION; return the posted values by slot."""
        from py20305.models.sep import MirrorMeterReadingList
        from py20305.telemetry.mup import ReadingProfile, _create_mrid
        from py20305.xml.serialization import from_xml

        manager = TelemetryManager(
            mock_client,
            MUP_LIST_HREF,
            connector_resolver,
            reading_profile=ReadingProfile.SIGNED_LOAD_CONVENTION,
        )
        manager.start_metering(SAMPLE_LFDI, post_rate=300, role=role)
        await manager._metering_cycle(SAMPLE_LFDI)
        await manager._metering_cycle(SAMPLE_LFDI)
        await manager.shutdown()

        href, body = mock_client.post_bytes.call_args_list[-1].args
        assert href == "/mup/device1"
        slot_by_mrid = {_create_mrid(SAMPLE_LFDI, index=i).value: i for i in range(1, 8)}
        readings = from_xml(body, MirrorMeterReadingList)
        return {slot_by_mrid[m.m_rid.value]: m.reading.value for m in readings.mirror_meter_reading}

    @pytest.mark.asyncio
    async def test_a_site_meters_import_is_posted_positive_under_the_signed_load_profile(
        self, mock_client, connector_resolver
    ):
        from py20305.telemetry.mup import DeviceRole

        values = await self._signed_load_readings(
            mock_client, connector_resolver, DeviceRole.SITE_METER
        )

        assert (values[1], values[2]) == (1000, 200), "W and var"

    @pytest.mark.asyncio
    async def test_a_ders_output_is_posted_negative_under_the_signed_load_profile(
        self, mock_client, connector_resolver
    ):
        from py20305.telemetry.mup import DeviceRole

        values = await self._signed_load_readings(mock_client, connector_resolver, DeviceRole.DER)

        assert (values[1], values[2]) == (-1000, -200), "W and var"

    @pytest.mark.asyncio
    async def test_a_meter_posts_no_log_event_and_no_availability(
        self, mock_client, connector_resolver, mock_connector
    ):
        from py20305.telemetry.mup import DeviceRole

        mock_connector.fetch_status.return_value = {"alarmStatus": 1}
        manager = TelemetryManager(mock_client, MUP_LIST_HREF, connector_resolver)
        manager.start_metering(
            SAMPLE_LFDI,
            post_rate=300,
            log_event_list_href="/lel",
            der_availability_href="/dera",
            role=DeviceRole.DER_METER,
        )

        await manager._metering_cycle(SAMPLE_LFDI)

        mock_connector.fetch_status.assert_not_awaited()
        mock_connector.fetch_availability.assert_not_awaited()
        mock_client.put_bytes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_site_meters_readings_go_to_the_site_series_only(
        self, mock_client, connector_resolver
    ):
        from py20305.telemetry.mup import DeviceRole

        devices = MagicMock()
        site = MagicMock()
        manager = TelemetryManager(
            mock_client,
            MUP_LIST_HREF,
            connector_resolver,
            interval_history=devices,
            site_interval_history=site,
        )
        manager.start_metering(SAMPLE_LFDI, post_rate=300, role=DeviceRole.SITE_METER)

        await manager._metering_cycle(SAMPLE_LFDI)

        site.observe.assert_called_once()
        assert site.observe.call_args.args[0] == SAMPLE_LFDI
        devices.observe.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_der_meters_readings_go_to_the_device_series(
        self, mock_client, connector_resolver
    ):
        from py20305.telemetry.mup import DeviceRole

        devices = MagicMock()
        site = MagicMock()
        manager = TelemetryManager(
            mock_client,
            MUP_LIST_HREF,
            connector_resolver,
            interval_history=devices,
            site_interval_history=site,
        )
        manager.start_metering(SAMPLE_LFDI, post_rate=300, role=DeviceRole.DER_METER)

        await manager._metering_cycle(SAMPLE_LFDI)

        devices.observe.assert_called_once()
        site.observe.assert_not_called()

    @pytest.mark.asyncio
    async def test_mup_discovery_picks_the_meters_mup_when_two_share_a_device_lfdi(
        self, mock_client, connector_resolver
    ):
        """A site meter under the site's EndDevice shares deviceLFDI with the site's DER."""
        from py20305.models.sep import MirrorUsagePoint, MRidtype, RoleFlagsType, ServiceKind
        from py20305.telemetry.mup import DeviceRole, mup_mrid

        def listed(href: str, lfdi: str) -> MirrorUsagePoint:
            return MirrorUsagePoint(
                href=href,
                m_rid=MRidtype(value=mup_mrid(lfdi)),
                device_lfdi=bytes.fromhex(SITE_LFDI),
                role_flags=RoleFlagsType(value=b"\x00\x49"),
                service_category_kind=ServiceKind(value=0),
                status=1,
            )

        page = MirrorUsagePointList(
            mirror_usage_point=[listed("/mup/1", SITE_LFDI), listed("/mup/2", SAMPLE_LFDI)],
            all=2,
            results=2,
        )
        mock_client.get_list = AsyncMock(return_value=[page])
        manager = TelemetryManager(mock_client, MUP_LIST_HREF, connector_resolver)
        manager.start_metering(
            SAMPLE_LFDI, post_rate=300, role=DeviceRole.SITE_METER, mirror_lfdi=SITE_LFDI
        )

        href = await manager._discover_mup_href(manager._devices[SAMPLE_LFDI])

        assert href == "/mup/2"


def _post_script(mock_client, outcomes):
    """Make ``post_bytes`` answer each call with the next item of ``outcomes``.

    An exception is raised, a string is returned as the Location. Every call is
    recorded as ``(path, body)`` in the list returned.
    """
    calls: list[tuple[str, bytes]] = []
    pending = list(outcomes)

    async def post_bytes(path, body):
        calls.append((path, body))
        outcome = pending.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    mock_client.post_bytes = post_bytes
    return calls


class TestMupRecreatedInTheRefusedCycle:
    """A refused readings POST re-POSTs the MUP and posts the readings in the same cycle."""

    @pytest.mark.parametrize("status", [404, 400])
    @pytest.mark.asyncio
    async def test_a_refused_readings_post_is_followed_by_a_mup_re_post_and_the_readings(
        self, manager, mock_client, status
    ):
        # Each readings POST sets nextUpdateTime from now() when it is sent. Hold
        # the clock, so the two POSTs cannot fall on either side of a second and
        # differ in that field alone.
        manager._timebase.now = MagicMock(return_value=1_700_000_000.0)
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        calls = _post_script(
            mock_client, [Sep2ProtocolError("refused", status), "/mup/new", "/mup/new/ok"]
        )

        await manager._metering_cycle(SAMPLE_LFDI.lower())

        assert [path for path, _ in calls] == ["/mup/device1", MUP_LIST_HREF, "/mup/new"]
        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.mup_posted is True
        assert state.mup_href == "/mup/new"
        assert b"MirrorMeterReading" in calls[2][1]
        # The same readings are posted again, not a later acquisition.
        assert calls[2][1] == calls[0][1]
        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_a_second_refusal_makes_no_further_re_post_and_resets_the_state(
        self, manager, mock_client
    ):
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        calls = _post_script(
            mock_client,
            [Sep2ProtocolError("refused", 404), "/mup/new", Sep2ProtocolError("refused", 400)],
        )

        await manager._metering_cycle(SAMPLE_LFDI.lower())

        assert [path for path, _ in calls] == ["/mup/device1", MUP_LIST_HREF, "/mup/new"]
        state = manager.get_device_state(SAMPLE_LFDI)
        assert state.mup_posted is False
        assert state.mup_href is None
        await manager.shutdown()

    @pytest.mark.parametrize(
        "failure",
        [Sep2ProtocolError("unavailable", 503), Sep2ConnectionError("unreachable")],
    )
    @pytest.mark.asyncio
    async def test_a_failed_re_post_ends_the_cycle_and_the_next_cycle_retries(
        self, manager, mock_client, failure
    ):
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        calls = _post_script(
            mock_client, [Sep2ProtocolError("refused", 404), failure, "/mup/new"]
        )

        await manager._metering_cycle(SAMPLE_LFDI.lower())

        assert [path for path, _ in calls] == ["/mup/device1", MUP_LIST_HREF]
        assert manager.get_device_state(SAMPLE_LFDI).mup_posted is False

        await manager._metering_cycle(SAMPLE_LFDI.lower())

        assert [path for path, _ in calls] == ["/mup/device1", MUP_LIST_HREF, MUP_LIST_HREF]
        assert manager.get_device_state(SAMPLE_LFDI).mup_href == "/mup/new"
        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_a_readings_403_still_blocks_the_device_without_a_re_post(
        self, manager, mock_client
    ):
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        calls = _post_script(mock_client, [Sep2ProtocolError("forbidden", 403)])

        await manager._metering_cycle(SAMPLE_LFDI.lower())

        assert [path for path, _ in calls] == ["/mup/device1"]
        assert manager.get_device_state(SAMPLE_LFDI).telemetry_blocked is True
        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_a_re_post_without_a_location_posts_to_the_discovered_mup(
        self, manager, mock_client
    ):
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        calls = _post_script(
            mock_client, [Sep2ProtocolError("refused", 404), None, "/mup/found/ok"]
        )
        found = MirrorUsagePoint(
            href="/mup/found",
            m_rid=MRidtype(value=mup_mrid(SAMPLE_LFDI.lower())),
            device_lfdi=bytes.fromhex(SAMPLE_LFDI),
            role_flags=RoleFlagsType(value=b"\x00\x49"),
            service_category_kind=ServiceKind(value=0),
            status=1,
        )
        mock_client.get_list = AsyncMock(
            return_value=[MirrorUsagePointList(mirror_usage_point=[found], all=1, results=1)]
        )

        await manager._metering_cycle(SAMPLE_LFDI.lower())

        assert [path for path, _ in calls] == ["/mup/device1", MUP_LIST_HREF, "/mup/found"]
        await manager.shutdown()

    @pytest.mark.asyncio
    async def test_readings_after_the_re_post_advertise_the_read_back_rate(
        self, manager, mock_client
    ):
        now = 1_700_000_000
        manager._timebase.now = MagicMock(return_value=float(now))
        mock_client.get = AsyncMock(return_value=MagicMock(post_rate=300))
        manager.start_metering(SAMPLE_LFDI, post_rate=300)
        await manager._metering_cycle(SAMPLE_LFDI.lower())
        calls = _post_script(
            mock_client, [Sep2ProtocolError("refused", 404), "/mup/new", "/mup/new/ok"]
        )
        mock_client.get = AsyncMock(return_value=MagicMock(post_rate=30))

        await manager._metering_cycle(SAMPLE_LFDI.lower())

        advertised = {int(v) for v in re.findall(r"nextUpdateTime>(\d+)<", calls[2][1].decode())}
        assert advertised == {now + 30}
        await manager.shutdown()
