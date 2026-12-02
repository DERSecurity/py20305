"""DER response building and posting to the IEEE 2030.5 server."""

from __future__ import annotations

import asyncio
import enum
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from py20305.events.modes_bitmask import build_modes_responded, build_modes_responded2

if TYPE_CHECKING:
    from py20305.client.http import Sep2Client
from py20305.commands import CommandNotPermittedError
from py20305.connectors.base import ConnectorValueError
from py20305.connectors.control_errors import (
    DeviceNotConfiguredError,
    DeviceOfflinePermanentError,
    DeviceOfflineTransientError,
    InvalidControlValueError,
    ModeNotSupportedError,
    OptOutError,
)
from py20305.models.sep.sep import (
    DefaultDercontrol1,
    DefaultDercontrolResponse,
    DefaultDercontrolType,
    Dercontrol1,
    DercontrolBase,
    DercontrolResponse,
    DercontrolType2,
    MRidtype,
    PriceResponse,
    TimeTariffInterval1,
    TimeType,
)
from py20305.server_profile import ServerProfile

logger = logging.getLogger(__name__)


class ResponseCode(enum.IntEnum):
    """IEEE 2030.5 response status codes for the DER function set.

    The values follow IEEE 2030.5-2023 Table 31. IEEE 2030.5-2018 Table 27
    assigns the same values to 1 to 14 and 252 to 254, and reserves 15
    (``RESUMED``) and 251 (``NOT_SUPPORTED``); see
    :meth:`~py20305.server_profile.ServerProfile.wire_response_code`.
    """

    ACKNOWLEDGED = 1
    ACTIVE = 2
    COMPLETED = 3
    OPT_OUT = 4
    OPT_IN = 5
    CANCELLED = 6
    SUPERSEDED = 7
    PARTIAL_OPT_OUT = 8
    PARTIAL_OPT_IN = 9
    COMPLETE_NO_PARTICIPATION = 10
    SUPERSEDED_ALTERNATE_SERVER = 13
    SUPERSEDED_ALTERNATE_PROGRAM = 14
    RESUMED = 15
    NOT_SUPPORTED = 251
    NOT_APPLICABLE = 252
    INVALID = 253
    EXPIRED = 254


# IEEE 2030.5 §8.10.3.1 responseRequired bitfield. A response is only POSTed
# when the bit governing its status code is set in the event's responseRequired
# attribute. CSIP servers set 0x07 (all bits) to request a response at every
# state; an explicit 0x00 (or absent attribute, which xsdata defaults to 0x00)
# means no responses are requested.
_RR_MESSAGE_RECEIVED = 0x01  # bit 0: indicate the message was received
_RR_SPECIFIC_RESPONSE = 0x02  # bit 1: indicate specific responses (state changes)
_RR_END_USER_RESPONSE = 0x04  # bit 2: end-user / customer response (opt in/out)

_END_USER_CODES = frozenset(
    {
        ResponseCode.OPT_OUT,
        ResponseCode.OPT_IN,
        ResponseCode.PARTIAL_OPT_OUT,
        ResponseCode.PARTIAL_OPT_IN,
    }
)


def _required_bit_for(code: ResponseCode) -> int:
    """Return the responseRequired bit that governs *code* (§8.10.3.1)."""
    if code == ResponseCode.ACKNOWLEDGED:
        return _RR_MESSAGE_RECEIVED
    if code in _END_USER_CODES:
        return _RR_END_USER_RESPONSE
    # Event-lifecycle codes (Active, Completed, Cancelled, Superseded, Expired,
    # ...) are "specific responses".
    return _RR_SPECIFIC_RESPONSE


def response_required_allows(response_required: bytes | None, code: ResponseCode) -> bool:
    """Whether the event's responseRequired bitfield requests a *code* response.

    IEEE 2030.5 §8.10.3.1: a client SHALL only POST a response when the
    corresponding bit is set. ``None``/empty/``0x00`` all mean "no bits set" ->
    no response requested.
    """
    flags = int.from_bytes(response_required or b"\x00", "big")
    return bool(flags & _required_bit_for(code))


#: Control-dispatch outcome -> IEEE 2030.5 Table 31 code.
#:
#: ``OptOutError`` is the odd one out: it reports a *decision* the connector made
#: on the customer's behalf, so it maps to status 4 rather than to a capability
#: limit. The rest report an inability, and all but ``DeviceNotConfiguredError``
#: and ``ConnectorValueError`` collapse onto "not supported" because Table 31 has
#: no code for a device that is merely unreachable right now -- a transient outage
#: therefore reports the same code as a permanent one.
#:
#: ``ConnectorValueError`` is the one entry that blames the *event* rather than
#: the device: a control parameter outside the range the profile permits could
#: not have been applied by any device, so it reports 253 (Invalid) instead of
#: defaulting to the 251 fall-through below. It is raised by the in-process
#: connectors; ``InvalidControlValueError`` is the same condition arriving from a
#: an out-of-process connector, and both must map to the same code.
#:
#: ``CommandNotPermittedError`` means the device takes its setpoints from
#: another interface, so IEEE 2030.5 controls are not applicable to it as
#: configured. It reports 252 (Not Applicable), the code for a control the device
#: is not set up to take, as ``DeviceNotConfiguredError`` does. Table 31 has no
#: code for a refusal by local configuration, and 251 (Not Supported) would say
#: the device lacks the function. 4 (Opt-Out) is a user's choice about one
#: event, not standing configuration about which interface commands the device.
#:
#: A rejection says the client cannot claim the event started, not that it
#: gave up applying the control: a dispatch that merely outran the activation
#: ceiling is left running and can still reach the device.
_DISPATCH_ERROR_CODES: tuple[tuple[type[BaseException], ResponseCode], ...] = (
    (OptOutError, ResponseCode.OPT_OUT),
    (CommandNotPermittedError, ResponseCode.NOT_APPLICABLE),
    (DeviceNotConfiguredError, ResponseCode.NOT_APPLICABLE),
    (ConnectorValueError, ResponseCode.INVALID),
    (InvalidControlValueError, ResponseCode.INVALID),
    (ModeNotSupportedError, ResponseCode.NOT_SUPPORTED),
    (DeviceOfflinePermanentError, ResponseCode.NOT_SUPPORTED),
    (DeviceOfflineTransientError, ResponseCode.NOT_SUPPORTED),
)


def response_code_for_dispatch_error(exc: BaseException) -> ResponseCode:
    """Map an unsuccessful control dispatch onto the code to report.

    An unclassified failure falls through to ``NOT_SUPPORTED``: the client
    lacks a precise reason, but the control still was not applied,
    and reporting ACTIVE for it would assert something that did not happen. The
    in-process connector path does not raise the typed control errors, so its
    failures land here until those connectors are migrated.

    Note the fall-through is deliberately a capability limit, never status 4: an
    opt-out has to be an explicit ``OptOutError``, so no unrecognized error can
    be misreported to the head-end as a customer decision.
    """
    for exc_type, code in _DISPATCH_ERROR_CODES:
        if isinstance(exc, exc_type):
            return code
    return ResponseCode.NOT_SUPPORTED


#: IEEE 2030.5-2018 reserves 251 and gives 252 the meaning that 2030.5-2023
#: assigns to 251, so a rejection bound for a 2018 server has to go out as
#: 252. ``NOT_APPLICABLE`` is already 252 and passes through unchanged, which
#: collapses the two codes onto one wire value -- the Response resource carries
#: no reason field in either revision, so nothing can preserve the distinction.
#: The original code stays in the logs.
#:
#: ``INVALID`` (253) is deliberately absent: 2030.5-2018 assigns 253 the same
#: meaning, so it needs no translation and a 2018 head-end can still tell
#: invalid-event-data apart from a capability limit.
#:
#: Both bundled schemas type ``Response.status`` as a bare ``UInt8`` and defer
#: the meanings to the standard's text: IEEE 2030.5-2018 Table 27 ("15 to 251
#: Reserved", 252 "Rejected: control parameter not applicable") and
#: IEEE 2030.5-2023 Table 31 (251 "Not Supported", 252 "Not Applicable").
def translate_code_for_revision(code: ResponseCode, *, profile: ServerProfile) -> ResponseCode:
    """Map *code* onto the response status table of the server's edition.

    The table is the profile's (:meth:`ServerProfile.wire_response_code`).
    """
    return ResponseCode(profile.wire_response_code(code.value))


def _resolve_wire_code(
    derc: Dercontrol1, code: ResponseCode, *, profile: ServerProfile, mrid: bytes
) -> ResponseCode:
    """Resolve the status code that actually goes on the wire.

    Two adjustments, applied in order:

    * An opt-out the event's ``responseRequired`` does not request would
      be dropped by the caller's gate, leaving the head-end with a Received and
      then silence for an event the client declined to perform. Report it as
      a capability limit instead -- that rides the specific-response bit -- and
      log that the reason was downgraded. Misreporting the reason beats
      reporting nothing; the true reason stays in the log.
    * 2030.5-2018 reserves 251, so rejections translate to 252 there.
      Applied second, so a downgraded opt-out is translated too.
    """
    if code == ResponseCode.OPT_OUT and not response_required_allows(
        derc.response_required, ResponseCode.OPT_OUT
    ):
        logger.info(
            "responseRequired=%s does not request end-user responses; reporting "
            "opt-out as %s instead for mrid=%s",
            (derc.response_required or b"\x00").hex(),
            ResponseCode.NOT_SUPPORTED.name,
            mrid.hex()[:8],
        )
        code = ResponseCode.NOT_SUPPORTED
    wire = translate_code_for_revision(code, profile=profile)
    if wire is not code:
        logger.debug("2018 table: %s -> %s for mrid=%s", code.name, wire.name, mrid.hex()[:8])
    return wire


class ResponseTracker:
    """Deduplicates DER response posts and provides expiry-based pruning.

    Dedup key is ``(mrid, code, lfdi)`` so that the same event can produce
    separate responses for different devices (required by multi-device AGG
    conformance tests).
    """

    def __init__(self) -> None:
        self._sent: dict[tuple[bytes, ResponseCode, bytes], int] = {}
        #: Keys claimed by a POST that has not returned, each mapped to a future
        #: resolved with whether that POST landed. Held apart from ``_sent`` so
        #: an age prune cannot evict a response still in flight.
        self._in_flight: dict[tuple[bytes, ResponseCode, bytes], asyncio.Future[bool]] = {}
        #: Told about each response once its POST has returned or failed, as
        #: ``(mrid, code, lfdi, at, error)``, with ``error`` None on success.
        #: The operations history listens here; None when nothing does.
        self.observer: Callable[[bytes, ResponseCode, bytes, int, str | None], None] | None = None
        #: Told about each response as it is marked sent, as ``(mrid, code,
        #: lfdi, at)``. The shared event state records it here. Not told about
        #: responses loaded with :meth:`restore`.
        self.on_sent: Callable[[bytes, ResponseCode, bytes, int], None] | None = None

    def notify(
        self, mrid: bytes, code: ResponseCode, lfdi: bytes, at: int, error: str | None = None
    ) -> None:
        """Tell the observer how one POST ended. Never raises."""
        if self.observer is None:
            return
        try:
            self.observer(mrid, code, lfdi, at, error)
        except Exception:
            logger.debug("Response observer failed for mrid=%s", mrid.hex()[:8], exc_info=True)

    def already_sent(self, mrid: bytes, code: ResponseCode, lfdi: bytes) -> bool:
        """True if this response was sent, or is being sent right now.

        In-flight posts count, so a concurrent caller does not send a second
        copy. :meth:`has_responded` answers the narrower question -- whether
        anything has actually reached the server for this event -- and the two
        therefore disagree for the duration of a POST.
        """
        key = (mrid, code, lfdi)
        return key in self._sent or key in self._in_flight

    async def reserve(self, mrid: bytes, code: ResponseCode, lfdi: bytes) -> bool:
        """Claim this key, waiting out anyone already posting it.

        Returns True when the caller must post, False when the response is
        already the server's. A caller that arrives while another is posting
        waits for that POST's outcome rather than being turned away: the DER
        status-2 path runs once per state transition and has no retry driver,
        so giving up on the strength of someone else's attempt would let a
        failed POST mean the response is never sent at all.

        The check and the claim have no await between them, so the claim itself
        is atomic on one event loop.
        """
        key = (mrid, code, lfdi)
        while True:
            if key in self._sent:
                return False
            in_flight = self._in_flight.get(key)
            if in_flight is None:
                self._in_flight[key] = asyncio.get_running_loop().create_future()
                return True
            # Someone else holds it. Their outcome decides ours: if their POST
            # landed there is nothing to do, and if it did not, this caller
            # goes back around and claims the key itself.
            if await asyncio.shield(in_flight):
                return False

    def release(self, mrid: bytes, code: ResponseCode, lfdi: bytes) -> None:
        """Give up a claim whose POST never landed, so a waiter can take it."""
        in_flight = self._in_flight.pop((mrid, code, lfdi), None)
        if in_flight is not None and not in_flight.done():
            in_flight.set_result(False)

    def has_responded(self, mrid: bytes) -> bool:
        """True if any response (any code, any device) was already sent for *mrid*.

        Used to suppress a spurious EXPIRED on an event we already handled (e.g.
        ran to COMPLETED) that the event store pruned and a later poll
        re-discovered -- IEEE 2030.5 §10.2.2.3 rule j scopes EXPIRED to events
        already past their end *when first received*.
        """
        return any(sent_mrid == mrid for sent_mrid, _code, _lfdi in self._sent)

    def mark_sent(self, mrid: bytes, code: ResponseCode, lfdi: bytes, now: int) -> None:
        key = (mrid, code, lfdi)
        self._sent[key] = now
        in_flight = self._in_flight.pop(key, None)
        if in_flight is not None and not in_flight.done():
            in_flight.set_result(True)
        if self.on_sent is not None:
            try:
                self.on_sent(mrid, code, lfdi, now)
            except Exception:
                logger.warning(
                    "Could not record the response for mrid=%s in the shared event state",
                    mrid.hex()[:8],
                    exc_info=True,
                )

    def restore(self, mrid: bytes, code: ResponseCode, lfdi: bytes, at: int) -> None:
        """Count a response another process posted as sent, without telling ``on_sent``."""
        self._sent.setdefault((mrid, code, lfdi), at)

    def sent_for(self, lfdi: bytes) -> list[tuple[bytes, ResponseCode, int]]:
        """Return ``(mrid, code, at)`` for each response sent for ``lfdi``."""
        return [(m, c, at) for (m, c, who), at in self._sent.items() if who == lfdi]

    def prune(self, now: int, max_age: int = 7200) -> None:
        """Remove entries older than max_age seconds."""
        expired = [k for k, ts in self._sent.items() if now - ts > max_age]
        for k in expired:
            del self._sent[k]

    def retain_mrids(self, live_mrids: set[bytes]) -> None:
        """Drop dedup entries whose event mRID is not in *live_mrids*.

        Liveness-scoped eviction (vs :meth:`prune`'s age-based one) suits callers
        that re-scan a known set of events each cycle and must never re-post for a
        still-present event: an age prune could drop a long-lived event's entry
        and cause a duplicate post, whereas this only forgets events that are gone.
        """
        stale = [key for key in self._sent if key[0] not in live_mrids]
        for key in stale:
            del self._sent[key]

    def __len__(self) -> int:
        return len(self._sent)


async def post_der_response(
    http: Sep2Client,
    derc: Dercontrol1,
    code: ResponseCode,
    lfdi: bytes,
    tracker: ResponseTracker,
    *,
    now_ts: int | None = None,
    supported_modes2: int | None = None,
) -> None:
    """Post a DERControlResponse to the server.

    Uses replyTo from the DERControl.  If replyTo is absent the response is
    skipped (the server failed to provide a destination, per IEEE 2030.5
    Section 8.10.3.1).

    ``now_ts`` sets ``createdDateTime`` (and the tracker stamp); the event
    processor passes server-timebase time so the server sees its own clock.
    Defaults to the local clock.

    ``supported_modes2`` is the DERControlType2 bitmap of the controls the device
    supports. ``modesResponded2`` reports only the additional modes the control
    sets that the device supports, so a device never claims a mode it cannot
    apply; None means unknown, and none is reported.
    """
    mrid = derc.m_rid.value
    # Resolve before gating and dedup so both act on the value that actually
    # goes on the wire: under 2018 two codes collapse onto one, and the server
    # must not receive it twice.
    code = _resolve_wire_code(derc, code, profile=http.profile, mrid=mrid)
    if not response_required_allows(derc.response_required, code):
        logger.debug(
            "responseRequired=%s does not request %s; skipping response mrid=%s",
            (derc.response_required or b"\x00").hex(),
            code.name,
            mrid.hex()[:8],
        )
        return

    path = derc.reply_to
    if not path:
        logger.warning(
            "No replyTo on control mrid=%s; skipping %s response", mrid.hex()[:8], code.name
        )
        return

    # Reserved rather than checked: the per-device fan-out posts concurrently,
    # and a check that the POST separates from its mark lets two responses out
    # for one (mrid, code, lfdi).
    if not await tracker.reserve(mrid, code, lfdi):
        logger.debug("Skipping duplicate response mrid=%s code=%s", mrid.hex(), code.name)
        return

    # Everything from here sits inside the release: a raise while building the
    # response would otherwise leak the claim, and nothing prunes it.
    sent = False
    try:
        now_ts = now_ts if now_ts is not None else int(time.time())
        # modesResponded was added in IEEE 2030.5-2023; the profile says whether this
        # server takes it. modesResponded2 carries only the additional modes the
        # control sets that the device supports and the profile permits.
        profile = http.profile
        modes = (
            build_modes_responded(derc.dercontrol_base) if profile.sends_modes_responded else None
        )
        modes2 = (
            build_modes_responded2(derc.dercontrol_base, profile.mask_modes2(supported_modes2 or 0))
            if profile.sends_modes_responded2
            else None
        )
        response = DercontrolResponse(
            end_device_lfdi=lfdi,
            status=code.value,
            subject=MRidtype(value=mrid),
            created_date_time=TimeType(value=now_ts),
            modes_responded=modes,
            modes_responded2=modes2,
        )
        await http.post(path, response)
        tracker.mark_sent(mrid, code, lfdi, now_ts)
        sent = True
        tracker.notify(mrid, code, lfdi, now_ts)
        logger.info(
            "Response posted: mrid=%s lfdi=%s %s -> %s",
            mrid.hex()[:8],
            lfdi.hex()[:8].upper(),
            code.name,
            path,
        )
    except Exception as exc:
        logger.warning(
            "Failed to post response mrid=%s code=%s", mrid.hex()[:8], code.name, exc_info=True
        )
        tracker.notify(
            mrid, code, lfdi, int(time.time()) if now_ts is None else now_ts, error=str(exc)
        )
    finally:
        # In `finally`, not in the `except`: cancellation raises
        # CancelledError, which is not an Exception, and `_in_flight` is never
        # pruned -- so a claim released only on Exception would survive a
        # shutdown and silence this response for the life of the process.
        # Cancellation still propagates; only the claim is given back.
        if not sent:
            tracker.release(mrid, code, lfdi)


async def post_default_response(
    http: Sep2Client,
    dderc: DefaultDercontrol1,
    code: ResponseCode,
    lfdi: bytes,
    tracker: ResponseTracker,
    *,
    modes: DercontrolBase,
    now_ts: int | None = None,
    supported_modes2: int | None = None,
) -> None:
    """Post a DefaultDERControlResponse for ``dderc`` to its replyTo.

    ``modes`` holds the DERControl Modes the response applies to: a
    DERControlBase with only those elements set. Skipped when the default's
    responseRequired does not ask for ``code``, when it names no replyTo, and
    when this (mRID, code, LFDI) was already answered.
    """
    mrid = dderc.m_rid.value
    if not response_required_allows(dderc.response_required, code):
        logger.debug(
            "responseRequired=%s does not request %s; skipping default response mrid=%s",
            (dderc.response_required or b"\x00").hex(),
            code.name,
            mrid.hex()[:8],
        )
        return
    path = dderc.reply_to
    if not path:
        logger.debug(
            "No replyTo on default control mrid=%s; skipping %s response",
            mrid.hex()[:8],
            code.name,
        )
        return
    if not await tracker.reserve(mrid, code, lfdi):
        logger.debug("Skipping duplicate default response mrid=%s code=%s", mrid.hex(), code.name)
        return

    sent = False
    try:
        now_ts = now_ts if now_ts is not None else int(time.time())
        profile = http.profile
        modes2 = (
            build_modes_responded2(modes, profile.mask_modes2(supported_modes2 or 0))
            if profile.sends_modes_responded2
            else None
        )
        response = DefaultDercontrolResponse(
            end_device_lfdi=lfdi,
            status=code.value,
            subject=MRidtype(value=mrid),
            created_date_time=TimeType(value=now_ts),
            # The removal concerns DERControl Modes; no DefaultDERControl
            # setting (setGradW and the enter-service settings) is reported.
            defaults_responded=DefaultDercontrolType(value=b"\x00\x00\x00\x00"),
            modes_responded=build_modes_responded(modes),
            modes_responded2=modes2
            if modes2 is not None
            else DercontrolType2(value=b"\x00\x00\x00\x00"),
        )
        await http.post(path, response)
        tracker.mark_sent(mrid, code, lfdi, now_ts)
        sent = True
        tracker.notify(mrid, code, lfdi, now_ts)
        logger.info(
            "Default response posted: mrid=%s lfdi=%s %s -> %s",
            mrid.hex()[:8],
            lfdi.hex()[:8].upper(),
            code.name,
            path,
        )
    except Exception as exc:
        logger.warning(
            "Failed to post default response mrid=%s code=%s",
            mrid.hex()[:8],
            code.name,
            exc_info=True,
        )
        tracker.notify(
            mrid, code, lfdi, int(time.time()) if now_ts is None else now_ts, error=str(exc)
        )
    finally:
        # Given back on any exit that did not post, including cancellation, so
        # a later pass can answer the removal.
        if not sent:
            tracker.release(mrid, code, lfdi)


async def post_price_response(
    http: Sep2Client,
    interval: TimeTariffInterval1,
    code: ResponseCode,
    lfdi: bytes,
    tracker: ResponseTracker,
    *,
    now_ts: int | None = None,
) -> None:
    """Post a PriceResponse for a consumed TimeTariffInterval.

    IEEE 2030.5 Price function set: when a TimeTariffInterval's responseRequired
    bitfield requests it, the price-responsive client acknowledges receipt.
    Reuses the DER response machinery -- the responseRequired bit gating
    (:func:`response_required_allows`) and the per-(mrid, code, lfdi) dedup
    tracker -- but builds a ``PriceResponse`` (no DER modesResponded).

    ``now_ts`` sets ``createdDateTime`` (and the tracker stamp); the tariff
    processor passes FSA-scoped server-timebase time so the server sees its own
    clock (Response.createdDateTime is relative to the event's Time server).
    Defaults to the local clock.
    """
    mrid = interval.m_rid.value
    if not response_required_allows(interval.response_required, code):
        logger.debug(
            "responseRequired=%s does not request %s; skipping price response mrid=%s",
            (interval.response_required or b"\x00").hex(),
            code.name,
            mrid.hex()[:8],
        )
        return

    path = interval.reply_to
    if not path:
        logger.warning(
            "No replyTo on tariff interval mrid=%s; skipping %s response",
            mrid.hex()[:8],
            code.name,
        )
        return

    if not await tracker.reserve(mrid, code, lfdi):
        logger.debug("Skipping duplicate price response mrid=%s code=%s", mrid.hex(), code.name)
        return

    sent = False
    try:
        now_ts = now_ts if now_ts is not None else int(time.time())
        response = PriceResponse(
            end_device_lfdi=lfdi,
            status=code.value,
            subject=MRidtype(value=mrid),
            created_date_time=TimeType(value=now_ts),
        )
        await http.post(path, response)
        tracker.mark_sent(mrid, code, lfdi, now_ts)
        sent = True
        logger.info(
            "Price response posted: mrid=%s lfdi=%s %s -> %s",
            mrid.hex()[:8],
            lfdi.hex()[:8].upper(),
            code.name,
            path,
        )
    except Exception:
        logger.warning(
            "Failed to post price response mrid=%s code=%s",
            mrid.hex()[:8],
            code.name,
            exc_info=True,
        )
    finally:
        # Same reason as the DER path: cancellation is not an Exception, and a
        # leaked claim is permanent.
        if not sent:
            tracker.release(mrid, code, lfdi)
