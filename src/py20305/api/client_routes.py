"""Management API routes.

A router factory returning an ``APIRouter`` with the management endpoints,
which need only a :class:`~py20305.client.csip_client.CsipClient`
and a :class:`~py20305.telemetry.manager.TelemetryManager` behind
them.

:func:`~py20305.api.app.create_app` includes this router, but it
is exported separately on purpose: an application embedding this client and
running its own FastAPI app can ``include_router`` it directly, mounting the
client's endpoints wherever it wants them alongside its own.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from py20305._log import get_logger
from py20305.api.service import ClientAPIService, unavailable_time_body

logger = get_logger(__name__)


async def _json_body(request: Request) -> Any:
    """Return the request's JSON body, or ``{}`` when it is not sent as JSON.

    Compares the media type only, so ``application/json; charset=utf-8``,
    which several HTTP clients send by default, counts as JSON.
    """
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        return {}
    return await request.json()


def create_client_router(
    service_getter: Callable[[], ClientAPIService | None],
) -> APIRouter:
    """Create a router with client-level management API endpoints.

    Args:
        service_getter: Callable that returns the current ``ClientAPIService``
            (or subclass).  May return ``None`` when the client is not yet
            connected — routes handle this gracefully.

    Returns:
        A FastAPI ``APIRouter`` ready to be included via ``include_router``.
    """
    router = APIRouter()

    # -----------------------------------------------------------------
    # Status and State
    # -----------------------------------------------------------------

    @router.get("/status", summary="Get the client status")
    async def get_status(request: Request) -> dict[str, Any]:
        """Return the client's status.

        While the client is running, the ``connection`` block reports its
        connection to the IEEE 2030.5 server: ``phase``, ``detail``,
        ``attempts`` and ``retry_in_seconds``. The management API keeps
        answering while that connection is down.
        """
        service = service_getter()
        status: dict[str, Any] = (
            {"status": "not_connected", "server_alive": False}
            if service is None
            else service.get_status()
        )
        conn = getattr(request.app.state, "connection", None)
        if conn is not None:
            status["connection"] = conn.to_dict()
        return status

    # -----------------------------------------------------------------
    # Time
    # -----------------------------------------------------------------

    #: Both variants of the body, declared so ``/openapi.json`` describes the
    #: text form as well as the JSON one. ``response_model`` cannot express a
    #: route that answers in two media types, so the schemas are given here.
    _TIME_JSON_SCHEMA: dict[str, Any] = {
        "type": "object",
        "properties": {
            "current_time": {"type": "integer", "nullable": True},
            "local_time": {"type": "integer", "nullable": True},
            "tz_offset": {"type": "integer", "nullable": True},
            "dst_offset": {"type": "integer", "nullable": True},
            "dst_active": {"type": "boolean", "nullable": True},
            "quality": {"type": "integer", "nullable": True},
            "source": {"type": "string", "enum": ["server", "unavailable"]},
            "offset_seconds": {"type": "number", "nullable": True},
            "age_seconds": {"type": "number", "nullable": True},
            "href": {"type": "string", "nullable": True},
            "scope": {"type": "string", "enum": ["global", "fsa"], "nullable": True},
            "fsa_href": {"type": "string", "nullable": True},
            "spread_seconds": {"type": "number", "nullable": True},
            "timebase_enabled": {"type": "boolean", "nullable": True},
        },
        "required": ["current_time", "source"],
    }

    @router.get(
        "/time",
        response_model=None,
        summary="Get the server time, corrected for local clock drift",
        responses={
            200: {
                "description": (
                    "A Time resource has been observed; the reading is server-true. "
                    "Only `current_time` and `source` are guaranteed: the time zone "
                    "fields are null whenever no Time resource is currently held, "
                    "which happens for the duration of a rediscovery. `scope` is "
                    "`global` when the DeviceCapability's Time resource answered "
                    "and `fsa` when the head-end links Time only from its "
                    "FunctionSetAssignments, in which case `fsa_href` names the FSA "
                    "and `spread_seconds` is how far the FSAs' observations differ."
                ),
                "content": {
                    "application/json": {"schema": _TIME_JSON_SCHEMA},
                    "text/plain": {
                        "schema": {"type": "string"},
                        "example": "1787263352",
                    },
                },
            },
            503: {
                "description": (
                    "No Time resource observed yet; no server-true reading exists. "
                    "Every derived field is null, and the text variant emits no "
                    "number."
                ),
                "content": {
                    "application/json": {"schema": _TIME_JSON_SCHEMA},
                    "text/plain": {
                        "schema": {"type": "string"},
                        "example": "unavailable",
                    },
                },
            },
        },
    )
    async def get_time(
        request: Request,
        fmt: str | None = Query(
            default=None,
            alias="format",
            description=(
                "Set to 'text' for a bare epoch-seconds integer instead of JSON. "
                "Equivalent to sending 'Accept: text/plain'."
            ),
        ),
    ) -> Response:
        """Return the current time as the IEEE 2030.5 server reports it.

        Use this on a device whose own clock cannot be trusted, for example on a
        network where the server is the only reachable host and NTP is not
        available.

        ``format=text`` returns only the epoch seconds, as a bare integer.

        503 means the client has not yet read the server's Time resource. The
        text variant then returns no integer, so a caller that checks only the
        status code cannot mistake an unsynchronized reading for a synchronized
        one.
        """
        # The text variant serves consumers that cannot easily parse JSON.
        # Media types are case-insensitive (RFC 9110 8.3.1), so `Text/Plain`
        # selects the text variant exactly as `text/plain` does.
        accept = request.headers.get("accept", "").lower()
        wants_text = fmt == "text" or "text/plain" in accept

        service = service_getter()
        payload = unavailable_time_body() if service is None else service.get_time()
        available = payload.get("source") == "server"
        status_code = 200 if available else 503

        # A cached clock reading is wrong in a way the consumer cannot detect,
        # and the text variant is aimed at the stacks most likely to sit behind
        # an intermediary nobody configured.
        headers = {"Cache-Control": "no-store"}

        if wants_text:
            body = str(payload["current_time"]) if available else "unavailable"
            return PlainTextResponse(body, status_code=status_code, headers=headers)
        return JSONResponse(payload, status_code=status_code, headers=headers)

    # -----------------------------------------------------------------
    # Devices
    # -----------------------------------------------------------------

    @router.get("/devices", summary="List the discovered end devices")
    async def get_devices() -> dict[str, Any]:
        """Return the EndDevices the client discovered on the server."""
        service = service_getter()
        if service is None:
            return {"devices": []}
        return service.get_devices()

    # -----------------------------------------------------------------
    # Controls
    # -----------------------------------------------------------------

    @router.get("/derc_controls", summary="Get the default and current DER controls")
    async def get_derc_controls() -> dict[str, Any]:
        """Return each program's DefaultDERControl and the active and scheduled DERControls.

        ``dderc_dict`` and ``default_controls`` hold the DefaultDERControls, keyed
        by program id and by program href. ``active_events`` and
        ``scheduled_events`` are keyed by the control's mRID in hex.
        """
        service = service_getter()
        if service is None:
            return {
                "derc_controls": {
                    "dderc_dict": {},
                    "default_controls": {},
                    "active_events": {},
                    "scheduled_events": {},
                }
            }
        return service.get_derc_controls()

    @router.get("/events", summary="List DER control events by state")
    async def get_events() -> dict[str, Any]:
        """Return the DERControl events the client knows, grouped by state.

        The groups are ``active``, ``scheduled``, ``completed``, ``cancelled``
        and ``superseded``, each keyed by the event's mRID in hex.
        """
        service = service_getter()
        if service is None:
            return {
                "events": {
                    "active": {},
                    "scheduled": {},
                    "completed": {},
                    "cancelled": {},
                    "superseded": {},
                }
            }
        return service.get_events()

    @router.get("/responses", summary="List the responses posted to the server")
    async def get_responses() -> dict[str, Any]:
        """Return all posted DER responses, grouped by mRID."""
        service = service_getter()
        if service is None:
            return {"responses": {}}
        return service.get_responses()

    # -----------------------------------------------------------------
    # Operations history
    # -----------------------------------------------------------------
    # Plain functions, not coroutines: FastAPI runs them in its thread pool, so
    # a history read never holds up the event loop that applies controls.

    @router.get("/history", summary="Get the operations history status")
    def get_history_status() -> dict[str, Any]:
        """Return which parts of the operations history are on, and their size."""
        service = service_getter()
        return {"enabled": False} if service is None else service.get_history_status()

    @router.get("/history/events", summary="List event summaries in a time window")
    def get_history_events(
        since: float | None = Query(None, description="Epoch seconds; window start."),
        until: float | None = Query(None, description="Epoch seconds; window end."),
        program_href: str | None = Query(None, description="Only this DERProgram."),
        limit: int = Query(500, ge=1, le=10000),
    ) -> dict[str, Any]:
        """Return one summary per event whose time under control overlaps the window."""
        service = service_getter()
        if service is None:
            return {"enabled": False, "events": []}
        return service.get_history_events(
            since=since, until=until, program_href=program_href, limit=limit
        )

    @router.get(
        "/history/events/{event_mrid}", response_model=None, summary="Get one event's history"
    )
    def get_history_event(event_mrid: str) -> dict[str, Any] | JSONResponse:
        """Return an event's summary, audit records, responses and device writes."""
        service = service_getter()
        if service is None:
            return {"enabled": False}
        body = service.get_history_event(event_mrid)
        if body is None:
            return JSONResponse(status_code=404, content={"detail": "No history for this event"})
        return body

    @router.get("/history/writes", summary="List device writes")
    def get_history_writes(
        event_mrid: str | None = Query(None, description="Writes this event applied or caused."),
        lfdi: str | None = Query(None),
        control: str | None = Query(None, description="Connector operation, e.g. p_lim."),
        since: float | None = Query(None),
        until: float | None = Query(None),
        limit: int = Query(1000, ge=1, le=100000),
    ) -> dict[str, Any]:
        """Return device writes, oldest first."""
        service = service_getter()
        if service is None:
            return {"enabled": False, "writes": []}
        return service.get_history_writes(
            event_mrid=event_mrid,
            lfdi=lfdi,
            control=control,
            since=since,
            until=until,
            limit=limit,
        )

    @router.get("/history/intervals", summary="List measured intervals")
    def get_history_intervals(
        lfdi: str | None = Query(None),
        since: float | None = Query(None),
        until: float | None = Query(None),
        limit: int = Query(10000, ge=1, le=100000),
        series: Literal["device", "site"] = Query(
            "device", description="'device' for the devices, 'site' for the site meter."
        ),
    ) -> dict[str, Any]:
        """Return measured intervals of one series, oldest first."""
        service = service_getter()
        if service is None:
            return {"enabled": False, "intervals": []}
        return service.get_history_intervals(
            lfdi=lfdi, since=since, until=until, limit=limit, series=series
        )

    @router.get("/history/baseline", response_model=None, summary="Get a comparison-day baseline")
    def get_history_baseline(
        start: float = Query(..., description="Epoch seconds; start of the window."),
        end: float = Query(..., description="Epoch seconds; end of the window."),
        lfdi: str | None = Query(None, description="One device; omitted sums all devices."),
        days: int = Query(10, ge=1, le=60),
        lookback_days: int = Query(45, ge=1, le=400),
        weekdays_only: bool = Query(True),
        tz: str | None = Query(
            None, description="IANA zone for local days, e.g. America/Los_Angeles."
        ),
        series: Literal["device", "site"] = Query(
            "device", description="'device' for the devices, 'site' for the site meter."
        ),
    ) -> dict[str, Any] | JSONResponse:
        """Return a comparison-day baseline for a window, with event days left out."""
        service = service_getter()
        if service is None:
            return {"enabled": False}
        try:
            return service.get_history_baseline(
                start,
                end,
                lfdi=lfdi,
                days=days,
                lookback_days=lookback_days,
                weekdays_only=weekdays_only,
                tz=tz,
                series=series,
            )
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"detail": str(exc)})

    @router.get("/tariffs", summary="List the tariff profiles and their prices")
    async def get_tariffs() -> dict[str, Any]:
        """Return discovered Pricing tariff profiles with per-interval prices."""
        service = service_getter()
        if service is None:
            return {"profiles": []}
        return await service.get_tariffs()

    @router.get("/programs", summary="List the discovered DER programs")
    async def get_programs() -> dict[str, Any]:
        """Return the DERPrograms the client discovered.

        Each entry has the program's href, primacy, description and
        DefaultDERControl, and the number of DERControls and DERCurves it holds
        (``der_controls_count``, ``der_curves_count``). Read ``/derc_controls``
        or ``/events`` for the controls themselves.
        """
        service = service_getter()
        if service is None:
            return {"programs": []}
        return service.get_der_programs()

    # -----------------------------------------------------------------
    # Log Events
    # -----------------------------------------------------------------

    @router.get("/logevents", summary="List the posted log events")
    async def get_log_events() -> dict[str, Any]:
        """Return the LogEvents the client has posted to the server.

        ``enabled`` is false when the client has no telemetry manager.
        """
        service = service_getter()
        if service is None:
            return {"events": [], "enabled": False}
        return service.get_log_events()

    @router.post("/logevents", summary="Post a burst of log events")
    async def trigger_log_event(request: Request) -> dict[str, Any]:
        """Post a burst of LogEvents to the first device that has a LogEventList.

        Used by the CSIP conformance test BASIC-027. Optional JSON body:
        ``alarm_status`` (default 1) and ``details``. The burst runs in the
        background, so the call returns before the events are posted.
        """
        service = service_getter()
        if service is None:
            return {"status": "error", "detail": "not_connected"}
        body = await _json_body(request)
        alarm_status = body.get("alarm_status", 1) if isinstance(body, dict) else 1
        details = body.get("details") if isinstance(body, dict) else None
        return await service.trigger_log_event(alarm_status=alarm_status, details=details)

    # -----------------------------------------------------------------
    # HTTP Message Logging / Redirect Probe
    # -----------------------------------------------------------------

    @router.get("/httpmsg", summary="Get the HTTP message logging state")
    async def get_http_messages() -> dict[str, Any]:
        """Return whether HTTP message logging is on, when it changed, and the last probe result."""
        service = service_getter()
        if service is None:
            return {"enabled": False}
        return service.get_http_msg()

    @router.post("/httpmsg", summary="Turn HTTP message logging on or off")
    async def set_http_messages(request: Request) -> dict[str, Any]:
        """Turn HTTP message logging on (``{"enabled": 1}``) or off (``{"enabled": 0}``).

        Turning it on also probes the server's HTTP-to-HTTPS redirect and
        returns the result under ``redirect_probe``.
        """
        service = service_getter()
        if service is None:
            return {"status": "error", "detail": "not_connected"}
        body = await request.json()
        enabled = int(body.get("enabled", 0)) if isinstance(body, dict) else 0
        return await service.set_http_msg(enabled)

    # -----------------------------------------------------------------
    # Certificates
    # -----------------------------------------------------------------

    @router.get("/certtype", summary="Get the client certificate type")
    async def get_cert_type() -> dict[str, Any]:
        """Return the client certificate type. The client always reports ``client``."""
        service = service_getter()
        if service is None:
            return {"cert_type": "client", "lfdi": None}
        return service.get_cert_type()

    @router.post("/certtype", summary="Switch the client certificate")
    async def set_cert_type(request: Request) -> dict[str, Any]:
        """Switch the client to another certificate and key, and start a new TLS session.

        Used by the CSIP conformance test COMM-004. JSON body: ``cert_path`` and
        ``key_path``, file paths on the client host. With either missing,
        nothing changes and the answer is an error.
        """
        service = service_getter()
        if service is None:
            return {"status": "error", "detail": "not_connected"}
        body = await _json_body(request)
        cert_path = body.get("cert_path", "") if isinstance(body, dict) else ""
        key_path = body.get("key_path", "") if isinstance(body, dict) else ""
        if not cert_path or not key_path:
            return {"status": "error", "detail": "cert_path and key_path are required"}
        return await service.set_cert_type(cert_path, key_path)

    # -----------------------------------------------------------------
    # Diagnostics
    # -----------------------------------------------------------------

    @router.get("/diagnostics/messages", summary="List diagnostic messages")
    async def get_diagnostic_messages(request: Request) -> dict[str, Any]:
        """Return the diagnostic messages, grouped as ``errors``, ``warnings`` and ``info``."""
        from py20305.diagnostics import DiagnosticsStore

        store: DiagnosticsStore | None = getattr(request.app.state, "diagnostics", None)
        if store is None:
            return {"errors": [], "warnings": [], "info": []}
        return store.snapshot()

    @router.delete("/diagnostics/messages", summary="Clear all diagnostic messages")
    async def clear_diagnostic_messages(request: Request) -> dict[str, Any]:
        """Clear every diagnostic message."""
        from py20305.diagnostics import DiagnosticsStore

        store: DiagnosticsStore | None = getattr(request.app.state, "diagnostics", None)
        if store is not None:
            store.clear()
        return {"status": "ok"}

    @router.delete("/diagnostics/messages/{entry_id}", summary="Dismiss one diagnostic message")
    async def dismiss_diagnostic_message(request: Request, entry_id: str) -> dict[str, Any]:
        """Dismiss one diagnostic message.

        ``entry_id`` is the message's ``id`` from ``GET /diagnostics/messages``.
        Returns 404 when no message has that id, for example because it was
        already dismissed.
        """
        from py20305.diagnostics import DiagnosticsStore

        store: DiagnosticsStore | None = getattr(request.app.state, "diagnostics", None)
        if store is None or not store.dismiss(entry_id):
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail="Unknown diagnostic id")
        return {"status": "dismissed", "id": entry_id}

    @router.get("/alarms", summary="List alarms")
    async def get_alarms() -> list[dict[str, Any]]:
        """Return the client's alarms. The client keeps no alarms, so the list is always empty."""
        return []

    @router.post("/alarms", summary="Post an alarm")
    async def post_alarm() -> dict[str, Any]:
        """Accept an alarm and return ``ok``. The client does not store or forward it."""
        return {"status": "ok"}

    # -----------------------------------------------------------------
    # System Operations
    # -----------------------------------------------------------------

    @router.post("/proxy/http-probe", summary="Probe the server's HTTP-to-HTTPS redirect")
    async def proxy_http_probe(request: Request) -> dict[str, Any]:
        """Send an HTTP GET to the configured server and follow its redirect over TLS.

        Used by the IEEE 2030.5 conformance error tests; it plays no part in
        normal operation. Optional JSON body: ``path`` (default ``/dcap``) and
        ``http_port`` (default 80). The request always goes to the configured
        server host.
        """
        service = service_getter()
        if service is None:
            return {"error": "not_connected"}
        try:
            body = await request.json() if await request.body() else {}
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        path = str(body.get("path") or "/dcap")
        try:
            http_port = int(body.get("http_port") or 80)
        except (TypeError, ValueError):
            http_port = 80
        return await service.http_probe(path=path, http_port=http_port)

    @router.get("/subscriptions", summary="List the client's subscriptions")
    async def get_subscriptions() -> dict[str, Any]:
        """Return the client's active subscriptions."""
        service = service_getter()
        if service is None:
            return {"subscriptions": []}
        return service.get_subscriptions()

    @router.get("/notifications", summary="List the received notifications")
    async def get_notifications() -> dict[str, Any]:
        """Return the notifications the client has received."""
        service = service_getter()
        if service is None:
            return {"notifications": []}
        return service.get_notifications()

    @router.post("/reconnect", summary="Retry the server connection now")
    async def reconnect(request: Request) -> dict[str, Any]:
        """Retry the connection to the IEEE 2030.5 server now.

        While the client cannot reach the server, it retries with exponential
        backoff. Call this after fixing the cause, for example the
        configuration, the CA certificate or the device's registration, to
        retry without waiting for the next attempt. ``triggered`` is false when
        the client is already connected, since there is nothing to retry.
        """
        logger.info("Manual reconnect requested via API")
        event = getattr(request.app.state, "reconnect_event", None)
        conn = getattr(request.app.state, "connection", None)
        # No-op once connected -- there is no backoff to shortcut, so report
        # that nothing was triggered rather than implying an action was taken.
        already_connected = conn is not None and conn.phase == "connected"
        triggered = event is not None and not already_connected
        if triggered:
            assert event is not None  # narrowed by `triggered`
            event.set()
        return {"status": "ok", "triggered": triggered}

    @router.post("/rediscover", summary="Rediscover the server's resources")
    async def rediscover() -> dict[str, Any]:
        """Walk the server's resources again from the DeviceCapability.

        Returns how many DERPrograms and EndDevices the client then knows.
        """
        logger.info("Rediscovery requested via API")
        service = service_getter()
        if service is None:
            return {"status": "error", "detail": "not_connected"}
        return await service.trigger_rediscovery()

    @router.post("/poll-now", summary="Poll the DER programs now")
    async def poll_now() -> dict[str, Any]:
        """Read every DER program's controls now, without waiting for the next poll.

        Returns how many programs were polled.
        """
        logger.info("Immediate poll requested via API")
        service = service_getter()
        if service is None:
            return {"status": "error", "detail": "not_connected"}
        return await service.poll_now()

    @router.post("/tls-reset", summary="Start a new TLS session")
    async def tls_reset() -> dict[str, Any]:
        """Close the current TLS session with the server. The next request opens a new one."""
        logger.info("TLS reset requested via API")
        service = service_getter()
        if service is None:
            return {"status": "error", "detail": "not_connected"}
        return await service.reset_tls_session()

    @router.post("/tls-ca", summary="Replace the trusted CA certificate")
    async def tls_ca(request: Request) -> dict[str, Any]:
        """Replace the CA certificates the client trusts, and start a new TLS session.

        JSON body: ``ca_cert``, the path of a PEM CA bundle on the client host.
        The call fails without it.
        """
        logger.info("TLS CA update requested via API")
        service = service_getter()
        if service is None:
            return {"status": "error", "detail": "not_connected"}
        body = await request.json()
        ca_cert = body.get("ca_cert")
        if not ca_cert:
            return {"status": "error", "detail": "ca_cert is required"}
        return await service.update_ca_trust(ca_cert)

    return router
