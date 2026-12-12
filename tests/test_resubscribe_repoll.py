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
from py20305.client.errors import Sep2ProtocolError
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

        poll_fsa.assert_awaited_once_with(refresh_all=True)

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
        poll_fsa.assert_awaited_once_with(refresh_all=True)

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


def _real_manager(renewal_method: str = "post") -> tuple[SubscriptionManager, AsyncMock]:
    http = AsyncMock()
    counter = iter(range(1, 1000))
    http.post = AsyncMock(side_effect=lambda _href, _sub: f"/edev/1/sub/{next(counter)}")
    http.put = AsyncMock(return_value=None)
    manager = SubscriptionManager(
        client=http,
        notification_uri="https://client.example/notify",
        renewal_method=renewal_method,  # type: ignore[arg-type]
    )
    return manager, http


class TestReestablishedSubscription:
    @pytest.mark.asyncio
    async def test_a_first_subscription_is_not_read_again(self) -> None:
        manager, _http = _real_manager()
        client = CsipClient("https://example.com", subscription_manager=manager)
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

        targeted.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_lost_subscription_made_again_is_read_at_once(self) -> None:
        manager, _http = _real_manager()
        client = CsipClient("https://example.com", subscription_manager=manager)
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
            (held,) = manager.active_subscriptions
            manager.mark_cancelled(held.subscription_uri)
            await client._auto_subscribe()

        targeted.assert_awaited_once_with("/derp/1/derc")

    @pytest.mark.asyncio
    async def test_a_subscription_whose_record_was_removed_is_read_when_made_again(
        self,
    ) -> None:
        manager, _http = _real_manager()
        client = CsipClient("https://example.com", subscription_manager=manager)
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
            (held,) = manager.active_subscriptions
            manager._forget_subscription(held.subscription_uri)
            await client._auto_subscribe()

        targeted.assert_awaited_once_with("/derp/1/derc")

    @pytest.mark.asyncio
    async def test_a_subscription_still_held_is_not_read_again(self) -> None:
        manager, _http = _real_manager()
        client = CsipClient("https://example.com", subscription_manager=manager)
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
    async def test_a_put_renewal_the_server_no_longer_knows_is_reported(self) -> None:
        manager, http = _real_manager("put")
        reported: list[list[tuple[str, str]]] = []

        async def on_reestablished(resources: list[tuple[str, str]]) -> None:
            reported.append(resources)

        manager.on_reestablished = on_reestablished
        state = await manager.subscribe("/edev/1/sub", "/derp/1/derc", "DERControlList")
        assert state is not None
        await manager.report_reestablished()
        assert reported == []

        http.put = AsyncMock(side_effect=Sep2ProtocolError("gone", status_code=404))
        assert await manager.renew(state.subscription_uri)

        assert reported == [[("/derp/1/derc", "DERControlList")]]

    @pytest.mark.asyncio
    async def test_a_routine_put_renewal_is_not_reported(self) -> None:
        manager, _http = _real_manager("put")
        reported: list[list[tuple[str, str]]] = []

        async def on_reestablished(resources: list[tuple[str, str]]) -> None:
            reported.append(resources)

        manager.on_reestablished = on_reestablished
        state = await manager.subscribe("/edev/1/sub", "/derp/1/derc", "DERControlList")
        assert state is not None
        assert await manager.renew(state.subscription_uri)

        assert reported == []

    @pytest.mark.asyncio
    async def test_the_reconcile_poll_reads_what_it_made_again(self) -> None:
        manager, _http = _real_manager()
        client = CsipClient("https://example.com", subscription_manager=manager)
        await manager.subscribe("/edev/1/sub", "/derp/1/derc", "DERControlList")
        # A second subscription stays active, so the reconcile poll runs.
        await manager.subscribe("/edev/1/sub", "/edev", "EndDeviceList")
        control_list = next(
            s for s in manager.active_subscriptions if s.subscribed_resource == "/derp/1/derc"
        )
        manager.mark_cancelled(control_list.subscription_uri)

        async def reconcile(_href: str, **_kwargs: object) -> None:
            # The server's list lacks the subscription, so reconciliation makes it again.
            await manager.subscribe("/edev/1/sub", "/derp/1/derc", "DERControlList")

        with (
            patch.object(client, "_find_agg_sub_href", return_value="/edev/1/sub"),
            patch.object(manager, "reconcile_with_server", side_effect=reconcile),
            patch.object(
                client, "_do_poll_derp_targeted", new_callable=AsyncMock, return_value=True
            ) as targeted,
        ):
            await client._poll_sub_reconcile()

        targeted.assert_awaited_once_with("/derp/1/derc")

    @pytest.mark.asyncio
    async def test_a_read_during_a_rediscovery_is_deferred_until_it_ends(self) -> None:
        client = _client_with(_FakeManager())
        with (
            patch.object(client, "_do_poll_fsa", new_callable=AsyncMock) as poll_fsa,
            patch.object(client, "_schedule_notification_followup") as followup,
        ):
            async with client._rediscovery_lock:
                await client._repoll_resources([("/edev/1/fsa", "FSAList")], "a test")

        poll_fsa.assert_not_awaited()
        followup.assert_called_once_with("/edev/1/fsa", "FSAList", after_dedup_window=False)


class TestForcedFsaRefresh:
    @pytest.mark.asyncio
    async def test_a_read_after_a_gap_includes_the_subscribed_fsa_lists(self) -> None:
        client = _client_with(_FakeManager())
        with (
            patch.object(client, "_subscribed_fsa_hrefs", return_value={"/edev/1/fsa"}),
            patch(
                "py20305.client.csip_client.refresh_function_set_assignments",
                new_callable=AsyncMock,
                return_value=[],
            ) as refresh,
        ):
            await client._repoll_resources([("/edev/1/fsa", "FSAList")], "a test")

        assert refresh.await_args.kwargs["skip_hrefs"] is None

    @pytest.mark.asyncio
    async def test_the_scheduled_poll_still_skips_the_subscribed_fsa_lists(self) -> None:
        client = _client_with(_FakeManager())
        with (
            patch.object(client, "_subscribed_fsa_hrefs", return_value={"/edev/1/fsa"}),
            patch(
                "py20305.client.csip_client.refresh_function_set_assignments",
                new_callable=AsyncMock,
                return_value=[],
            ) as refresh,
        ):
            await client._do_poll_fsa()

        assert refresh.await_args.kwargs["skip_hrefs"] == {"/edev/1/fsa"}


class TestProgramPollRetriesReleases:
    @pytest.mark.asyncio
    async def test_the_program_poll_retries_pending_releases(self) -> None:
        client = CsipClient("https://example.com")
        with (
            patch(
                "py20305.client.csip_client.refresh_der_programs",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch("py20305.client.csip_client.refresh_der_controls", new_callable=AsyncMock),
            patch.object(
                client._event_processor, "settle_pending_removals", new_callable=AsyncMock
            ) as settle,
        ):
            await client._do_poll_derp()

        settle.assert_awaited_once()
