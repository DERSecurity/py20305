"""SubscriptionManager for IEEE 2030.5 subscription lifecycle.

Manages creating, cancelling, and tracking subscriptions via the Sep2Client.
Stores notifications in a bounded deque to prevent unbounded memory growth.
Supports automatic renewal of subscriptions before server-side expiry.
"""

from __future__ import annotations

import asyncio
import re
import string
import time
import warnings
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, get_args
from urllib.parse import urlsplit

from py20305._log import get_logger
from py20305.client.errors import Sep2ProtocolError
from py20305.models.sep.sep import Subscription

if TYPE_CHECKING:
    from py20305.client.http import Sep2Client
    from py20305.subscription.store import SubscriptionStore

logger = get_logger(__name__)

# HTTP statuses on a subscription renewal that signal "the server has
# forgotten this subscription" (typically because the server restarted
# and lost its in-memory subscription store, or the subscription was
# deleted out-of-band via the mgmt API). On these, falling back to a
# full rediscovery is correct: the next subscribe cycle will recreate
# the subscription against the server's current resource layout.
_SUBSCRIPTION_LOST_STATUSES: frozenset[int] = frozenset({401, 404})

# HTTP statuses on a renewal PUT that mean the server holds no subscription at
# that href. A server may move a subscription to a new href on its own, so the
# client creates a new one on the list rather than rediscovering. 405 is not a
# compliant answer (PUT is Mandatory on a Subscription, IEEE 2030.5 Annex
# A.2.7.2) and is handled the same way so such a server still renews.
_PUT_RENEWAL_FALLBACK_STATUSES: frozenset[int] = frozenset({404, 405})

# Longest wait between checks of the renewal loop.
_RENEWAL_CHECK_SECONDS = 3600

RenewalMethod = Literal["post", "put"]

_DEFAULT_PORTS: dict[str, int] = {"http": 80, "https": 443}
_UNRESERVED = frozenset(string.ascii_letters + string.digits + "-._~")
_PERCENT_ENCODING = re.compile(r"%[0-9A-Fa-f]{2}")


def _normalize_percent_encoding(text: str) -> str:
    """Decode percent-encoded unreserved characters and uppercase the rest (RFC 3986 §6.2.2)."""

    def fix(match: re.Match[str]) -> str:
        char = chr(int(match.group(0)[1:], 16))
        return char if char in _UNRESERVED else match.group(0).upper()

    return _PERCENT_ENCODING.sub(fix, text)


def notification_uri_key(uri: str | None) -> str | None:
    """Return a normalized form of ``uri`` for comparing notificationURIs.

    A server may echo a notificationURI in a different but equivalent form. The
    key lowercases the scheme and host, drops the scheme's default port,
    normalizes percent-encodings, and ignores a trailing slash on the path.
    A URI that does not parse is returned unchanged.
    """
    if uri is None:
        return None
    try:
        parts = urlsplit(uri.strip())
        port = parts.port
    except ValueError:
        return uri
    scheme = parts.scheme.lower()
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != _DEFAULT_PORTS.get(scheme):
        host = f"{host}:{port}"
    userinfo = parts.netloc.rpartition("@")[0]
    if userinfo:
        host = f"{userinfo}@{host}"
    path = _normalize_percent_encoding(parts.path).rstrip("/")
    query = _normalize_percent_encoding(parts.query)
    return f"{scheme}://{host}{path}" + (f"?{query}" if query else "")


def _reference_key(uri: str) -> str:
    """Return ``uri`` as its path and query, normalized as :func:`notification_uri_key` does.

    The scheme and host are left out, so an absolute URI on the server and the
    path of the same resource give the same key. A URI that does not parse is
    returned unchanged.
    """
    try:
        parts = urlsplit(uri.strip())
    except ValueError:
        return uri
    path = _normalize_percent_encoding(parts.path).rstrip("/")
    query = _normalize_percent_encoding(parts.query)
    return path + (f"?{query}" if query else "")


@dataclass
class SubscriptionState:
    """Tracks a single active subscription."""

    subscription_uri: str
    subscribed_resource: str
    notification_uri: str
    resource_type: str
    status: str = "active"
    created_at: float = field(default_factory=time.time)
    is_list_subscription: bool = False
    unmanaged: bool = False
    #: The SubscriptionList the subscription was POSTed to. The server may give
    #: the subscription an href outside it, so it is kept rather than derived.
    sub_list_href: str | None = None
    #: Set on a subscription the server cancelled with status 1. No manager
    #: sharing the store subscribes to its resource again until a reconnect
    #: clears it (see :meth:`SubscriptionManager.suppress_resubscribe`).
    resubscribe_suppressed: bool = False


@dataclass
class StoredNotification:
    """A received notification record."""

    subscribed_resource: str
    status: int
    subscription_uri: str
    created_at: float
    new_resource_uri: str | None = None


@dataclass
class ReconcileResult:
    """Summary of subscription reconciliation during rediscovery."""

    kept: int = 0
    cancelled: int = 0
    created: int = 0
    renewed: int = 0
    cancel_errors: int = 0
    create_errors: int = 0


@dataclass
class AdoptionResult:
    """Summary of :meth:`SubscriptionManager.adopt_existing`."""

    #: True when the server returned its SubscriptionList. False means nothing
    #: was adopted and the client subscribes as it would without adoption.
    listed: bool = False
    #: Server subscriptions taken into local state.
    adopted: int = 0
    #: Further subscriptions of ours found for a resource already adopted or tracked.
    duplicates: int = 0
    #: Duplicates DELETEd from the server.
    removed: int = 0
    #: Duplicates whose DELETE failed. They stay on the server.
    remove_errors: int = 0


class SubscriptionManager:
    """Create, cancel, and track IEEE 2030.5 subscriptions.

    Uses Sep2Client for HTTP operations. The subscription records live in a
    :class:`~py20305.subscription.store.SubscriptionStore`, by default a dict in
    this process; received notifications are kept in memory.
    """

    def __init__(
        self,
        client: Sep2Client,
        notification_uri: str,
        *,
        max_notifications: int = 1000,
        missing_location_fallback: bool = False,
        on_subscription_lost: Callable[[], Awaitable[None]] | None = None,
        renewal_method: RenewalMethod = "post",
        server_2018_compat: bool | None = None,
        adopt_on_connect: bool = False,
        remove_duplicates: bool = False,
        unsubscribe_on_close: bool = True,
        store: SubscriptionStore | None = None,
        maintains_set: bool = True,
    ) -> None:
        """
        Args:
            missing_location_fallback: Accept a created subscription whose 201
                response has no Location header, under a synthetic URI. Both
                editions require the header (2018 clause 5.5.2.4), so this is a
                workaround for a non-conforming server and is off by default.
            renewal_method: ``post`` re-POSTs a subscription to its list to
                renew it; ``put`` PUTs it to its own href (see :meth:`renew`).
            adopt_on_connect: Have the client call :meth:`adopt_existing` when
                it connects, before it creates subscriptions.
            remove_duplicates: When the client adopts, DELETE the further
                subscriptions of ours it finds for the same resource.
            unsubscribe_on_close: Have the client DELETE its subscriptions when
                it shuts down. Turn off for an instance that hands over to
                another instance with the same identity, which adopts them.
            store: Where the subscription records are kept. None keeps them in
                this process. Give several managers for one client the same
                store to share one subscription set; see
                :class:`~py20305.subscription.store.SubscriptionStore`.
            maintains_set: Whether this manager renews, reconciles and cancels
                the subscription set. False for every manager but one when
                several share a store. ``CsipClient.attach_subscriptions`` sets
                it to False in a client without own-EndDevice work. A manager
                that does not maintain the set still creates subscriptions for
                resources nobody has subscribed to, and records the ones it
                adopts, but it sends no renewal and no DELETE and removes no
                record another manager may need, whatever it is asked to do.

        Raises:
            ValueError: ``renewal_method`` is not ``post`` or ``put``, or
                ``remove_duplicates`` is set without ``adopt_on_connect``.
        """
        if renewal_method not in get_args(RenewalMethod):
            raise ValueError(f"renewal_method must be 'post' or 'put', got {renewal_method!r}")
        if remove_duplicates and not adopt_on_connect:
            raise ValueError("remove_duplicates requires adopt_on_connect")
        self.adopt_on_connect = adopt_on_connect
        self.remove_duplicates = remove_duplicates
        self.unsubscribe_on_close = unsubscribe_on_close
        #: Whether this manager renews, reconciles and cancels the subscription
        #: set; see the ``maintains_set`` argument.
        self.maintains_set = maintains_set
        self._renewal_method = renewal_method
        self._client = client
        self._notification_uri = notification_uri
        self._notification_key = notification_uri_key(notification_uri)
        if store is None:
            from py20305.subscription.store import MemorySubscriptionStore

            store = MemorySubscriptionStore()
        self._store: SubscriptionStore = store
        self._notifications: deque[StoredNotification] = deque(maxlen=max_notifications)
        # time.monotonic() of the last processed notification per resource. The
        # monotonic clock keeps a wall-clock step from stretching the window.
        self._dedup_cache: dict[str, float] = {}
        # Resources the server has cancelled (status=1) -- auto-subscribe skips
        # these so we honour the cancellation (poll-only) instead of immediately
        # re-subscribing. Persists across rediscovery; cleared only on a genuine
        # reconnect.
        self._resubscribe_suppressed: set[str] = set()
        if server_2018_compat is not None:
            warnings.warn(
                "SubscriptionManager(server_2018_compat=...) is deprecated; pass "
                "missing_location_fallback=True for a server that omits the Location header",
                DeprecationWarning,
                stacklevel=2,
            )
            missing_location_fallback = missing_location_fallback or server_2018_compat
        self._missing_location_fallback = missing_location_fallback
        # Invoked (fire-and-forget) when a renewal returns 401/404 -- the
        # server has forgotten our subscriptions and a full rediscovery is
        # needed to re-establish them. The caller (typically csip_client)
        # wires this to its trigger_rediscovery; the rediscovery primitive
        # has its own concurrency lock so duplicate firings collapse.
        self._on_subscription_lost = on_subscription_lost
        #: Resources this manager has held a subscription to. A new subscription
        #: to one of them re-establishes a lost one.
        self._held_resources: set[str] = set()
        #: Re-established subscriptions not yet reported, resource -> type.
        self._reestablished: dict[str, str] = {}
        #: Called with the ``(resource, resource type)`` pairs whose
        #: subscription was re-established, so the owner can read them for
        #: what changed while the subscription was missing
        #: (IEEE 2030.5-2023 §8.9.3.4 g).
        self.on_reestablished: Callable[[list[tuple[str, str]]], Awaitable[None]] | None = None

    def _find_active_for_resource(self, subscribed_resource: str) -> SubscriptionState | None:
        """Find an existing active subscription for a resource href."""
        for state in self._store.values():
            if state.subscribed_resource == subscribed_resource and state.status == "active":
                return state
        return None

    def suppress_resubscribe(self, subscribed_resource: str) -> None:
        """Mark a resource as server-cancelled so auto-subscribe won't re-POST it.

        Set on a ``status=1`` (canceled, no additional info) termination: we
        honor the cancellation (poll the resource instead) rather than fighting
        the server by immediately re-subscribing. Persists across rediscovery;
        cleared by :meth:`clear_resubscribe_suppression` only on a genuine
        reconnect.

        The mark is also written to the resource's cancelled records in the
        store, so every manager sharing the store honors it.
        """
        self._resubscribe_suppressed.add(subscribed_resource)
        for state in self._store.values():
            if state.subscribed_resource == subscribed_resource and state.status != "active":
                state.resubscribe_suppressed = True
                self._store.put(state)

    def resubscribe_suppressed(self, subscribed_resource: str) -> bool:
        """True if auto-subscribe should skip this server-cancelled resource."""
        if subscribed_resource in self._resubscribe_suppressed:
            return True
        return any(
            state.resubscribe_suppressed and state.subscribed_resource == subscribed_resource
            for state in self._store.values()
        )

    def clear_resubscribe_suppression(self) -> None:
        """Clear all resubscribe suppression. Called only on a genuine reconnect
        (upstream restart), not on every rediscovery, so an honored status=1
        cancellation survives the rediscovery storm.

        A manager that maintains the set also removes the suppressed records
        from the store. One that does not clears only its own marks.
        """
        self._resubscribe_suppressed.clear()
        if not self.maintains_set:
            return
        for state in self._store.values():
            if state.resubscribe_suppressed:
                self._forget_subscription(state.subscription_uri)

    def forget_refused(self) -> int:
        """Remove every active record, without a DELETE, and return how many.

        For a server that refused the client's SubscriptionList: it holds none
        of these subscriptions. Rediscovery keeps a record whose resource is
        still wanted without asking the server, so each kept record would stop
        that resource from being subscribed again while its poll stays
        suppressed. Records an operator manages are left. A manager that does
        not maintain the set (see :attr:`maintains_set`) removes nothing.
        """
        if not self.maintains_set:
            self._refuse("forgetting subscriptions the server refused")
            return 0
        refused = [state for state in self.active_subscriptions if not state.unmanaged]
        for state in refused:
            self._forget_subscription(state.subscription_uri)
        return len(refused)

    def _is_active(self, subscription_uri: str) -> bool:
        """Return whether the store holds an active record at ``subscription_uri`` now.

        Checked after an await, so that a cancellation or removal written in the
        meantime, by this process or another one, is not overwritten.
        """
        current = self._store.get(subscription_uri)
        return current is not None and current.status == "active"

    def held_subscription(self, subscription_uri: str, subscribed_resource: str) -> str | None:
        """Return the URI the client holds ``subscription_uri`` under, as an active
        subscription to ``subscribed_resource``, or None.

        A server may name a subscription by an absolute URI where the client
        holds it by the path its Location gave, or the other way round, so both
        URIs and both resources are compared by their path and query. A
        notification that names a subscription the client no longer holds, or
        holds for another resource, does not end any subscription of the
        client's.
        """
        wanted = _reference_key(subscription_uri)
        resource = _reference_key(subscribed_resource)
        for state in self._store.values():
            if (
                state.status == "active"
                and _reference_key(state.subscription_uri) == wanted
                and _reference_key(state.subscribed_resource) == resource
            ):
                return state.subscription_uri
        return None

    @staticmethod
    def _refuse(action: str) -> None:
        """Log that ``action`` was skipped because this manager does not maintain the set."""
        logger.info("Not %s: this manager does not maintain the subscription set", action)

    def _forget_subscription(self, subscription_uri: str) -> None:
        """Remove a subscription record, remembering that its resource was held."""
        state = self._store.get(subscription_uri)
        if state is not None:
            self._held_resources.add(state.subscribed_resource)
        self._store.remove(subscription_uri)

    def _remember_held(self) -> None:
        """Remember every resource the store holds a record for, active or not."""
        self._held_resources.update(state.subscribed_resource for state in self._store.values())

    def _note_created(self, subscribed_resource: str, resource_type: str, held: bool) -> None:
        """Record a new subscription; queue it for reporting when it replaces a lost one."""
        if held:
            self._reestablished[subscribed_resource] = resource_type
        self._held_resources.add(subscribed_resource)

    async def report_reestablished(self) -> None:
        """Hand the re-established subscriptions to ``on_reestablished`` and clear them.

        A failure in the callback is logged; the resources' scheduled polls
        still pick up their changes.
        """
        if not self._reestablished:
            return
        resources = list(self._reestablished.items())
        self._reestablished.clear()
        callback = self.on_reestablished
        if callback is None:
            return
        try:
            await callback(resources)
        except Exception:
            logger.warning("Reading re-established subscriptions failed", exc_info=True)

    async def subscribe(
        self,
        sub_list_href: str,
        subscribed_resource: str,
        resource_type: str,
        *,
        encoding: int = 0,
        level: str = "+S1",
        limit: int = 1,
    ) -> SubscriptionState | None:
        """Create a subscription by POSTing to the server's SubscriptionList.

        Args:
            sub_list_href: Server path to SubscriptionList resource.
            subscribed_resource: Full resource path to subscribe to.
            resource_type: Human-readable type (e.g. "FSAList").
            encoding: 0=XML, 1=EXI.
            level: Schema level string.
            limit: Max list items in notification.

        Returns:
            SubscriptionState on success, None on failure.
        """
        self._remember_held()
        held = subscribed_resource in self._held_resources
        # Dedup: return existing active subscription for the same resource
        existing = self._find_active_for_resource(subscribed_resource)
        if existing is not None:
            logger.debug(
                "Already subscribed to %s via %s, skipping POST",
                subscribed_resource,
                existing.subscription_uri,
            )
            return existing

        sub = Subscription(
            subscribed_resource=subscribed_resource,
            encoding=encoding,
            level=level,
            limit=limit,
            notification_uri=self._notification_uri,
        )

        try:
            location = await self._client.post(sub_list_href, sub)
        except Sep2ProtocolError as exc:
            from py20305.diagnostics import report

            report(
                "warnings",
                (
                    f"Server rejected subscription to {subscribed_resource} at "
                    f"{sub_list_href}: HTTP {exc.status_code}"
                ),
                source="subscription",
                dedup_key=f"subscribe:{subscribed_resource}",
                details={
                    "subscribed_resource": subscribed_resource,
                    "sub_list_href": sub_list_href,
                    "status_code": exc.status_code,
                },
            )
            return None
        except Exception as exc:
            from py20305.diagnostics import report

            report(
                "warnings",
                f"Failed to subscribe to {subscribed_resource} at {sub_list_href}: {exc}",
                source="subscription",
                dedup_key=f"subscribe:{subscribed_resource}",
                details={
                    "subscribed_resource": subscribed_resource,
                    "sub_list_href": sub_list_href,
                    "error": str(exc),
                },
                exc_info=True,
            )
            return None

        if not location:
            if self._missing_location_fallback:
                location = f"_synthetic:{subscribed_resource}"
                logger.info(
                    "No Location header, using a synthetic URI for %s (missing_location_fallback)",
                    subscribed_resource,
                )
                state = SubscriptionState(
                    subscription_uri=location,
                    subscribed_resource=subscribed_resource,
                    notification_uri=self._notification_uri,
                    resource_type=resource_type,
                    is_list_subscription=resource_type.endswith("List"),
                    unmanaged=True,
                )
                self._store.put(state)
                self._note_created(subscribed_resource, resource_type, held)
                return state

            from py20305.diagnostics import report

            report(
                "warnings",
                f"No Location header for subscription to {subscribed_resource}",
                source="subscription",
                dedup_key=f"sub_no_location:{subscribed_resource}",
                details={"subscribed_resource": subscribed_resource},
            )
            return None

        state = SubscriptionState(
            subscription_uri=location,
            subscribed_resource=subscribed_resource,
            notification_uri=self._notification_uri,
            resource_type=resource_type,
            is_list_subscription=resource_type.endswith("List"),
            sub_list_href=sub_list_href,
        )
        self._store.put(state)
        self._note_created(subscribed_resource, resource_type, held)
        logger.info("Subscribed to %s (%s) -> %s", subscribed_resource, resource_type, location)
        return state

    async def cancel(self, subscription_uri: str) -> bool:
        """Cancel a subscription by DELETEing it on the server.

        Returns True if the DELETE succeeded or the subscription was unknown.
        Always removes local state to prevent stale entries blocking re-subscription.
        Unmanaged subscriptions (2018 compat) skip the DELETE.

        Returns False and changes nothing in a manager that does not maintain
        the set (see :attr:`maintains_set`).
        """
        if not self.maintains_set:
            self._refuse(f"cancelling {subscription_uri}")
            return False
        state = self._store.get(subscription_uri)
        if state is not None and state.unmanaged:
            self._forget_subscription(subscription_uri)
            logger.info("Removed unmanaged subscription %s", subscription_uri)
            return True

        try:
            await self._client.delete(subscription_uri)
        except Exception:
            logger.warning("Failed to cancel subscription %s", subscription_uri, exc_info=True)
            self._forget_subscription(subscription_uri)
            return False

        self._forget_subscription(subscription_uri)
        logger.info("Cancelled subscription %s", subscription_uri)
        return True

    async def _cancel_one(self, subscription_uri: str) -> bool:
        """Cancel a single subscription (DELETE only, no dict mutation).

        Unmanaged subscriptions skip the DELETE.
        """
        state = self._store.get(subscription_uri)
        if state is not None and state.unmanaged:
            logger.info("Skipping DELETE for unmanaged subscription %s", subscription_uri)
            return True
        try:
            await self._client.delete(subscription_uri)
            logger.info("Cancelled subscription %s", subscription_uri)
            return True
        except Exception:
            logger.warning("Failed to cancel subscription %s", subscription_uri, exc_info=True)
            return False

    async def cancel_all(self, timeout: float | None = None) -> None:
        """Cancel all active subscriptions in parallel, tolerating individual errors.

        ``timeout`` bounds the whole call, in seconds; ``None`` waits for every
        DELETE. A DELETE still unanswered when it elapses is abandoned, and its
        subscription stays on the server, as it would after a crash. Without the bound, one
        server that accepts the connection and never answers holds the caller
        for the HTTP client's full read timeout, and one that cannot be reached
        for every connection attempt and retry: 15 to 30 s of a service stop
        spent waiting on a request whose outcome changes nothing locally.

        Does nothing in a manager that does not maintain the set (see
        :attr:`maintains_set`): the subscriptions belong to every process
        sharing the store.
        """
        if not self.maintains_set:
            self._refuse("cancelling the subscription set")
            return
        uris = [s.subscription_uri for s in self._store.values()]
        if not uris:
            return
        tasks = [asyncio.ensure_future(self._cancel_one(uri)) for uri in uris]
        try:
            _, pending = await asyncio.wait(tasks, timeout=timeout)
            if pending:
                logger.warning(
                    "Abandoned %d subscription cancellation(s) still unanswered after %.1f s",
                    len(pending),
                    timeout,
                )
        finally:
            # Also reached when the caller is cancelled: no DELETE outlives the call.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # Always clear all local state -- stale entries block re-subscription
            for uri in uris:
                self._forget_subscription(uri)

    async def reconcile(
        self,
        sub_list_href: str,
        desired: set[tuple[str, str]],
        *,
        renew_kept: bool = True,
        cancel_unwanted: bool = True,
    ) -> ReconcileResult:
        """Diff-based subscription reconciliation.

        Compares active subscriptions against *desired* (a set of
        ``(subscribed_resource, resource_type)`` tuples) and issues the
        necessary CANCEL / CREATE calls.  When ``renew_kept`` is True,
        subscriptions present in both sets are renewed (re-POSTed) to verify
        they still exist on the server; if a renewal fails (e.g. the server was
        reset), the subscription is cancelled locally and recreated.

        Args:
            sub_list_href: Server SubscriptionList path for new POSTs.
            desired: Target subscription set after rediscovery.
            renew_kept: Re-POST kept subscriptions to verify server-side
                validity. Pass False from the rediscovery path: re-POSTing on
                every rediscovery provokes some servers to echo a current-state
                notification, which the client classifies as a structural
                change and rediscovers again -- an infinite loop. Subscription
                lifetime is the periodic renewal task's responsibility, not
                rediscovery's.
            cancel_unwanted: Cancel subscriptions for resources not in
                ``desired``. Pass False from a process that acts for only some
                of the client's EndDevices and shares the subscription set: a
                resource it does not want may be one another process needs.
                Such a subscription is then left as it is, and so is one whose
                resource type changed.

        A manager that does not maintain the set (see :attr:`maintains_set`)
        reconciles as if ``renew_kept`` and ``cancel_unwanted`` were both
        False, and removes no record. A resource whose subscription the server
        cancelled with status 1 is not subscribed again (see
        :meth:`suppress_resubscribe`).

        Returns:
            ReconcileResult with counts for each action taken.
        """
        result = ReconcileResult()
        if not self.maintains_set:
            renew_kept = False
            cancel_unwanted = False

        # Build lookup of active subs keyed by subscribed_resource
        old_by_resource: dict[str, SubscriptionState] = {}
        for state in self._store.values():
            if state.status != "active":
                # Clean up stale cancelled entries. A status=1 record stays: it
                # tells every manager sharing the store not to subscribe again.
                if self.maintains_set and not state.resubscribe_suppressed:
                    self._forget_subscription(state.subscription_uri)
                continue
            old_by_resource[state.subscribed_resource] = state

        desired_map: dict[str, str] = dict(desired)

        old_resources = set(old_by_resource)
        desired_resources = set(desired_map)

        # Partition into keep / cancel / create, accounting for type changes
        keep_resources: set[str] = set()
        cancel_resources: set[str] = set()
        create_resources: set[str] = set()

        for resource in old_resources & desired_resources:
            if old_by_resource[resource].resource_type == desired_map[resource]:
                keep_resources.add(resource)
            else:
                # Type changed: cancel old, create new
                cancel_resources.add(resource)
                create_resources.add(resource)

        cancel_resources |= old_resources - desired_resources
        create_resources |= desired_resources - old_resources
        if not cancel_unwanted:
            keep_resources |= cancel_resources & desired_resources
            create_resources -= cancel_resources
            cancel_resources = set()
        create_resources = {r for r in create_resources if not self.resubscribe_suppressed(r)}

        # CANCEL stale subscriptions (parallel)
        cancel_uris = [old_by_resource[r].subscription_uri for r in cancel_resources]
        if cancel_uris:
            cancel_outcomes = await asyncio.gather(
                *(self._cancel_one(uri) for uri in cancel_uris),
                return_exceptions=True,
            )
            for uri, ok in zip(cancel_uris, cancel_outcomes, strict=True):
                self._forget_subscription(uri)
                result.cancelled += 1
                if isinstance(ok, BaseException) or not ok:
                    result.cancel_errors += 1

        # KEEP stable subscriptions. When renew_kept, re-POST in parallel to
        # verify server-side validity (recreating any the server dropped);
        # otherwise keep them as-is without touching the wire.
        keep_list = [(r, old_by_resource[r]) for r in keep_resources]
        if keep_list and renew_kept:
            renew_outcomes = await asyncio.gather(
                *(self.renew(state.subscription_uri) for _, state in keep_list),
                return_exceptions=True,
            )
            for (resource, state), ok in zip(keep_list, renew_outcomes, strict=True):
                if isinstance(ok, BaseException) or not ok:
                    if not self._is_active(state.subscription_uri):
                        # Cancelled or removed while the renewal was in flight.
                        continue
                    # Renewal failed -- subscription is stale on server.
                    # Cancel local state and fall through to CREATE.
                    self._forget_subscription(state.subscription_uri)
                    create_resources.add(resource)
                    result.cancelled += 1
                else:
                    result.kept += 1
                    result.renewed += 1
        elif keep_list:
            result.kept += len(keep_list)

        # CREATE new subscriptions (parallel)
        create_list = [(r, desired_map[r]) for r in create_resources]
        if create_list:
            create_outcomes = await asyncio.gather(
                *(self.subscribe(sub_list_href, r, rtype) for r, rtype in create_list),
                return_exceptions=True,
            )
            for _, sub_state in zip(create_list, create_outcomes, strict=True):
                if isinstance(sub_state, BaseException) or sub_state is None:
                    result.create_errors += 1
                else:
                    result.created += 1

        logger.info(
            "Reconciled subscriptions: kept=%d cancelled=%d created=%d "
            "renewed=%d cancel_errors=%d create_errors=%d",
            result.kept,
            result.cancelled,
            result.created,
            result.renewed,
            result.cancel_errors,
            result.create_errors,
        )
        return result

    async def reconcile_with_server(
        self,
        sub_list_href: str,
        *,
        reestablish_missing: bool = True,
        resources: set[str] | None = None,
        raise_on_refusal: bool = False,
    ) -> int:
        """Reconcile local subscriptions against the server's SubscriptionList.

        GETs the server's SubscriptionList and:
        - **adopts the server's current URI** for any resource whose local URI has
          drifted (server dropped+recreated or renumbered the subscription) -- a
          local re-key, no wire writes; and
        - when ``reestablish_missing`` is True, **re-POSTs** any subscription that
          is active locally but absent from the server's list (e.g. dropped after
          a notification-delivery failure). Returns the number re-established.

        Pass ``reestablish_missing=False`` from the rediscovery path: re-POSTing
        during rediscovery can make some servers echo a current-state
        notification, which the client classifies as a structural change and
        rediscovers again -- an infinite loop. With
        ``reestablish_missing=False`` this method makes no POSTs: it adopts a
        drifted URI (local re-key) and, for a subscription the server no longer
        has at all, *drops* the stale local entry rather than re-POSTing it.
        Re-subscription of the (still-desired) resource is handled by
        ``_auto_subscribe`` after rediscovery, as a normal new subscription.

        Only subscriptions with this manager's notificationURI count, as for
        :meth:`adopt_existing`.

        One-way: server-side subscriptions we don't track are left untouched. Per
        IEEE 2030.5 this is meant to run at the SubscriptionList ``pollRate``
        (default 900s); the SubscriptionList isn't itself subscribed, so §8.9.3.4
        rule (r) doesn't prohibit polling it.

        ``resources`` limits the drop and the re-POST to the subscriptions for
        those resources. A record for any other resource is left for a later
        pass that re-establishes it. A record created, renewed or re-keyed while
        the GET was in flight is left as it is, because the list cannot show
        it. A manager that does not maintain the set (see
        :attr:`maintains_set`) does nothing and returns 0.

        A failed GET is logged and returns 0. With ``raise_on_refusal``, a 403 or
        a 404 on the list is raised instead: the server does not hold this
        client's registration, which reconciling cannot repair. The 404 is then
        not read as an empty list, which would re-POST every subscription to a
        server that cannot accept them.
        """
        from py20305.diagnostics import report
        from py20305.models.sep.sep import SubscriptionList

        if not self.maintains_set:
            self._refuse("reconciling with the server's SubscriptionList")
            return 0
        # The records as they were when the GET was sent: href -> renewal time.
        before = {s.subscription_uri: s.created_at for s in self.active_subscriptions}
        try:
            if raise_on_refusal:
                pages = await self._client.get_list(
                    sub_list_href, SubscriptionList, absent_as_empty=False
                )
            else:
                pages = await self._client.get_list(sub_list_href, SubscriptionList)
        except Exception as exc:  # a poll-time GET must never throw out of the loop
            # Any GET failure (HTTP error, transport/OSError, malformed payload)
            # is a logged no-op; the next reconcile tick retries.
            status = getattr(exc, "status_code", None)
            if raise_on_refusal and isinstance(exc, Sep2ProtocolError) and status in (403, 404):
                raise
            report(
                "warnings",
                f"SubscriptionList reconcile GET failed at {sub_list_href}: {exc}",
                source="subscription",
                dedup_key=f"sub_reconcile_get:{sub_list_href}",
                details={"sub_list_href": sub_list_href, "status": status},
            )
            return 0

        # Track resource *presence* separately from the server's URI. A server
        # entry may carry a subscribedResource but an empty/missing href
        # (Resource.href is optional), and resource presence -- not href -- is what
        # gates re-establishment (matching the prior semantics). The href only
        # gates URI adoption: if the server dropped and recreated (or renumbered)
        # the subscription for a resource, it's still present but under a new URI,
        # and our stale local URI would 404 on a later cancel/renew.
        server_resources: set[str] = set()
        server_uri_by_resource: dict[str, str] = {}
        for page in pages:
            for sub in page.subscription or []:
                if not sub.subscribed_resource:
                    continue
                # Only our own subscriptions, as adoption counts them: another
                # client's subscription to the same resource is not ours to
                # re-key to, renew or DELETE.
                if notification_uri_key(sub.notification_uri) != self._notification_key:
                    continue
                server_resources.add(sub.subscribed_resource)
                if sub.href:
                    server_uri_by_resource[sub.subscribed_resource] = sub.href

        re_established = 0
        adopted = 0
        dropped = 0
        for state in list(self.active_subscriptions):
            if state.unmanaged:
                continue  # operator/externally-managed -- we don't own its lifecycle
            if before.get(state.subscription_uri) != state.created_at:
                continue  # created, renewed or re-keyed after the GET was sent
            if state.subscribed_resource in server_resources:
                # Resource is subscribed on the server. Adopt the server's URI only
                # when it gave us a non-empty href that differs from our local one,
                # so what we report/cancel/renew matches what the server holds.
                server_uri = server_uri_by_resource.get(state.subscribed_resource)
                if server_uri is not None and server_uri != state.subscription_uri:
                    self._forget_subscription(state.subscription_uri)
                    state.subscription_uri = server_uri
                    self._store.put(state)
                    adopted += 1
                continue
            if resources is not None and state.subscribed_resource not in resources:
                continue
            if not reestablish_missing:
                # Rediscovery path: don't re-POST (echo-loop risk). If the server
                # returned a *populated* SubscriptionList that omits this resource,
                # it genuinely dropped the subscription -- drop our stale local
                # entry so we don't keep reporting (or later cancel/renew) a URI
                # the server 404s on. The resource is still desired, so
                # _auto_subscribe (run at the end of rediscovery) re-subscribes it
                # with a fresh URI as a normal new subscription. We require a
                # non-empty list so an empty/unhelpful response can't wipe every
                # local subscription.
                if server_resources:
                    logger.info(
                        "Subscription for %s absent from a populated server "
                        "SubscriptionList; dropping stale local entry "
                        "(rediscovery re-subscribes)",
                        state.subscribed_resource,
                    )
                    self._forget_subscription(state.subscription_uri)
                    dropped += 1
                continue
            logger.info(
                "Subscription for %s missing from server SubscriptionList; re-establishing",
                state.subscribed_resource,
            )
            # Drop the stale entry so subscribe() actually re-POSTs (it dedups on
            # active local state). Restore it if the re-POST fails transiently, so
            # the next reconcile retries instead of silently forgetting the sub
            # (which, if it were the last one, would stop the reconcile poll).
            self._forget_subscription(state.subscription_uri)
            if await self.subscribe(sub_list_href, state.subscribed_resource, state.resource_type):
                re_established += 1
            else:
                self._store.put(state)
        if re_established:
            logger.info("Reconcile re-established %d dropped subscription(s)", re_established)
        if adopted:
            logger.info("Reconcile adopted %d server-side subscription URI(s)", adopted)
        if dropped:
            logger.info("Reconcile dropped %d stale subscription(s) absent from server", dropped)
        return re_established

    async def adopt_existing(
        self,
        sub_list_href: str,
        desired: set[tuple[str, str]],
        *,
        remove_duplicates: bool = False,
    ) -> AdoptionResult:
        """Take over subscriptions the server already holds for this client.

        For a client that takes over from another instance of itself: both use
        the same certificate, so the same EndDevice and SubscriptionList, and
        the same notificationURI. Without adoption the new instance POSTs a new
        subscription for each resource, and a server that does not treat that
        POST as a renewal keeps both, so every notification arrives twice.

        GETs every page of the SubscriptionList at ``sub_list_href`` (IEEE
        2030.5-2023 Annex A.2.7.1: GET is Mandatory). A listed Subscription is
        ours when its notificationURI equals this manager's and its
        subscribedResource is one of ``desired`` (``(subscribed_resource,
        resource_type)`` tuples, as for :meth:`reconcile`). Both are compared
        as exact strings. For each such resource the first listed subscription
        is adopted, unless one of them is already tracked locally, in which case
        that one is kept. A subscription without an href is skipped: it cannot
        be renewed or cancelled. The adopted subscription keeps its href, and
        :meth:`subscribe` then finds it and makes no POST for that resource.

        IEEE 2030.5-2023 §8.9.3.4 treats a second Subscription to the same
        resource from the same client as a renewal, so a server that follows
        it holds no duplicates. The others are what ``remove_duplicates`` is
        for: it DELETEs the further subscriptions of ours for an adopted or
        tracked resource (Annex A.2.7.2: DELETE is Mandatory).

        Never touched: a subscription with another notificationURI, and one of
        ours for a resource not in ``desired``.

        When the SubscriptionList cannot be read (an HTTP error, a transport
        failure or a malformed body), the failure is reported and nothing
        changes; the client then subscribes as it would without adoption.

        An adopted subscription's last renewal time is unknown. Under the
        ``put`` renewal method it is renewed at once, at its own href. Under
        ``post`` it is recorded as due and the renewal task renews it on its
        first pass: a re-POST to a server that does not apply the renewal rule
        would create the duplicate adoption avoids.

        A manager that does not maintain the set (see :attr:`maintains_set`)
        records what it adopts but renews and DELETEs nothing. The manager that
        maintains the set renews the adopted records when they fall due.
        """
        from py20305.diagnostics import report
        from py20305.models.sep.sep import SubscriptionList

        result = AdoptionResult()
        try:
            pages = await self._client.get_list(sub_list_href, SubscriptionList)
        except Exception as exc:  # adoption is optional: any failure falls back to POSTing
            status = getattr(exc, "status_code", None)
            report(
                "warnings",
                (
                    f"Cannot read the SubscriptionList at {sub_list_href} to adopt "
                    f"existing subscriptions ({exc}); creating subscriptions instead"
                ),
                source="subscription",
                dedup_key=f"sub_adopt_get:{sub_list_href}",
                details={"sub_list_href": sub_list_href, "status": status},
            )
            return result
        result.listed = True

        desired_types = dict(desired)
        # subscribedResource -> hrefs of our subscriptions to it, in server order.
        ours: dict[str, list[str]] = {}
        for page in pages:
            for sub in page.subscription or []:
                resource = sub.subscribed_resource
                # The server may echo our notificationURI in an equivalent form.
                if notification_uri_key(sub.notification_uri) != self._notification_key:
                    continue
                if not resource or resource not in desired_types or not sub.href:
                    continue
                hrefs = ours.setdefault(resource, [])
                if sub.href not in hrefs:
                    hrefs.append(sub.href)

        extras: list[str] = []
        adopted_hrefs: list[str] = []
        for resource, hrefs in ours.items():
            local = self._find_active_for_resource(resource)
            if local is not None and local.unmanaged:
                continue  # tracked under a synthetic URI; the server's hrefs cannot be matched
            if local is not None and local.subscription_uri in hrefs:
                keep = local.subscription_uri
            elif local is not None:
                # Tracked under an href the server no longer lists: re-key it.
                keep = hrefs[0]
                self._forget_subscription(local.subscription_uri)
                local.subscription_uri = keep
                local.sub_list_href = sub_list_href
                self._store.put(local)
                adopted_hrefs.append(keep)
                result.adopted += 1
            else:
                keep = hrefs[0]
                resource_type = desired_types[resource]
                self._store.put(
                    SubscriptionState(
                        subscription_uri=keep,
                        subscribed_resource=resource,
                        notification_uri=self._notification_uri,
                        resource_type=resource_type,
                        created_at=0.0,
                        is_list_subscription=resource_type.endswith("List"),
                        sub_list_href=sub_list_href,
                    )
                )
                adopted_hrefs.append(keep)
                result.adopted += 1
                logger.info("Adopted subscription %s for %s", keep, resource)
            extras.extend(h for h in hrefs if h != keep)

        result.duplicates = len(extras)
        if extras and remove_duplicates and not self.maintains_set:
            self._refuse("removing duplicate subscriptions")
        elif extras and remove_duplicates:
            outcomes = await asyncio.gather(
                *(self._client.delete(href) for href in extras), return_exceptions=True
            )
            for href, outcome in zip(extras, outcomes, strict=True):
                if isinstance(outcome, BaseException):
                    result.remove_errors += 1
                    logger.warning("Failed to remove duplicate subscription %s: %s", href, outcome)
                else:
                    result.removed += 1
                    logger.info("Removed duplicate subscription %s", href)
        elif extras:
            logger.info(
                "Found %d duplicate subscription(s) of ours on the server; left in place",
                len(extras),
            )

        if self._renewal_method == "put" and adopted_hrefs and self.maintains_set:
            await asyncio.gather(*(self.renew(h) for h in adopted_hrefs), return_exceptions=True)

        logger.info(
            "Subscription adoption: adopted=%d duplicates=%d removed=%d remove_errors=%d",
            result.adopted,
            result.duplicates,
            result.removed,
            result.remove_errors,
        )
        return result

    def record_notification(self, notification: StoredNotification) -> None:
        """Append a notification to the bounded store."""
        self._notifications.append(notification)

    def mark_cancelled(self, subscription_uri: str) -> None:
        """Mark a subscription as cancelled (server-initiated)."""
        state = self._store.get(subscription_uri)
        if state:
            state.status = "cancelled"
            self._store.put(state)

    def remove_notifications_for(self, subscribed_resource: str) -> None:
        """Remove all stored notifications for a given resource."""
        self._notifications = deque(
            (n for n in self._notifications if n.subscribed_resource != subscribed_resource),
            maxlen=self._notifications.maxlen,
        )

    @property
    def active_subscriptions(self) -> list[SubscriptionState]:
        """Return subscriptions with status 'active'."""
        return [s for s in self._store.values() if s.status == "active"]

    @property
    def notifications(self) -> list[StoredNotification]:
        """Return all stored notifications (oldest first)."""
        return list(self._notifications)

    def subscribed_resource_types(self) -> set[str]:
        """Return the set of resource_type values for active subscriptions."""
        return {s.resource_type for s in self._store.values() if s.status == "active"}

    @property
    def store(self) -> SubscriptionStore:
        """The store holding this manager's subscription records."""
        return self._store

    def to_checkpoint(self) -> dict[str, Any]:
        """Serialize subscription state for persistence."""
        from py20305.subscription.store import subscription_record

        return {"subscriptions": [subscription_record(s) for s in self._store.values()]}

    def restore_from_checkpoint(self, data: dict[str, Any]) -> None:
        """Replace the stored subscription records with those of a checkpoint."""
        from py20305.subscription.store import subscription_from_record

        for state in self._store.values():
            self._forget_subscription(state.subscription_uri)
        for entry in data.get("subscriptions", []):
            self._store.put(subscription_from_record(entry))

    async def validate_restored_subscriptions(self) -> tuple[int, int]:
        """Validate checkpoint-restored subscriptions by attempting renewal.

        Returns (valid_count, removed_count).  Subscriptions that fail
        renewal are removed from the active set. Returns (0, 0) without a
        request in a manager that does not maintain the set.
        """
        if not self.maintains_set:
            self._refuse("validating restored subscriptions")
            return 0, 0
        valid = 0
        removed = 0
        for uri in [s.subscription_uri for s in self._store.values()]:
            state = self._store.get(uri)
            if state is None or state.status != "active":
                continue
            if state.unmanaged:
                valid += 1
                continue
            if await self.renew(uri):
                valid += 1
            elif self._is_active(uri):
                self._forget_subscription(uri)
                removed += 1
                logger.info("Removed stale subscription %s (%s)", uri, state.resource_type)
        return valid, removed

    # ------------------------------------------------------------------
    # WP4b: Subscription renewal
    # ------------------------------------------------------------------

    async def renew(
        self,
        subscription_uri: str,
        *,
        encoding: int | None = None,
        level: str | None = None,
        limit: int | None = None,
    ) -> bool:
        """Renew a single subscription.

        Under the ``post`` renewal method the Subscription is re-POSTed to its
        SubscriptionList, which the server matches by notificationURI (IEEE
        2030.5 Annex C.9). Under ``put`` it is PUT to the subscription's own
        href (Annex A.2.7.2: PUT is Mandatory on a Subscription); a 404 or 405
        there means the server no longer holds that href, so a new
        subscription is POSTed to the list it was created on, without a
        rediscovery.

        Optional parameter overrides allow changing encoding, level, or limit
        during renewal (WP4c).

        The outcome is written back only if the record is still active when
        the server answers. A cancellation or removal made in the meantime, by
        this process or another one sharing the store, is kept.

        Returns True on success, False on failure. Returns False without a
        request in a manager that does not maintain the set.
        """
        if not self.maintains_set:
            self._refuse(f"renewing {subscription_uri}")
            return False
        state = self._store.get(subscription_uri)
        if state is None or state.status != "active":
            return False

        if state.unmanaged:
            state.created_at = time.time()
            self._store.put(state)
            logger.info("Renewed unmanaged subscription %s (timestamp only)", subscription_uri)
            return True

        sub = Subscription(
            subscribed_resource=state.subscribed_resource,
            encoding=encoding if encoding is not None else 0,
            level=level if level is not None else "+S1",
            limit=limit if limit is not None else 1,
            notification_uri=state.notification_uri,
        )

        # A subscription restored from a checkpoint written before the list
        # href was recorded falls back to its parent path.
        sub_list_href = state.sub_list_href or subscription_uri.rsplit("/", 1)[0]

        recreated = False
        if self._renewal_method == "put":
            try:
                await self._client.put(subscription_uri, sub)
            except Sep2ProtocolError as exc:
                if exc.status_code not in _PUT_RENEWAL_FALLBACK_STATUSES:
                    return self._renewal_rejected(subscription_uri, exc)
                recreated = True
                logger.info(
                    "PUT renewal of %s returned HTTP %d; creating a new subscription on %s",
                    subscription_uri,
                    exc.status_code,
                    sub_list_href,
                )
            except Exception as exc:
                return self._renewal_failed(subscription_uri, exc)
            else:
                if not self._is_active(subscription_uri):
                    return self._changed_during_renewal(subscription_uri)
                state.created_at = time.time()
                self._store.put(state)
                logger.info(
                    "Renewed subscription %s (%s) by PUT", subscription_uri, state.resource_type
                )
                return True

        try:
            location = await self._client.post(sub_list_href, sub)
        except Sep2ProtocolError as exc:
            return self._renewal_rejected(subscription_uri, exc)
        except Exception as exc:
            return self._renewal_failed(subscription_uri, exc)

        if not self._is_active(subscription_uri):
            return self._changed_during_renewal(subscription_uri)
        if location and location != subscription_uri:
            # Server returned a new URI on renewal
            self._forget_subscription(subscription_uri)
            state.subscription_uri = location

        state.created_at = time.time()
        self._store.put(state)
        logger.info("Renewed subscription %s (%s)", subscription_uri, state.resource_type)
        if recreated:
            # The server no longer held the subscription, so notifications for
            # the resource stopped until now.
            self._note_created(state.subscribed_resource, state.resource_type, True)
            await self.report_reestablished()
        return True

    @staticmethod
    def _changed_during_renewal(subscription_uri: str) -> bool:
        """Log a renewal whose record was cancelled or removed meanwhile; return False."""
        logger.info(
            "Renewal of %s not recorded: the subscription was cancelled or removed meanwhile",
            subscription_uri,
        )
        return False

    def _renewal_rejected(self, subscription_uri: str, exc: Sep2ProtocolError) -> bool:
        """Report a renewal the server refused; returns False for ``renew``."""
        from py20305.diagnostics import report

        report(
            "warnings",
            f"Server rejected renewal of {subscription_uri}: HTTP {exc.status_code}",
            source="subscription",
            dedup_key=f"sub_renewal:{subscription_uri}",
            details={
                "subscription_uri": subscription_uri,
                "status_code": exc.status_code,
            },
        )
        if exc.status_code in _SUBSCRIPTION_LOST_STATUSES and self._on_subscription_lost:
            # Server forgot about this subscription (typical after a
            # server restart drops the in-memory subscription store).
            # Trigger rediscovery so a fresh subscribe cycle runs
            # against the server's current state; the rediscovery
            # primitive coalesces concurrent calls, so multiple
            # renewals firing this at once is safe.
            logger.info(
                "Renewal of %s returned HTTP %d -- server appears to have "
                "forgotten our subscription; triggering rediscovery",
                subscription_uri,
                exc.status_code,
            )
            callback = self._on_subscription_lost

            async def _fire() -> None:
                await callback()

            asyncio.create_task(  # noqa: RUF006 -- fire-and-forget by design
                _fire(),
                name="subscription-lost-rediscovery",
            )
        return False

    def _renewal_failed(self, subscription_uri: str, exc: Exception) -> bool:
        """Report a renewal that did not reach a server answer; returns False."""
        from py20305.diagnostics import report

        report(
            "warnings",
            f"Failed to renew subscription {subscription_uri}: {exc}",
            source="subscription",
            dedup_key=f"sub_renewal:{subscription_uri}",
            details={"subscription_uri": subscription_uri, "error": str(exc)},
            exc_info=True,
        )
        return False

    async def renew_all(self) -> int:
        """Renew all active subscriptions. Returns count of successful renewals."""
        if not self.maintains_set:
            self._refuse("renewing the subscription set")
            return 0
        count = 0
        for uri in [s.subscription_uri for s in self._store.values()]:
            state = self._store.get(uri)
            if state and state.status == "active" and await self.renew(uri):
                count += 1
        return count

    async def start_renewal_task(
        self,
        shutdown: asyncio.Event,
        interval_seconds: int = 86400,
    ) -> None:
        """Run subscription renewal loop until shutdown is signaled.

        Renews each subscription ``interval_seconds`` (default 24h) after it
        was created or last renewed. IEEE 2030.5 server-side subscriptions
        expire after 36h. The loop checks every ``interval_seconds / 24``, one
        hour at the default interval, and renews the subscriptions that are
        due. A subscription created or adopted at any time, also by another
        manager sharing the store, is therefore renewed at most one check late.
        The check interval also spaces out retries of a failed renewal
        (IEEE 2030.5-2023 8.9.3.4 a: renewals no more often than every hour).
        Returns at once in a manager that does not maintain the set.
        """
        if not self.maintains_set:
            return
        check_every = min(_RENEWAL_CHECK_SECONDS, interval_seconds / 24)
        while not shutdown.is_set():
            try:
                await asyncio.wait_for(shutdown.wait(), timeout=check_every)
                break  # shutdown signaled
            except TimeoutError:
                pass  # time to check

            now = time.time()
            for uri in [s.subscription_uri for s in self._store.values()]:
                state = self._store.get(uri)
                if state and state.status == "active":
                    age = now - state.created_at
                    if age >= interval_seconds:
                        await self.renew(uri)

    # ------------------------------------------------------------------
    # WP4d: Non-list vs list notification semantics
    # ------------------------------------------------------------------

    def should_process_notification(self, subscription_uri: str, resource_href: str) -> bool:
        """Check if a notification should be processed based on subscription type.

        Non-list resource subscriptions should not fire on ListLink attribute changes.
        """
        state = self._store.get(subscription_uri)
        if state is None:
            return True  # Unknown subscription, process anyway
        return state.is_list_subscription or resource_href == state.subscribed_resource

    def resource_type_for(self, subscription_uri: str) -> str | None:
        """Return the recorded resource_type for a subscription, or None.

        The type was assigned at subscribe time from the discovered topology
        (which link the client subscribed to), so it's independent of how the
        server names its URLs -- unlike inferring the type from the notification
        path. None when the subscription isn't tracked locally (callers fall back
        to a path heuristic).
        """
        state = self._store.get(subscription_uri)
        return state.resource_type if state is not None else None

    # ------------------------------------------------------------------
    # Duplicate notification suppression
    # ------------------------------------------------------------------

    _DEDUP_WINDOW: float = 5.0

    def is_duplicate_notification(self, resource_href: str) -> bool:
        """Return True if a notification for this resource was processed in the last 5 s.

        Otherwise record this notification as processed and return False. A
        suppressed notification may report a newer change than the one processed:
        call :meth:`followup_delay` to schedule the re-poll that picks it up.
        """
        now = time.monotonic()
        last = self._dedup_cache.get(resource_href)
        if last is not None and now - last < self._DEDUP_WINDOW:
            return True
        self._dedup_cache[resource_href] = now
        return False

    def followup_delay(self, resource_href: str) -> float | None:
        """Return the seconds until a suppressed notification's follow-up re-poll is due.

        The follow-up is due when the dedup window of ``resource_href`` ends.
        Return None when the resource has no dedup entry.

        An entry written by :meth:`record_notification_ancestry` gets a
        follow-up too. The targeted fetch behind it read the DERControlList,
        not the DERProgram, and the server may have changed the program or its
        default in the same burst. No resource version is available to prove
        the change was already read.
        """
        last = self._dedup_cache.get(resource_href)
        if last is None:
            return None
        return max(0.0, last + self._DEDUP_WINDOW - time.monotonic())

    def forget_notification(self, resource_href: str) -> None:
        """Forget that a notification for ``resource_href`` was seen.

        Called when acting on it failed, so a redelivery within the dedup
        window is processed rather than skipped as a duplicate.
        """
        self._dedup_cache.pop(resource_href, None)

    def record_notification_ancestry(self, resource_href: str) -> None:
        """Record program-scope parent paths in dedup cache after a targeted fetch.

        When a targeted fetch for /edev/1/derp/3/derc succeeds, record ancestor
        paths up to and including /derp (/edev/1/derp/3, /edev/1/derp) so that
        the server's same-batch DERProgram and DERProgramList notifications
        are not re-polled at once. Each one suppressed schedules a single
        follow-up re-poll when the window ends (see :meth:`followup_delay`), so
        a change to the program in the same burst is still read.

        Walk stops at /derp. FSAList (/edev/.../fsa, /edev/.../fsa/N) and
        EndDeviceList (/edev, /edev/N) ancestors represent independent structural
        changes that fire alongside /derc bursts during mid-test mutations
        (e.g. conformance test BASIC-003 remove_derp + add_fsa). Suppressing them would
        swallow legitimate full-rediscovery triggers.
        """
        now = time.monotonic()
        path = resource_href.rstrip("/")
        parts = path.strip("/").split("/")
        for i in range(len(parts) - 1, 0, -1):
            parent = "/" + "/".join(parts[:i])
            self._dedup_cache[parent] = now
            if parts[i - 1] == "derp":
                break
