"""Integration tests for subscription system wiring."""

from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from py20305.client.csip_client import (
    _SERVER_RESTART_DETECTION_THRESHOLD,
    CsipClient,
)
from py20305.client.errors import Sep2ConnectionError, Sep2ListNotFoundError, Sep2ProtocolError
from py20305.client.state import EndDeviceState
from py20305.models.sep.sep import Notification
from py20305.subscription.manager import SubscriptionManager
from py20305.subscription.notification_server import NotificationServer


@pytest.fixture
def mock_http() -> AsyncMock:
    client = AsyncMock()
    client.post = AsyncMock(return_value="/edev/1/sub/1")
    client.delete = AsyncMock(return_value=200)
    client.close = AsyncMock()
    return client


@pytest.fixture
def sub_manager(mock_http: AsyncMock) -> SubscriptionManager:
    return SubscriptionManager(
        client=mock_http,
        notification_uri="https://agg:10443/notify",
    )


@pytest.fixture
def notification_server() -> NotificationServer:
    return NotificationServer(host="127.0.0.1", port=0, tls=None)


@pytest.fixture
def client(sub_manager: SubscriptionManager, notification_server: NotificationServer) -> CsipClient:
    c = CsipClient(
        "https://example.com",
        subscription_manager=sub_manager,
        notification_server=notification_server,
        # The periodic SubscriptionList reconcile is a separate mechanism with
        # its own tests, and leaving it armed makes this file's assertions
        # depend on task-scheduling order: rediscovery re-arms the poll, and
        # whether it gets a slot before rediscovery returns differs across
        # Python versions. When it does run, the mocked transport reports an
        # empty SubscriptionList, so it re-POSTs subscriptions that are in fact
        # present and any "did not re-POST" assertion here fails for a reason
        # that has nothing to do with what it is testing.
        reconcile_enabled=False,
    )
    return c


def _make_edev_state(
    *,
    sub_list_href: str | None = None,
    fsa_list_link_href: str | None = None,
    fsa_list_subscribable: bool = False,
    derp_list_subscribable: bool = False,
) -> EndDeviceState:
    """Create a minimal EndDeviceState with optional subscription/FSA links."""
    device = MagicMock()
    device.function_set_assignments_list_link = None
    device.subscription_list_link = None
    if fsa_list_link_href:
        fsa_link = MagicMock()
        fsa_link.href = fsa_list_link_href
        device.function_set_assignments_list_link = fsa_link
    if sub_list_href:
        sub_link = MagicMock()
        sub_link.href = sub_list_href
        device.subscription_list_link = sub_link

    state = EndDeviceState(
        device=device,
        href="/edev/1",
        lfdi=b"\xab\xcd",
        subscription_list_href=sub_list_href,
        fsa_list_subscribable=fsa_list_subscribable,
        derp_list_subscribable=derp_list_subscribable,
    )
    return state


_STANDBY_EDEV_LIST = "/standby/edev"


def _standby(
    client: CsipClient,
    *,
    lists_own_end_device: bool = False,
    serves_end_device: bool = False,
    served_lfdi: bytes = b"\xab\xcd",
) -> contextlib.AbstractContextManager[object]:
    """Make the client's transport a standby taken over in a failover, whose
    DeviceCapability links an EndDeviceList the previous server did not use.

    It refuses the EndDevice at /edev/1 unless ``serves_end_device``, and then
    serves it with ``served_lfdi``.
    """
    own_lfdi = bytes.fromhex(client._own_lfdi or "")

    async def get(href: str, _model: object, **_kw: object) -> object:
        if href == client._dcap_path:
            dcap = MagicMock()
            dcap.end_device_list_link.href = _STANDBY_EDEV_LIST
            return dcap
        if href == "/edev/1" and serves_end_device:
            return MagicMock(l_fdi=served_lfdi)
        raise Sep2ProtocolError("refused", 403)

    async def get_list(href: str, _model: object, **_kw: object) -> list[object]:
        assert href == _STANDBY_EDEV_LIST
        page = MagicMock()
        page.end_device = [MagicMock(l_fdi=own_lfdi)] if lists_own_end_device else []
        return [page]

    return patch.multiple(
        client._http, get=AsyncMock(side_effect=get), get_list=AsyncMock(side_effect=get_list)
    )


class TestAutoSubscribe:
    @pytest.mark.asyncio
    async def test_auto_subscribe_after_connect(
        self, client: CsipClient, sub_manager: SubscriptionManager
    ):
        """connect() should auto-subscribe when subscription_list_href is present."""
        edev_state = _make_edev_state(
            sub_list_href="/edev/1/sub",
            fsa_list_link_href="/edev/1/fsa",
            fsa_list_subscribable=True,
        )
        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:

            async def populate_state(http, state, **_kw):
                state.end_devices["/edev/1"] = edev_state

            mock_disc.side_effect = populate_state
            await client.connect()

        assert len(sub_manager.active_subscriptions) == 1
        assert sub_manager.active_subscriptions[0].subscribed_resource == "/edev/1/fsa"

    @pytest.mark.asyncio
    async def test_no_subscribe_without_sub_list_href(
        self, client: CsipClient, sub_manager: SubscriptionManager
    ):
        """No subscriptions created when EndDevice lacks SubscriptionListLink."""
        edev_state = _make_edev_state(fsa_list_link_href="/edev/1/fsa")
        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:

            async def populate_state(http, state, **_kw):
                state.end_devices["/edev/1"] = edev_state

            mock_disc.side_effect = populate_state
            await client.connect()

        assert len(sub_manager.active_subscriptions) == 0

    @pytest.mark.asyncio
    async def test_no_subscribe_without_manager(self):
        """CsipClient without subscription_manager skips auto-subscribe."""
        c = CsipClient("https://example.com")
        with patch("py20305.client.csip_client.discover", new_callable=AsyncMock):
            await c.connect()
        # No error raised


class TestHandleNotification:
    @pytest.mark.asyncio
    async def test_status_0_triggers_poll_for_control_resource(
        self, client: CsipClient, sub_manager: SubscriptionManager
    ):
        """Status 0 on a control resource should record notification and trigger poll."""
        notification = MagicMock(spec=Notification)
        notification.status = 0
        notification.subscribed_resource = "/edev/1/fsa/1/derp/1/derc"
        notification.subscription_uri = "/edev/1/sub/1"

        with patch.object(client, "_do_poll_derp", new_callable=AsyncMock) as mock_poll:
            await client._handle_notification(notification)
            mock_poll.assert_awaited_once()

        assert len(sub_manager.notifications) == 1
        assert sub_manager.notifications[0].subscribed_resource == "/edev/1/fsa/1/derp/1/derc"

    @pytest.mark.asyncio
    async def test_control_notification_records_ancestry_before_targeted_fetch(
        self, client: CsipClient, sub_manager: SubscriptionManager
    ):
        """The DERControlList targeted fetch must record parent ancestry BEFORE it
        awaits.

        The server sends a sibling DERProgramList notification alongside the
        DERControlList one (its DERControlListLink.all count changed). Recording
        ancestry only after the fetch's awaits lets that sibling race ahead into
        a redundant full re-poll during the await window. Assert the parent path
        is already in the dedup cache by the time the fetch is awaited.
        """
        seen: dict[str, bool] = {}

        async def fake_targeted(resource: str) -> bool:
            seen["parent_recorded"] = "/FDA-SGA-TFA/derp" in sub_manager._dedup_cache
            return True

        notification = MagicMock(spec=Notification)
        notification.status = 0
        notification.subscribed_resource = "/FDA-SGA-TFA/derp/3/derc"
        notification.subscription_uri = "/edev/1/sub/1"

        with patch.object(client, "_do_poll_derp_targeted", side_effect=fake_targeted):
            await client._handle_notification(notification)

        assert seen["parent_recorded"] is True

    @pytest.mark.asyncio
    async def test_status_0_triggers_rediscovery_for_structural_resource(
        self, client: CsipClient, sub_manager: SubscriptionManager
    ):
        """Status 0 on a structural resource (FSA) should trigger rediscovery."""
        notification = MagicMock(spec=Notification)
        notification.status = 0
        notification.subscribed_resource = "/edev/1/fsa"
        notification.subscription_uri = "/edev/1/sub/1"

        with patch.object(client, "trigger_rediscovery", new_callable=AsyncMock) as mock_redisc:
            await client._handle_notification(notification)
            mock_redisc.assert_awaited_once()

        assert len(sub_manager.notifications) == 1
        assert sub_manager.notifications[0].subscribed_resource == "/edev/1/fsa"

    @pytest.mark.asyncio
    async def test_status_1_marks_cancelled(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """Status 1 should mark subscription cancelled and clean notifications."""
        # Create a subscription first
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")

        notification = MagicMock(spec=Notification)
        notification.status = 1
        notification.subscribed_resource = "/edev/1/fsa"
        notification.subscription_uri = "/edev/1/sub/1"

        await client._handle_notification(notification)
        assert sub_manager.active_subscriptions == []

    @pytest.mark.asyncio
    async def test_status_2_marks_cancelled_records_and_rediscovers(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """Status 2 (resource moved, rule h): mark cancelled, record the new URI,
        and rediscover so we re-subscribe at the resource's new location."""
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")

        notification = MagicMock(spec=Notification)
        notification.status = 2
        notification.subscribed_resource = "/edev/1/fsa"
        notification.subscription_uri = "/edev/1/sub/1"
        notification.new_resource_uri = "/edev/2/fsa"

        with patch.object(client, "trigger_rediscovery", new_callable=AsyncMock) as mock_redisc:
            await client._handle_notification(notification)
        assert sub_manager.active_subscriptions == []
        assert len(sub_manager.notifications) == 1
        assert sub_manager.notifications[0].new_resource_uri == "/edev/2/fsa"
        mock_redisc.assert_awaited_once()  # rediscovers to follow the move

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [2, 3, 4])
    async def test_a_terminating_status_with_an_absolute_uri_ends_the_path_held_subscription(
        self,
        client: CsipClient,
        sub_manager: SubscriptionManager,
        mock_http: AsyncMock,
        status: int,
    ):
        """The client holds the subscription under the path its Location
        gave; the server names it with an absolute URI. Status 2, 3 and 4
        end that subscription as status 1 does."""
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")

        notification = MagicMock(spec=Notification)
        notification.status = status
        notification.subscribed_resource = "/edev/1/fsa"
        notification.subscription_uri = "https://example.com:8443/edev/1/sub/1"
        notification.new_resource_uri = None

        with patch.object(client, "trigger_rediscovery", new_callable=AsyncMock):
            await client._handle_notification(notification)
        assert sub_manager.active_subscriptions == []

    @pytest.mark.asyncio
    async def test_status_1_suppresses_resubscribe(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """Status 1 (canceled, no info): mark cancelled AND suppress auto-resub so
        we honour the cancellation (poll-only) instead of re-subscribing."""
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")

        notification = MagicMock(spec=Notification)
        notification.status = 1
        notification.subscribed_resource = "/edev/1/fsa"
        notification.subscription_uri = "/edev/1/sub/1"

        await client._handle_notification(notification)
        assert sub_manager.active_subscriptions == []
        assert sub_manager.resubscribe_suppressed("/edev/1/fsa") is True

    @pytest.mark.asyncio
    async def test_status_1_for_a_subscription_the_client_cancelled_is_ignored(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """A server may answer the client's own DELETE with a status=1
        notification (IEEE 2030.5 8.6.3.4: a server that removes a subscription
        sends one). The client ended that subscription, so the notification is
        not a server cancellation to honor: the resource stays subscribable."""
        state = await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")
        assert state is not None
        assert await sub_manager.cancel(state.subscription_uri)

        notification = MagicMock(spec=Notification)
        notification.status = 1
        notification.subscribed_resource = "/edev/1/fsa"
        notification.subscription_uri = state.subscription_uri

        await client._handle_notification(notification)
        assert sub_manager.resubscribe_suppressed("/edev/1/fsa") is False

    @pytest.mark.asyncio
    async def test_status_1_with_an_absolute_uri_cancels_a_subscription_held_by_its_path(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """The client holds the subscription under the path its Location gave,
        and the server names it with an absolute subscriptionURI: the same
        subscription, so the cancellation is honored."""
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")

        notification = MagicMock(spec=Notification)
        notification.status = 1
        notification.subscribed_resource = "/edev/1/fsa"
        notification.subscription_uri = "https://example.com:8443/edev/1/sub/1"

        await client._handle_notification(notification)
        assert sub_manager.active_subscriptions == []
        assert sub_manager.resubscribe_suppressed("/edev/1/fsa") is True

    @pytest.mark.asyncio
    async def test_status_1_with_a_path_cancels_a_subscription_held_by_an_absolute_uri(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """The reverse: the subscription is held under an absolute URI and the
        server names it by its path."""
        mock_http.post = AsyncMock(return_value="https://example.com:8443/edev/1/sub/1")
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")

        notification = MagicMock(spec=Notification)
        notification.status = 1
        notification.subscribed_resource = "/edev/1/fsa"
        notification.subscription_uri = "/edev/1/sub/1"

        await client._handle_notification(notification)
        assert sub_manager.active_subscriptions == []
        assert sub_manager.resubscribe_suppressed("/edev/1/fsa") is True

    @pytest.mark.asyncio
    async def test_status_1_with_an_absolute_uri_for_a_subscription_the_client_cancelled_is_ignored(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """The answer to the client's own DELETE names the subscription with an
        absolute URI: still not a subscription the client holds."""
        state = await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")
        assert state is not None
        assert await sub_manager.cancel(state.subscription_uri)

        notification = MagicMock(spec=Notification)
        notification.status = 1
        notification.subscribed_resource = "/edev/1/fsa"
        notification.subscription_uri = "https://example.com:8443/edev/1/sub/1"

        await client._handle_notification(notification)
        assert sub_manager.resubscribe_suppressed("/edev/1/fsa") is False

    @pytest.mark.asyncio
    async def test_status_1_naming_another_resource_s_subscription_is_ignored(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """The client holds the URI for a different resource, as after a server
        handed a number out again: the notification does not cancel a
        subscription the client holds, so nothing is suppressed or cancelled."""
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/der", "DERList")

        notification = MagicMock(spec=Notification)
        notification.status = 1
        notification.subscribed_resource = "/edev/1/fsa"
        notification.subscription_uri = "/edev/1/sub/1"

        await client._handle_notification(notification)
        assert sub_manager.resubscribe_suppressed("/edev/1/fsa") is False
        assert [s.subscribed_resource for s in sub_manager.active_subscriptions] == ["/edev/1/der"]

    @pytest.mark.asyncio
    async def test_cancellation_after_change_is_not_deduped(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """A status=1 cancellation must survive dedup when a status=0 change for
        the same resource arrived within the dedup window.

        Conformance regression: the server sends a structural change
        (status=0) and then cancels the FSA subscription (status=1) for the
        same resource. Dedup keyed on resource alone swallowed the
        cancellation, so it was never honored -- the sub stayed active.
        """
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")

        change = MagicMock(spec=Notification)
        change.status = 0
        change.subscribed_resource = "/edev/1/fsa"
        change.subscription_uri = "/edev/1/sub/1"

        cancel = MagicMock(spec=Notification)
        cancel.status = 1
        cancel.subscribed_resource = "/edev/1/fsa"
        cancel.subscription_uri = "/edev/1/sub/1"

        with patch.object(client, "trigger_rediscovery", new_callable=AsyncMock):
            await client._handle_notification(change)  # status=0 populates dedup cache
            await client._handle_notification(cancel)  # status=1 must not be deduped

        assert sub_manager.active_subscriptions == []
        assert sub_manager.resubscribe_suppressed("/edev/1/fsa") is True

    @pytest.mark.asyncio
    async def test_status_3_marks_cancelled(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")

        notification = MagicMock(spec=Notification)
        notification.status = 3
        notification.subscribed_resource = "/edev/1/fsa"
        notification.subscription_uri = "/edev/1/sub/1"

        await client._handle_notification(notification)
        assert sub_manager.active_subscriptions == []

    @pytest.mark.asyncio
    async def test_status_4_marks_cancelled(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")

        notification = MagicMock(spec=Notification)
        notification.status = 4
        notification.subscribed_resource = "/edev/1/fsa"
        notification.subscription_uri = "/edev/1/sub/1"

        with patch.object(client, "trigger_rediscovery", new_callable=AsyncMock):
            await client._handle_notification(notification)
        assert sub_manager.active_subscriptions == []

    @pytest.mark.asyncio
    async def test_no_manager_is_noop(self):
        """CsipClient without manager ignores notifications."""
        c = CsipClient("https://example.com")
        notification = MagicMock(spec=Notification)
        notification.status = 0
        await c._handle_notification(notification)


class TestResubscribeSuppression:
    @pytest.mark.asyncio
    async def test_auto_subscribe_honours_then_clears_suppression(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """Auto-subscribe skips a status=1-suppressed resource; clearing the
        suppression (as a reconnect does) re-enables it."""
        client._state.end_devices["/edev/1"] = _make_edev_state(
            sub_list_href="/edev/1/sub",
            fsa_list_link_href="/edev/1/fsa",
            fsa_list_subscribable=True,
        )

        with patch.object(sub_manager, "subscribe", new_callable=AsyncMock) as mock_sub:
            sub_manager.suppress_resubscribe("/edev/1/fsa")
            await client._auto_subscribe()
            assert "/edev/1/fsa" not in [c.args[1] for c in mock_sub.await_args_list]

            mock_sub.reset_mock()
            sub_manager.clear_resubscribe_suppression()
            await client._auto_subscribe()
            assert "/edev/1/fsa" in [c.args[1] for c in mock_sub.await_args_list]

    @pytest.mark.asyncio
    async def test_rediscovery_persists_resubscribe_suppression(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """A status=1 cancellation survives rediscovery: rediscovery
        is frequent and must not undo an honoured server cancellation."""
        sub_manager.suppress_resubscribe("/edev/1/fsa")
        assert sub_manager.resubscribe_suppressed("/edev/1/fsa") is True

        with patch("py20305.client.csip_client.discover", new_callable=AsyncMock):
            await client.trigger_rediscovery()

        assert sub_manager.resubscribe_suppressed("/edev/1/fsa") is True

    @pytest.mark.asyncio
    async def test_upstream_restart_clears_resubscribe_suppression(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """A genuine reconnect (upstream restart: sustained poll failures then
        recovery) clears suppression so every desired resource is re-attempted
        from a clean session."""
        sub_manager.suppress_resubscribe("/edev/1/fsa")
        client._poll_failure_count = _SERVER_RESTART_DETECTION_THRESHOLD

        with patch.object(client, "trigger_rediscovery", new_callable=AsyncMock):
            await client._note_successful_contact()

        assert sub_manager.resubscribe_suppressed("/edev/1/fsa") is False

    @pytest.mark.asyncio
    async def test_brief_blip_recovery_keeps_suppression(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """A brief blip (failures below the restart threshold) is not a reconnect:
        the server's subscription store is intact, so the honoured cancellation
        must survive."""
        sub_manager.suppress_resubscribe("/edev/1/fsa")
        client._poll_failure_count = 1  # below _SERVER_RESTART_DETECTION_THRESHOLD

        with patch.object(client, "_auto_subscribe", new_callable=AsyncMock):
            await client._note_successful_contact()

        assert sub_manager.resubscribe_suppressed("/edev/1/fsa") is True

    @pytest.mark.asyncio
    async def test_rediscovery_rearms_polls_when_discover_fails(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """A rediscovery whose discover() fails (server unreachable mid-reconnect)
        must still re-arm the poll scheduler.

        Rediscovery tears the scheduler down and rebuilds it empty before
        discover(). If discover() then raises and _start_polls() is skipped, the
        scheduler is left with no tasks -- crucially no connectivity heartbeat --
        so server_alive can never recover (telemetry keeps last_contact fresh but
        never chain-validates). The failure path must re-arm polls, and must not
        propagate the error out of trigger_rediscovery.
        """
        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:
            mock_disc.side_effect = RuntimeError("server unreachable mid-rediscovery")
            with patch.object(client, "_start_polls") as mock_start_polls:
                await client.trigger_rediscovery()  # must not raise

        mock_start_polls.assert_called()


class TestLifecycle:
    @pytest.mark.asyncio
    async def test_shutdown_cancels_subscriptions(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")
        assert len(sub_manager.active_subscriptions) == 1

        await client.shutdown()
        mock_http.delete.assert_called()

    @pytest.mark.asyncio
    async def test_shutdown_stops_notification_server(
        self, client: CsipClient, notification_server: NotificationServer
    ):
        await notification_server.start()
        assert notification_server.running

        await client.shutdown()
        assert not notification_server.running

    @pytest.mark.asyncio
    async def test_shutdown_is_not_held_by_a_server_that_never_answers(
        self,
        client: CsipClient,
        sub_manager: SubscriptionManager,
        notification_server: NotificationServer,
        mock_http: AsyncMock,
    ):
        """A DELETE nobody answers is abandoned by default, and the listener still stops."""
        await notification_server.start()
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")

        async def never_answered(_uri: str) -> int:
            await asyncio.sleep(3600)
            return 200

        mock_http.delete = AsyncMock(side_effect=never_answered)

        loop = asyncio.get_running_loop()
        start = loop.time()
        await client.shutdown()

        # The default bound is 2 s.
        assert loop.time() - start < 4.0
        mock_http.delete.assert_awaited_once()
        assert not notification_server.running
        assert sub_manager.active_subscriptions == []

    @pytest.mark.asyncio
    async def test_rediscovery_keeps_stable_subscriptions(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """Rediscovery keeps subscriptions to unchanged resources WITHOUT re-POSTing.

        Regression for the rediscovery<->renewal loop: re-POSTing a kept
        subscription on every rediscovery makes some servers echo a
        current-state notification, which the aggregator classifies as a
        structural change and rediscovers again -- an infinite loop hammering
        the server. A rediscovery with unchanged subscription membership must
        issue zero subscription writes (no renewal POST, no DELETE).
        """
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")
        original_uri = sub_manager.active_subscriptions[0].subscription_uri

        edev_state = _make_edev_state(
            sub_list_href="/edev/1/sub",
            fsa_list_link_href="/edev/1/fsa",
            fsa_list_subscribable=True,
        )

        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:

            async def populate_state(http, state, **_kw):
                state.end_devices["/edev/1"] = edev_state

            mock_disc.side_effect = populate_state
            mock_http.post.reset_mock()
            mock_http.delete.reset_mock()
            await client.trigger_rediscovery()

        # Subscription kept as-is -- no renewal POST, no DELETE
        assert len(sub_manager.active_subscriptions) == 1
        assert sub_manager.active_subscriptions[0].subscription_uri == original_uri
        mock_http.delete.assert_not_called()
        mock_http.post.assert_not_called()  # no re-POST -> no notification echo

    @pytest.mark.asyncio
    async def test_rediscovery_converges_when_server_echoes_subscription(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """End-to-end convergence: a server that echoes a structural notification
        on every subscription POST must NOT drive an unbounded rediscovery loop.

        This reproduces a failure seen in the field: before the fix, rediscovery re-POSTed
        kept subscriptions, the server echoed a current-state notification, that
        echo set the rediscovery-pending flag, and the loop re-ran forever. With
        the fix, rediscovery keeps subscriptions without re-POSTing, so no echo
        is provoked and it settles in a single pass.

        The asyncio.wait_for timeout means a regression FAILS fast here (the old
        behavior would spin until the timeout) instead of hanging the suite.
        """
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")
        edev_state = _make_edev_state(
            sub_list_href="/edev/1/sub",
            fsa_list_link_href="/edev/1/fsa",
            fsa_list_subscribable=True,
        )

        discover_calls = 0

        async def populate_state(http, state, **_kw):
            nonlocal discover_calls
            discover_calls += 1
            state.end_devices["/edev/1"] = edev_state

        # Model the echoing server: any subscription (re)POST makes it echo a structural
        # notification, which (arriving mid-run) forces another rediscovery pass.
        async def echo_on_post(*_args, **_kwargs):
            client._rediscovery_pending = True
            return "/edev/1/sub/1"

        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:
            mock_disc.side_effect = populate_state
            mock_http.post.reset_mock()
            mock_http.post.side_effect = echo_on_post
            await asyncio.wait_for(client.trigger_rediscovery(), timeout=5.0)

        # Converged: no re-POST -> echo never fired -> exactly one rediscovery pass
        mock_http.post.assert_not_called()
        assert discover_calls == 1

    @pytest.mark.asyncio
    async def test_rediscovery_loop_is_bounded_under_persistent_pending(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """Safety net: if something keeps re-setting the rediscovery-pending flag
        every pass (e.g. a server echoing a structural notification on every write),
        the loop must stop after a bounded number of passes instead of spinning
        forever."""
        from py20305.client import csip_client as cc

        edev_state = _make_edev_state(fsa_list_link_href="/edev/1/fsa")
        discover_calls = 0

        async def populate_and_repend(http, state, **_kw):
            nonlocal discover_calls
            discover_calls += 1
            state.end_devices["/edev/1"] = edev_state
            # Simulate a structural echo arriving during every pass.
            client._rediscovery_pending = True

        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:
            mock_disc.side_effect = populate_and_repend
            await asyncio.wait_for(client.trigger_rediscovery(), timeout=5.0)

        # Ran exactly the cap, then stopped -- not an unbounded loop.
        assert discover_calls == cc._MAX_REDISCOVERY_PASSES


class TestNotificationServerStart:
    @pytest.mark.asyncio
    async def test_connect_starts_notification_server(
        self, client: CsipClient, notification_server: NotificationServer
    ):
        """connect() should start the notification server before discovery."""
        with patch("py20305.client.csip_client.discover", new_callable=AsyncMock):
            await client.connect()
        assert notification_server.running

        await client.shutdown()


class TestRenewalLifecycle:
    @pytest.mark.asyncio
    async def test_renewal_task_created_after_connect(
        self, client: CsipClient, sub_manager: SubscriptionManager
    ):
        """connect() should create a renewal task when active subscriptions exist."""
        edev_state = _make_edev_state(
            sub_list_href="/edev/1/sub",
            fsa_list_link_href="/edev/1/fsa",
            fsa_list_subscribable=True,
        )
        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:

            async def populate_state(http, state, **_kw):
                state.end_devices["/edev/1"] = edev_state

            mock_disc.side_effect = populate_state
            await client.connect()

        assert client._renewal_task is not None
        assert not client._renewal_task.done()

        await client.shutdown()

    @pytest.mark.asyncio
    async def test_no_renewal_task_without_subscriptions(
        self, client: CsipClient, sub_manager: SubscriptionManager
    ):
        """connect() should not create a renewal task when no subscriptions exist."""
        edev_state = _make_edev_state(fsa_list_link_href="/edev/1/fsa")
        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:

            async def populate_state(http, state, **_kw):
                state.end_devices["/edev/1"] = edev_state

            mock_disc.side_effect = populate_state
            await client.connect()

        assert client._renewal_task is None

    @pytest.mark.asyncio
    async def test_shutdown_cancels_renewal_task(
        self, client: CsipClient, sub_manager: SubscriptionManager
    ):
        """shutdown() should cancel the renewal task."""
        edev_state = _make_edev_state(
            sub_list_href="/edev/1/sub",
            fsa_list_link_href="/edev/1/fsa",
            fsa_list_subscribable=True,
        )
        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:

            async def populate_state(http, state, **_kw):
                state.end_devices["/edev/1"] = edev_state

            mock_disc.side_effect = populate_state
            await client.connect()

        task = client._renewal_task
        assert task is not None

        await client.shutdown()
        assert task.done()

    @pytest.mark.asyncio
    async def test_rediscovery_restarts_renewal_task(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """Rediscovery should cancel old renewal task and start a new one."""
        edev_state = _make_edev_state(
            sub_list_href="/edev/1/sub",
            fsa_list_link_href="/edev/1/fsa",
            fsa_list_subscribable=True,
        )
        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:

            async def populate_state(http, state, **_kw):
                state.end_devices["/edev/1"] = edev_state

            mock_disc.side_effect = populate_state
            await client.connect()

        old_task = client._renewal_task
        assert old_task is not None

        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:

            async def populate_state2(http, state, **_kw):
                state.end_devices["/edev/1"] = edev_state

            mock_disc.side_effect = populate_state2
            mock_http.post.return_value = "/edev/1/sub/2"
            await client.trigger_rediscovery()

        assert old_task.done()
        assert client._renewal_task is not None
        assert client._renewal_task is not old_task

        await client.shutdown()


class TestNotificationFiltering:
    @pytest.mark.asyncio
    async def test_duplicate_structural_notification_ignored(
        self, client: CsipClient, sub_manager: SubscriptionManager
    ):
        """Second structural notification for same resource within dedup window is ignored.

        Dedup is only applied to structural paths (/edev, /fsa, /derp without /derc).
        /derc notifications intentionally bypass dedup because the targeted-fetch
        handler is cheap and burst notifications carry distinct state -- see
        test_control_notification_burst_bypasses_dedup for that contract.
        """
        notification = MagicMock(spec=Notification)
        notification.status = 0
        notification.subscribed_resource = "/edev/1/fsa"
        notification.subscription_uri = "/edev/1/sub/1"

        with patch.object(client, "trigger_rediscovery", new_callable=AsyncMock) as mock_redisc:
            await client._handle_notification(notification)
            mock_redisc.assert_awaited_once()

            # Second notification for same resource should be deduped
            await client._handle_notification(notification)
            # Still only one call
            mock_redisc.assert_awaited_once()

        # Only one notification stored (second was dropped by dedup)
        assert len(sub_manager.notifications) == 1

    @pytest.mark.asyncio
    async def test_non_list_subscription_filters_list_notifications(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """Non-list subscription should filter notifications for a different resource."""
        # Create a non-list subscription (e.g., DefaultDERControl)
        mock_http.post.return_value = "/edev/1/sub/99"
        await sub_manager.subscribe(
            "/edev/1/sub", "/edev/1/fsa/1/derp/1/dderc", "DefaultDERControl"
        )

        notification = MagicMock(spec=Notification)
        notification.status = 0
        # Notification comes for a different resource than what was subscribed
        notification.subscribed_resource = "/edev/1/fsa/1/derp/1/derc"
        notification.subscription_uri = "/edev/1/sub/99"

        with patch.object(client, "_do_poll_derp", new_callable=AsyncMock) as mock_poll:
            await client._handle_notification(notification)
            mock_poll.assert_not_awaited()

        assert len(sub_manager.notifications) == 0

    @pytest.mark.asyncio
    async def test_list_subscription_allows_notifications(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """List subscription should allow notifications for child resources."""
        # Create a list subscription
        mock_http.post.return_value = "/edev/1/sub/50"
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa/1/derp/1/derc", "DERControlList")

        notification = MagicMock(spec=Notification)
        notification.status = 0
        notification.subscribed_resource = "/edev/1/fsa/1/derp/1/derc/5"
        notification.subscription_uri = "/edev/1/sub/50"

        with patch.object(client, "_do_poll_derp", new_callable=AsyncMock) as mock_poll:
            await client._handle_notification(notification)
            mock_poll.assert_awaited_once()


class TestStartupValidation:
    @pytest.mark.asyncio
    async def test_restore_validate_subscribe_lifecycle(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """Restored checkpoint -> validate removes stale -> auto_subscribe fills gaps."""
        # Simulate a restored checkpoint with a stale subscription
        sub_manager.restore_from_checkpoint(
            {
                "subscriptions": [
                    {
                        "subscription_uri": "/edev/1/sub/old",
                        "subscribed_resource": "/edev/1/fsa",
                        "notification_uri": "https://agg:10443/notify",
                        "resource_type": "FSAList",
                        "status": "active",
                        "created_at": 0.0,
                    }
                ]
            }
        )
        assert len(sub_manager.active_subscriptions) == 1

        # Make validation fail (stale sub), but new subscribe succeed
        mock_http.post.side_effect = [Exception("expired"), "/edev/1/sub/new"]

        edev_state = _make_edev_state(
            sub_list_href="/edev/1/sub",
            fsa_list_link_href="/edev/1/fsa",
            fsa_list_subscribable=True,
        )
        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:

            async def populate_state(http, state, **_kw):
                state.end_devices["/edev/1"] = edev_state

            mock_disc.side_effect = populate_state
            await client.connect()

        # Stale sub removed, new sub created by auto_subscribe
        assert len(sub_manager.active_subscriptions) == 1
        assert sub_manager.active_subscriptions[0].subscription_uri == "/edev/1/sub/new"

        await client.shutdown()

    @pytest.mark.asyncio
    async def test_valid_restored_sub_not_duplicated(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """Valid restored sub is kept; auto_subscribe dedup prevents double-POST."""
        sub_manager.restore_from_checkpoint(
            {
                "subscriptions": [
                    {
                        "subscription_uri": "/edev/1/sub/1",
                        "subscribed_resource": "/edev/1/fsa",
                        "notification_uri": "https://agg:10443/notify",
                        "resource_type": "FSAList",
                        "status": "active",
                        "created_at": 0.0,
                    }
                ]
            }
        )

        # Renewal succeeds
        mock_http.post.return_value = "/edev/1/sub/1"

        edev_state = _make_edev_state(
            sub_list_href="/edev/1/sub",
            fsa_list_link_href="/edev/1/fsa",
            fsa_list_subscribable=True,
        )
        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:

            async def populate_state(http, state, **_kw):
                state.end_devices["/edev/1"] = edev_state

            mock_disc.side_effect = populate_state
            await client.connect()

        # Still just 1 subscription (dedup prevented double-POST)
        assert len(sub_manager.active_subscriptions) == 1
        assert sub_manager.active_subscriptions[0].subscription_uri == "/edev/1/sub/1"

        await client.shutdown()


class TestPollSuppression:
    @pytest.mark.asyncio
    async def test_connect_suppresses_polls_for_subscribed_resources(
        self, client: CsipClient, sub_manager: SubscriptionManager
    ):
        """connect() should suppress poll keys covered by active subscriptions."""
        edev_state = _make_edev_state(
            sub_list_href="/edev/1/sub",
            fsa_list_link_href="/edev/1/fsa",
            fsa_list_subscribable=True,
        )
        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:

            async def populate_state(http, state, **_kw):
                state.end_devices["/edev/1"] = edev_state

            mock_disc.side_effect = populate_state
            await client.connect()

        # FSAList subscription -> suppresses "fsa" poll key
        assert "fsa" in client._scheduler.suppressed_keys

        await client.shutdown()

    @pytest.mark.asyncio
    async def test_cancellation_unsuppresses_polls(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """Cancellation notification should unsuppress the poll key."""
        # Create an FSAList subscription
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")
        client._update_poll_suppression()
        assert "fsa" in client._scheduler.suppressed_keys

        # Simulate cancellation notification
        notification = MagicMock(spec=Notification)
        notification.status = 1
        notification.subscribed_resource = "/edev/1/fsa"
        notification.subscription_uri = "/edev/1/sub/1"

        await client._handle_notification(notification)

        assert "fsa" not in client._scheduler.suppressed_keys

    @pytest.mark.asyncio
    async def test_partial_fsa_cancellation_keeps_fsa_poll_active(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """One edev's FSA subscribed, another's cancelled: the fsa poll must stay
        active to observe the cancelled one, not be suppressed by the still-
        subscribed sibling."""
        client._state.end_devices["/edev/1"] = _make_edev_state(fsa_list_link_href="/edev/1/fsa")
        client._state.end_devices["/edev/2"] = _make_edev_state(fsa_list_link_href="/edev/2/fsa")
        # /edev/1/fsa actively subscribed; /edev/2/fsa is poll-only (cancelled).
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")

        client._update_poll_suppression()

        assert "fsa" not in client._scheduler.suppressed_keys

    @pytest.mark.asyncio
    async def test_all_fsa_subscribed_suppresses_fsa_poll(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """When every discovered FSA list is subscribed, the fsa poll is suppressed
        (nothing left to poll)."""
        client._state.end_devices["/edev/1"] = _make_edev_state(fsa_list_link_href="/edev/1/fsa")
        client._state.end_devices["/edev/2"] = _make_edev_state(fsa_list_link_href="/edev/2/fsa")
        # Distinct Locations so both subscriptions register (dict is keyed by URI).
        mock_http.post.side_effect = ["/edev/1/sub/1", "/edev/2/sub/1"]
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")
        await sub_manager.subscribe("/edev/2/sub", "/edev/2/fsa", "FSAList")

        client._update_poll_suppression()

        assert "fsa" in client._scheduler.suppressed_keys

    @pytest.mark.asyncio
    async def test_fsa_poll_skips_subscribed_lists(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """_do_poll_fsa passes actively-subscribed FSA hrefs as skip_hrefs so the
        refresh doesn't re-fetch a subscribed resource (rule r)."""
        client._state.end_devices["/edev/1"] = _make_edev_state(fsa_list_link_href="/edev/1/fsa")
        client._state.end_devices["/edev/2"] = _make_edev_state(fsa_list_link_href="/edev/2/fsa")
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")

        with patch(
            "py20305.client.csip_client.refresh_function_set_assignments",
            new_callable=AsyncMock,
            return_value=[],
        ) as mock_refresh:
            await client._do_poll_fsa()

        skip = mock_refresh.await_args.kwargs["skip_hrefs"]
        assert "/edev/1/fsa" in skip
        assert "/edev/2/fsa" not in skip

    @pytest.mark.asyncio
    async def test_the_backstop_poll_refreshes_every_subscribed_fsa_list(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """With every FSA list subscribed the fsa poll is suppressed, so a run of it
        is the backstop poll: it refreshes the subscribed lists rather than skipping
        them all and fetching nothing."""
        client._state.end_devices["/edev/1"] = _make_edev_state(fsa_list_link_href="/edev/1/fsa")
        client._state.end_devices["/edev/2"] = _make_edev_state(fsa_list_link_href="/edev/2/fsa")
        mock_http.post.side_effect = ["/edev/1/sub/1", "/edev/2/sub/1"]
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")
        await sub_manager.subscribe("/edev/2/sub", "/edev/2/fsa", "FSAList")
        client._update_poll_suppression()
        assert "fsa" in client._scheduler.suppressed_keys

        with patch(
            "py20305.client.csip_client.refresh_function_set_assignments",
            new_callable=AsyncMock,
            return_value=[],
        ) as mock_refresh:
            await client._do_poll_fsa()

        assert mock_refresh.await_args.kwargs["skip_hrefs"] is None

    @pytest.mark.asyncio
    async def test_notification_fast_path_works_when_suppressed(
        self, client: CsipClient, sub_manager: SubscriptionManager
    ):
        """Direct _do_poll_derp from notification still works when derp is suppressed."""
        client._scheduler.suppress("derp")

        notification = MagicMock(spec=Notification)
        notification.status = 0
        notification.subscribed_resource = "/edev/1/fsa/1/derp/1/derc"
        notification.subscription_uri = "/edev/1/sub/1"

        with patch.object(client, "_do_poll_derp", new_callable=AsyncMock) as mock_poll:
            await client._handle_notification(notification)
            mock_poll.assert_awaited_once()


class TestRecursiveChildSubscription:
    @pytest.mark.asyncio
    async def test_rediscovery_subscribes_new_program_controls(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """Structural notification -> rediscovery -> auto_subscribe covers new children."""
        from py20305.client.state import DerProgramState

        # Step 1: connect with 1 program
        edev_state = _make_edev_state(
            sub_list_href="/edev/1/sub",
            fsa_list_link_href="/edev/1/fsa",
            fsa_list_subscribable=True,
        )
        derp_program = MagicMock()
        derp_program.dercontrol_list_link = MagicMock()
        derp_program.dercontrol_list_link.href = "/edev/1/fsa/1/derp/1/derc"
        derp_program.default_dercontrol_link = None

        derp_state = DerProgramState(program=derp_program, href="/edev/1/fsa/1/derp/1", primacy=0)
        derp_state.derc_list_subscribable = True
        derp_state.dderc_subscribable = False

        call_count = 0

        async def populate_state_phase1(http, state, **_kw):
            nonlocal call_count
            call_count += 1
            state.end_devices["/edev/1"] = edev_state
            state.der_programs["/edev/1/fsa/1/derp/1"] = derp_state

        # Use incrementing URIs for each subscribe POST
        sub_counter = 0

        def next_sub_uri(*args, **kwargs):
            nonlocal sub_counter
            sub_counter += 1
            return f"/edev/1/sub/{sub_counter}"

        mock_http.post.side_effect = next_sub_uri

        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:
            mock_disc.side_effect = populate_state_phase1
            await client.connect()

        # Should have FSAList + DERControlList subscriptions
        initial_types = {s.resource_type for s in sub_manager.active_subscriptions}
        assert "FSAList" in initial_types
        assert "DERControlList" in initial_types
        initial_count = len(sub_manager.active_subscriptions)

        # Step 2: rediscovery discovers a second program
        derp_program2 = MagicMock()
        derp_program2.dercontrol_list_link = MagicMock()
        derp_program2.dercontrol_list_link.href = "/edev/1/fsa/1/derp/2/derc"
        derp_program2.default_dercontrol_link = None

        derp_state2 = DerProgramState(program=derp_program2, href="/edev/1/fsa/1/derp/2", primacy=0)
        derp_state2.derc_list_subscribable = True
        derp_state2.dderc_subscribable = False

        async def populate_state_phase2(http, state, **_kw):
            state.end_devices["/edev/1"] = edev_state
            state.der_programs["/edev/1/fsa/1/derp/1"] = derp_state
            state.der_programs["/edev/1/fsa/1/derp/2"] = derp_state2

        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:
            mock_disc.side_effect = populate_state_phase2
            await client.trigger_rediscovery()

        # New program's DERControlList should now be subscribed
        derc_subs = [
            s for s in sub_manager.active_subscriptions if s.resource_type == "DERControlList"
        ]
        derc_resources = {s.subscribed_resource for s in derc_subs}
        assert "/edev/1/fsa/1/derp/2/derc" in derc_resources
        assert len(sub_manager.active_subscriptions) > initial_count

        await client.shutdown()


class TestSubscribableChecks:
    @pytest.mark.asyncio
    async def test_fsa_not_subscribed_when_not_subscribable(
        self, client: CsipClient, sub_manager: SubscriptionManager
    ):
        """FSAList not subscribed when fsa_list_subscribable is False."""
        edev_state = _make_edev_state(
            sub_list_href="/edev/1/sub",
            fsa_list_link_href="/edev/1/fsa",
            fsa_list_subscribable=False,
        )
        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:

            async def populate_state(http, state, **_kw):
                state.end_devices["/edev/1"] = edev_state

            mock_disc.side_effect = populate_state
            await client.connect()

        assert len(sub_manager.active_subscriptions) == 0

    @pytest.mark.asyncio
    async def test_fsa_subscribed_when_subscribable(
        self, client: CsipClient, sub_manager: SubscriptionManager
    ):
        """FSAList subscribed when fsa_list_subscribable is True."""
        edev_state = _make_edev_state(
            sub_list_href="/edev/1/sub",
            fsa_list_link_href="/edev/1/fsa",
            fsa_list_subscribable=True,
        )
        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:

            async def populate_state(http, state, **_kw):
                state.end_devices["/edev/1"] = edev_state

            mock_disc.side_effect = populate_state
            await client.connect()

        fsa_subs = [s for s in sub_manager.active_subscriptions if s.resource_type == "FSAList"]
        assert len(fsa_subs) == 1

        await client.shutdown()

    @pytest.mark.asyncio
    async def test_derp_not_subscribed_when_not_subscribable(
        self, client: CsipClient, sub_manager: SubscriptionManager
    ):
        """DERProgramList not subscribed when derp_list_subscribable is False."""
        edev_state = _make_edev_state(
            sub_list_href="/edev/1/sub",
            fsa_list_link_href="/edev/1/fsa",
            derp_list_subscribable=False,
        )
        # Add an FSA with a derp list link
        fsa = MagicMock()
        fsa.derprogram_list_link = MagicMock()
        fsa.derprogram_list_link.href = "/edev/1/fsa/1/derp"
        edev_state.fsa_list = [fsa]

        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:

            async def populate_state(http, state, **_kw):
                state.end_devices["/edev/1"] = edev_state

            mock_disc.side_effect = populate_state
            await client.connect()

        derp_subs = [
            s for s in sub_manager.active_subscriptions if s.resource_type == "DERProgramList"
        ]
        assert len(derp_subs) == 0

    @pytest.mark.asyncio
    async def test_derp_subscribed_when_subscribable(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """DERProgramList subscribed when derp_list_subscribable is True."""
        edev_state = _make_edev_state(
            sub_list_href="/edev/1/sub",
            fsa_list_link_href="/edev/1/fsa",
            derp_list_subscribable=True,
        )
        # Add an FSA with a derp list link
        fsa = MagicMock()
        fsa.derprogram_list_link = MagicMock()
        fsa.derprogram_list_link.href = "/edev/1/fsa/1/derp"
        edev_state.fsa_list = [fsa]

        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:

            async def populate_state(http, state, **_kw):
                state.end_devices["/edev/1"] = edev_state

            mock_disc.side_effect = populate_state
            await client.connect()

        derp_subs = [
            s for s in sub_manager.active_subscriptions if s.resource_type == "DERProgramList"
        ]
        assert len(derp_subs) == 1

        await client.shutdown()


class TestRecoveryWhileSubscribed:
    """Upstream restart or failover is detected while subscriptions suppress the resource polls."""

    @pytest.mark.asyncio
    async def test_outage_seen_only_by_the_connectivity_probe_triggers_rediscovery(
        self, client: CsipClient
    ):
        """With every resource subscribed, the connectivity probe is the only
        scheduled request that reaches the server. An outage it sees for the
        restart threshold, then an answer, must be treated as an upstream
        restart: the server that answers may hold none of the client's
        registration or subscriptions."""
        scheduled: dict[str, object] = {}
        with patch.object(
            client._scheduler,
            "schedule",
            side_effect=lambda key, _interval, callback: scheduled.__setitem__(key, callback),
        ):
            client._start_polls()
        probe = scheduled["connectivity"]

        client._http.get = AsyncMock(side_effect=Sep2ConnectionError("unreachable"))  # type: ignore[method-assign]
        for _ in range(_SERVER_RESTART_DETECTION_THRESHOLD):
            with contextlib.suppress(Sep2ConnectionError):
                await probe()  # type: ignore[operator]

        async def answered(*_args: object, **_kwargs: object) -> None:
            client._http._record_contact(reachable=True)

        client._http.get = AsyncMock(side_effect=answered)  # type: ignore[method-assign]
        with patch.object(client, "trigger_rediscovery", new_callable=AsyncMock) as rediscover:
            await probe()  # type: ignore[operator]

        rediscover.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [403, 404])
    async def test_server_refusing_our_subscription_list_triggers_rediscovery(
        self,
        client: CsipClient,
        sub_manager: SubscriptionManager,
        mock_http: AsyncMock,
        status: int,
    ):
        """A server that refuses the client's own SubscriptionList does not hold
        the client's registration: a failover to a server without its state, or
        a restart that lost it. Reconciling cannot repair that, and the resource
        polls stay suppressed, so only rediscovery re-registers and re-subscribes."""
        mock_http.post.return_value = "/edev/1/sub/1"
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")
        client._state.end_devices["/edev/1"] = _make_edev_state(sub_list_href="/edev/1/sub")

        async def refusing_get_list(
            href: str, _model: object, *, absent_as_empty: bool = True, **_kw: object
        ) -> list[object]:
            # Sep2Client.get_list reads a first-page 404 as an empty list unless asked not to.
            if status == 404:
                if absent_as_empty:
                    return []
                raise Sep2ListNotFoundError(f"GET {href}: 404 Not Found")
            raise Sep2ProtocolError("refused", status)

        mock_http.get_list = AsyncMock(side_effect=refusing_get_list)
        mock_http.post.reset_mock()

        with (
            _standby(client),
            patch.object(client, "trigger_rediscovery", new_callable=AsyncMock) as rediscover,
        ):
            await client._poll_sub_reconcile()

        rediscover.assert_awaited_once()
        mock_http.post.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_403_on_the_subscription_list_of_a_served_end_device_changes_nothing(
        self,
        client: CsipClient,
        sub_manager: SubscriptionManager,
        mock_http: AsyncMock,
    ):
        """A server may refuse a GET on the SubscriptionList yet still serve the
        client's EndDevice and hold its subscriptions. Forgetting and POSTing
        them again would give that server a duplicate set every interval."""
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")
        client._state.end_devices["/edev/1"] = _make_edev_state(sub_list_href="/edev/1/sub")
        mock_http.get_list = AsyncMock(side_effect=Sep2ProtocolError("refused", 403))
        mock_http.post.reset_mock()

        with (
            _standby(client, serves_end_device=True),
            patch.object(client, "trigger_rediscovery", new_callable=AsyncMock) as rediscover,
        ):
            await client._poll_sub_reconcile()

        rediscover.assert_not_awaited()
        mock_http.post.assert_not_awaited()
        assert [s.subscribed_resource for s in sub_manager.active_subscriptions] == [
            "/edev/1/fsa"
        ]

    @pytest.mark.asyncio
    async def test_refused_subscription_list_recovery_subscribes_again_on_an_empty_list(
        self,
        client: CsipClient,
        sub_manager: SubscriptionManager,
        mock_http: AsyncMock,
    ):
        """A standby taken over in a failover may serve the same paths and an
        empty SubscriptionList. The client's record for a resource it still
        wants must not survive rediscovery, or that resource is never
        subscribed again and its poll stays suppressed."""
        mock_http.post.return_value = "/edev/1/sub/1"
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")
        edev_state = _make_edev_state(
            sub_list_href="/edev/1/sub",
            fsa_list_link_href="/edev/1/fsa",
            fsa_list_subscribable=True,
        )
        client._state.end_devices["/edev/1"] = edev_state

        async def standby_get_list(
            href: str, _model: object, *, absent_as_empty: bool = True, **_kw: object
        ) -> list[object]:
            if href == "/edev/1/sub" and not absent_as_empty:
                raise Sep2ListNotFoundError(f"GET {href}: 404 Not Found")
            return []

        async def populate_state(_http: object, state: object, **_kw: object) -> None:
            state.end_devices["/edev/1"] = edev_state  # type: ignore[attr-defined]

        mock_http.get_list = AsyncMock(side_effect=standby_get_list)
        mock_http.post.reset_mock()
        mock_http.post.return_value = "/edev/1/sub/7"

        with patch(
            "py20305.client.csip_client.discover",
            new_callable=AsyncMock,
            side_effect=populate_state,
        ):
            await client._poll_sub_reconcile()
        try:
            mock_http.post.assert_awaited()
            assert [s.subscription_uri for s in sub_manager.active_subscriptions] == [
                "/edev/1/sub/7"
            ]
        finally:
            await client._scheduler.cancel_all()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("listed", [False, True])
    async def test_refused_subscription_list_recovery_registers_a_missing_own_end_device(
        self,
        client: CsipClient,
        sub_manager: SubscriptionManager,
        mock_http: AsyncMock,
        listed: bool,
    ):
        """A failover standby may not list the client's own EndDevice, and then
        no schedule or subscription can be restored until it is registered. Its
        EndDeviceList may be at another path than the previous server's. One
        that lists the EndDevice must not receive a duplicate registration."""
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")
        client._state.end_devices["/edev/1"] = _make_edev_state(sub_list_href="/edev/1/sub")
        client._own_lfdi = "abcd"
        mock_http.get_list = AsyncMock(side_effect=Sep2ProtocolError("refused", 403))
        steps: list[str] = []

        async def register(**kw: object) -> None:
            steps.append(f"register at {kw['edev_list_href']}")

        async def rediscover() -> bool:
            steps.append("rediscover")
            return True

        with (
            _standby(client, lists_own_end_device=listed),
            patch.object(client, "register_end_device", side_effect=register),
            patch.object(client, "trigger_rediscovery", side_effect=rediscover),
        ):
            await client._poll_sub_reconcile()

        registered = [f"register at {_STANDBY_EDEV_LIST}"]
        assert steps == (["rediscover"] if listed else [*registered, "rediscover"])

    @pytest.mark.asyncio
    async def test_upstream_restart_recovery_registers_a_missing_own_end_device(
        self, client: CsipClient
    ):
        """A restarted server may have lost the client's own EndDevice, and a
        failover standby may list EndDevices at another path."""
        client._own_lfdi = "abcd"
        client._poll_failure_count = _SERVER_RESTART_DETECTION_THRESHOLD
        steps: list[str] = []

        async def register(**kw: object) -> None:
            steps.append(f"register at {kw['edev_list_href']}")

        async def rediscover() -> bool:
            steps.append("rediscover")
            return True

        with (
            _standby(client),
            patch.object(client, "register_end_device", side_effect=register),
            patch.object(client, "trigger_rediscovery", side_effect=rediscover),
        ):
            await client._note_successful_contact()

        assert steps == [f"register at {_STANDBY_EDEV_LIST}", "rediscover"]

    @pytest.mark.asyncio
    async def test_403_on_the_subscription_list_of_a_filtered_out_served_end_device_changes_nothing(
        self,
        client: CsipClient,
        sub_manager: SubscriptionManager,
        mock_http: AsyncMock,
    ):
        """The EndDevice that links the SubscriptionList may be outside this
        client's device filter. A 403 on the list while the server still serves
        that EndDevice must not drop the subscriptions either."""
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")
        client._state.subscription_list_href = "/edev/1/sub"
        client._state.subscription_list_owner = ("/edev/1", b"\xab\xcd")
        mock_http.get_list = AsyncMock(side_effect=Sep2ProtocolError("refused", 403))

        with (
            _standby(client, serves_end_device=True),
            patch.object(client, "trigger_rediscovery", new_callable=AsyncMock) as rediscover,
        ):
            await client._poll_sub_reconcile()

        rediscover.assert_not_awaited()
        assert len(sub_manager.active_subscriptions) == 1

    @pytest.mark.asyncio
    async def test_403_on_the_subscription_list_recovers_when_its_path_serves_another_end_device(
        self,
        client: CsipClient,
        sub_manager: SubscriptionManager,
        mock_http: AsyncMock,
    ):
        """A standby that reuses the path for another device's EndDevice does
        not hold this client's registration."""
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")
        client._state.end_devices["/edev/1"] = _make_edev_state(sub_list_href="/edev/1/sub")
        mock_http.get_list = AsyncMock(side_effect=Sep2ProtocolError("refused", 403))

        with (
            _standby(client, serves_end_device=True, served_lfdi=b"\x01\x02"),
            patch.object(client, "trigger_rediscovery", new_callable=AsyncMock) as rediscover,
        ):
            await client._poll_sub_reconcile()

        rediscover.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_concurrent_recoveries_register_the_own_end_device_once(
        self, client: CsipClient
    ):
        """Upstream-restart and comms-loss recovery run from polls with separate
        locks, and after a long outage both may start at once. The server must
        receive one registration, not two (IEEE 2030.5 §8.5.3)."""
        client._own_lfdi = "abcd"
        registered: list[str] = []

        # Each request yields to the event loop, as a round-trip would, so the
        # two recoveries interleave.
        async def lists_own(_lfdi: str, **_kw: object) -> bool:
            await asyncio.sleep(0.05)
            return bool(registered)

        async def register(**_kw: object) -> None:
            await asyncio.sleep(0.01)
            registered.append("POST")

        with (
            patch.object(
                client,
                "_current_end_device_list_href",
                new_callable=AsyncMock,
                return_value="/edev",
            ),
            patch.object(client, "_server_lists_end_device", side_effect=lists_own),
            patch.object(client, "register_end_device", side_effect=register),
        ):
            await asyncio.gather(
                client._reregister_own_end_device_if_missing("Upstream restart recovery"),
                client._reregister_own_end_device_if_missing("Comms-loss recovery"),
            )

        assert registered == ["POST"]

    @pytest.mark.asyncio
    async def test_recovery_does_not_register_without_a_current_end_device_list(
        self, client: CsipClient
    ):
        """A DeviceCapability that links no EndDeviceList gives no current
        address, and the previous server's must not be used instead."""
        client._own_lfdi = "abcd"
        with (
            patch.object(
                client, "_current_end_device_list_href", new_callable=AsyncMock, return_value=None
            ),
            patch.object(client, "_server_lists_end_device", new_callable=AsyncMock) as listed,
            patch.object(client, "register_end_device", new_callable=AsyncMock) as register,
        ):
            await client._reregister_own_end_device_if_missing("Upstream restart recovery")

        listed.assert_not_awaited()
        register.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_shutdown_stops_a_rediscovery_started_by_a_scheduled_poll(
        self, client: CsipClient
    ):
        """A poll that starts rediscovery belongs to the scheduler rediscovery
        replaces, so stopping the current scheduler does not reach it. Shutdown
        must stop that rediscovery, or it keeps running against a closed session."""
        started = asyncio.Event()

        async def stalled_discover(*_args: object, **_kwargs: object) -> None:
            started.set()
            await asyncio.Event().wait()

        async def detects_restart() -> None:
            await client.trigger_rediscovery()

        old_scheduler = client._scheduler
        with patch("py20305.client.csip_client.discover", side_effect=stalled_discover):
            old_scheduler.schedule("detects-restart", 3600, detects_restart)
            poll = old_scheduler._tasks["detects-restart"]
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                await client.shutdown()
                assert poll.done()
            finally:
                poll.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await poll

    @pytest.mark.asyncio
    async def test_rediscovery_asked_for_after_shutdown_began_does_not_start(
        self, client: CsipClient
    ):
        """A recovery poll still waiting on its requests when shutdown begins
        may ask for rediscovery afterwards. That rediscovery would run past
        shutdown against a closed session, so it must not start."""
        outcomes: list[bool] = []
        stopping = asyncio.Event()

        async def slow_stop() -> None:
            stopping.set()
            await asyncio.sleep(0.05)

        async def recovers_late() -> None:
            await stopping.wait()
            outcomes.append(await client.trigger_rediscovery())

        assert client._notification_server is not None
        with (
            patch("py20305.client.csip_client.discover", new_callable=AsyncMock) as discover,
            patch.object(client._notification_server, "stop", side_effect=slow_stop),
        ):
            client._scheduler.schedule("recovers-late", 3600, recovers_late)
            poll = client._scheduler._tasks["recovers-late"]
            try:
                await client.shutdown()
                await asyncio.wait([poll], timeout=5)
                assert outcomes == [False]
                discover.assert_not_awaited()
            finally:
                poll.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await poll

    @pytest.mark.asyncio
    async def test_shutdown_leaves_a_rediscovery_in_a_host_task_to_the_host(
        self, client: CsipClient
    ):
        """Shutdown stops what the client runs, not a task of the host's that
        happens to be running rediscovery, such as a take-over of devices."""
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_discover(*_args: object, **_kwargs: object) -> None:
            started.set()
            await release.wait()

        with patch("py20305.client.csip_client.discover", side_effect=slow_discover):
            host = asyncio.create_task(client.trigger_rediscovery())
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                await client.shutdown()
                assert not host.done()
                release.set()
                await asyncio.wait_for(host, timeout=5)
                assert not host.cancelled()
            finally:
                release.set()
                host.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await host
                await client._scheduler.cancel_all()

    @pytest.mark.asyncio
    async def test_rediscovery_started_by_a_scheduled_poll_completes_and_rearms_polls(
        self, client: CsipClient
    ):
        """Rediscovery tears the scheduler down. When a scheduled poll started it,
        tearing down must not cancel that poll part way, or the rebuild never runs
        and no poll is scheduled again."""
        outcomes: list[bool] = []

        async def detects_restart() -> None:
            outcomes.append(await client.trigger_rediscovery())

        old_scheduler = client._scheduler
        with patch("py20305.client.csip_client.discover", new_callable=AsyncMock):
            old_scheduler.schedule("detects-restart", 3600, detects_restart)
            await asyncio.wait([old_scheduler._tasks["detects-restart"]], timeout=5)
        try:
            assert outcomes == [True]
            assert client._scheduler is not old_scheduler
            assert "connectivity" in client._scheduler.active_keys
        finally:
            await client._scheduler.cancel_all()


class TestRediscoveryReconciliation:
    """Tests for diff-based subscription reconciliation during rediscovery."""

    @pytest.mark.asyncio
    async def test_rediscovery_cancels_removed_subscriptions(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """Subscriptions to resources that disappear after rediscovery are cancelled."""
        mock_http.post.return_value = "/edev/1/sub/1"
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")

        # Rediscovery returns no end devices (no desired subs)
        with patch("py20305.client.csip_client.discover", new_callable=AsyncMock):
            await client.trigger_rediscovery()

        assert len(sub_manager.active_subscriptions) == 0
        mock_http.delete.assert_called()

    @pytest.mark.asyncio
    async def test_rediscovery_creates_new_subscriptions(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """New resources after rediscovery get subscribed."""
        edev_state = _make_edev_state(
            sub_list_href="/edev/1/sub",
            fsa_list_link_href="/edev/1/fsa",
            fsa_list_subscribable=True,
        )

        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:

            async def populate_state(http, state, **_kw):
                state.end_devices["/edev/1"] = edev_state

            mock_disc.side_effect = populate_state
            mock_http.post.return_value = "/edev/1/sub/1"
            await client.trigger_rediscovery()

        assert len(sub_manager.active_subscriptions) == 1
        assert sub_manager.active_subscriptions[0].resource_type == "FSAList"

    @pytest.mark.asyncio
    async def test_rediscovery_mixed_reconciliation(
        self, client: CsipClient, sub_manager: SubscriptionManager, mock_http: AsyncMock
    ):
        """Rediscovery with one kept (renewed) sub and one new sub."""
        mock_http.post.return_value = "/edev/1/sub/1"
        await sub_manager.subscribe("/edev/1/sub", "/edev/1/fsa", "FSAList")
        original_uri = sub_manager.active_subscriptions[0].subscription_uri

        # After rediscovery: same FSAList + new DERProgramList
        edev_state = _make_edev_state(
            sub_list_href="/edev/1/sub",
            fsa_list_link_href="/edev/1/fsa",
            fsa_list_subscribable=True,
            derp_list_subscribable=True,
        )
        fsa = MagicMock()
        fsa.derprogram_list_link = MagicMock()
        fsa.derprogram_list_link.href = "/edev/1/fsa/1/derp"
        edev_state.fsa_list = [fsa]

        with patch(
            "py20305.client.csip_client.discover", new_callable=AsyncMock
        ) as mock_disc:

            async def populate_state(http, state, **_kw):
                state.end_devices["/edev/1"] = edev_state

            mock_disc.side_effect = populate_state
            mock_http.post.reset_mock()
            mock_http.delete.reset_mock()
            # First POST = renewal of FSAList (returns same URI), second = create DERProgramList
            mock_http.post.side_effect = [original_uri, "/edev/1/sub/2"]
            await client.trigger_rediscovery()

        # FSAList kept (renewed, original URI), DERProgramList created
        assert len(sub_manager.active_subscriptions) == 2
        uris = {s.subscription_uri for s in sub_manager.active_subscriptions}
        assert original_uri in uris
        mock_http.delete.assert_not_called()
        # 1 POST for renewal + 1 POST for create
        assert mock_http.post.call_count == 2
