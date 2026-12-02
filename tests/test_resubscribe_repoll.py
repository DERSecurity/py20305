"""Subscribed resources are read again when a subscription is lost or re-established.

IEEE 2030.5-2023 §8.9.3.4 f) and g): clients SHOULD check their subscriptions
after a perceived loss of connectivity and SHOULD then poll their resources of
interest, the subscribed ones included, since a change made during the loss
sent no notification that arrived. The CSIP implementation guide (§5.2.5) has an
aggregator fall back to polling on perceived communications errors.

The same gap opens whenever a subscription is missing for a while: a server
status=1 cancellation, or a subscription the client re-creates. These tests pin
that the client reads the affected resources at once rather than waiting for
the next scheduled poll.
"""

from __future__ import annotations

from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from py20305.client.csip_client import CsipClient
from py20305.models.sep.sep import Notification
from py20305.subscription.manager import SubscriptionManager


@dataclass
class _Sub:
    subscribed_resource: str
    resource_type: str


class _FakeManager:
    """A subscription manager whose server accepts every subscription."""

    def __init__(self) -> None:
        self.active: dict[str, _Sub] = {}
        self.subscribe_calls: list[str] = []

    @property
    def active_subscriptions(self) -> list[_Sub]:
        return list(self.active.values())

    def resubscribe_suppressed(self, _resource: str) -> bool:
        return False

    async def subscribe(self, _sub_list: str, resource: str, rtype: str) -> _Sub:
        self.subscribe_calls.append(resource)
        sub = self.active.setdefault(resource, _Sub(resource, rtype))
        return sub

    def lose(self, resource: str) -> None:
        self.active.pop(resource, None)


def _client_with(manager: object) -> CsipClient:
    client = CsipClient("https://example.com")
    client._subscription_manager = manager  # type: ignore[assignment]
    return client


def _cancelled(resource: str) -> Notification:
    return Notification(subscribed_resource=resource, status=1, subscription_uri="/edev/1/sub/1")


def _mock_manager(resource_type: str | None) -> MagicMock:
    mgr = MagicMock(spec=SubscriptionManager)
    mgr.is_duplicate_notification.return_value = False
    mgr.should_process_notification.return_value = True
    mgr.resource_type_for.return_value = resource_type
    mgr.followup_delay.return_value = None
    return mgr


class TestStatusOneCancellation:
    @pytest.mark.asyncio
    async def test_a_cancelled_control_list_subscription_is_read_at_once(self) -> None:
        client = _client_with(_mock_manager("DERControlList"))
        with patch.object(
            client, "_do_poll_derp_targeted", new_callable=AsyncMock, return_value=True
        ) as targeted:
            await client._handle_notification(_cancelled("/derp/1/derc"))

        targeted.assert_awaited_once_with("/derp/1/derc")

    @pytest.mark.asyncio
    async def test_a_cancelled_fsa_list_subscription_is_read_at_once(self) -> None:
        client = _client_with(_mock_manager("FSAList"))
        with patch.object(client, "_do_poll_fsa", new_callable=AsyncMock) as poll_fsa:
            await client._handle_notification(_cancelled("/edev/1/fsa"))

        poll_fsa.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_an_untracked_cancelled_subscription_reads_nothing(self) -> None:
        client = _client_with(_mock_manager(None))
        with (
            patch.object(client, "_do_poll_derp", new_callable=AsyncMock) as poll_derp,
            patch.object(client, "_do_poll_fsa", new_callable=AsyncMock) as poll_fsa,
        ):
            await client._handle_notification(_cancelled("/edev/1/fsa"))

        poll_derp.assert_not_awaited()
        poll_fsa.assert_not_awaited()


class TestRecoveredConnection:
    @pytest.mark.asyncio
    async def test_a_brief_loss_reads_every_subscribed_resource(self) -> None:
        manager = _FakeManager()
        manager.active["/derp/1/dderc"] = _Sub("/derp/1/dderc", "DefaultDERControl")
        manager.active["/edev/1/fsa"] = _Sub("/edev/1/fsa", "FSAList")
        client = _client_with(manager)
        client._poll_failure_count = 1
        with (
            patch.object(client, "_auto_subscribe", new_callable=AsyncMock),
            patch.object(client, "trigger_rediscovery", new_callable=AsyncMock) as rediscover,
            patch.object(
                client, "_do_poll_derp_targeted", new_callable=AsyncMock, return_value=True
            ) as targeted,
            patch.object(client, "_do_poll_fsa", new_callable=AsyncMock) as poll_fsa,
        ):
            await client._note_successful_contact()

        rediscover.assert_not_awaited()
        targeted.assert_awaited_once_with("/derp/1/dderc")
        poll_fsa.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_program_list_subscription_reads_every_program(self) -> None:
        manager = _FakeManager()
        manager.active["/edev/1/fsa/1/derp"] = _Sub("/edev/1/fsa/1/derp", "DERProgramList")
        manager.active["/derp/1/derc"] = _Sub("/derp/1/derc", "DERControlList")
        client = _client_with(manager)
        client._poll_failure_count = 1
        with (
            patch.object(client, "_auto_subscribe", new_callable=AsyncMock),
            patch.object(client, "_do_poll_derp", new_callable=AsyncMock) as poll_derp,
            patch.object(client, "_do_poll_derp_targeted", new_callable=AsyncMock) as targeted,
        ):
            await client._note_successful_contact()

        poll_derp.assert_awaited_once()
        targeted.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_read_does_not_raise(self) -> None:
        manager = _FakeManager()
        manager.active["/edev/1/fsa"] = _Sub("/edev/1/fsa", "FSAList")
        client = _client_with(manager)
        client._poll_failure_count = 1
        with (
            patch.object(client, "_auto_subscribe", new_callable=AsyncMock),
            patch.object(
                client, "_do_poll_fsa", new_callable=AsyncMock, side_effect=RuntimeError("down")
            ),
        ):
            await client._note_successful_contact()

        assert client._poll_failure_count == 0


class TestReestablishedSubscription:
    @pytest.mark.asyncio
    async def test_a_first_subscription_is_not_read_again(self) -> None:
        manager = _FakeManager()
        client = _client_with(manager)
        with (
            patch.object(client, "_find_agg_sub_href", return_value="/edev/1/sub"),
            patch.object(
                client,
                "_compute_desired_subscriptions",
                return_value={("/derp/1/derc", "DERControlList")},
            ),
            patch.object(client, "_do_poll_derp_targeted", new_callable=AsyncMock) as targeted,
        ):
            await client._auto_subscribe()

        assert manager.subscribe_calls == ["/derp/1/derc"]
        targeted.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_lost_subscription_made_again_is_read_at_once(self) -> None:
        manager = _FakeManager()
        client = _client_with(manager)
        with (
            patch.object(client, "_find_agg_sub_href", return_value="/edev/1/sub"),
            patch.object(
                client,
                "_compute_desired_subscriptions",
                return_value={("/derp/1/derc", "DERControlList")},
            ),
            patch.object(
                client, "_do_poll_derp_targeted", new_callable=AsyncMock, return_value=True
            ) as targeted,
        ):
            await client._auto_subscribe()
            manager.lose("/derp/1/derc")
            await client._auto_subscribe()

        targeted.assert_awaited_once_with("/derp/1/derc")

    @pytest.mark.asyncio
    async def test_a_subscription_still_held_is_not_read_again(self) -> None:
        manager = _FakeManager()
        client = _client_with(manager)
        with (
            patch.object(client, "_find_agg_sub_href", return_value="/edev/1/sub"),
            patch.object(
                client,
                "_compute_desired_subscriptions",
                return_value={("/derp/1/derc", "DERControlList")},
            ),
            patch.object(client, "_do_poll_derp_targeted", new_callable=AsyncMock) as targeted,
        ):
            await client._auto_subscribe()
            await client._auto_subscribe()

        targeted.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_nothing_is_read_while_a_rediscovery_runs(self) -> None:
        client = _client_with(_FakeManager())
        with patch.object(client, "_do_poll_fsa", new_callable=AsyncMock) as poll_fsa:
            async with client._rediscovery_lock:
                await client._repoll_resources([("/edev/1/fsa", "FSAList")], "a test")

        poll_fsa.assert_not_awaited()
