"""The public capture surface (docs/API.md section 3).

Route names are deliberately boring -- ``/r/``, and since ADR-0034 ``POST /r`` for the
page's report, ``GET /r?id=&js=0`` for the no-script marker and ``/r/h/{token}`` for the
honeypot -- because content blockers match URL substrings like ``track`` and ``collect``
and kill the request silently in the visitor's browser (B6, F2.AC11). A CI test enforces
it. Everything lives under ``/r``, so the link host needs no other route (ADR-0033); the
older ``/api/v1/s/{nonce}`` and ``/api/v1/hp/{token}`` stay for pages served before.

**``GET /r/{slug}`` never lets an exception reach a visitor** (F15.AC7). The capture
service already degrades rather than raising; the handler wraps that again, and the
last line of defence is a fixed string that cannot itself throw.
"""

from __future__ import annotations

import asyncio
from typing import Final

import structlog
from fastapi import APIRouter, Request, Response, status
from pydantic import ValidationError

from tracelet.auth.dependencies import Config, DbSession, client_address
from tracelet.capture import overload, pages, service
from tracelet.capture.schemas import MAX_ENRICHMENT_BYTES, EnrichmentPayload, HandoffPayload
from tracelet.config import Settings
from tracelet.db.engine import session_scope
from tracelet.errors import (
    FieldError,
    NonceInvalid,
    PayloadTooLarge,
    RateLimited,
    ValidationFailed,
)
from tracelet.lifecycle.models import RetentionPolicy
from tracelet.net import prefix_of
from tracelet.ratelimit import gcra

log = structlog.get_logger(__name__)

router = APIRouter(tags=["capture"])


def _facts(request: Request, settings: Settings) -> service.RequestFacts:
    headers = request.headers
    return service.RequestFacts(
        client=client_address(request, settings),
        user_agent=headers.get("user-agent"),
        ch_platform=headers.get("sec-ch-ua-platform"),
        ch_mobile=headers.get("sec-ch-ua-mobile"),
        raw_headers=tuple(
            (name.decode("latin-1"), value.decode("latin-1")) for name, value in headers.raw
        ),
        query=dict(request.query_params),
        referer=headers.get("referer"),
        cf_ray=headers.get("cf-ray"),
        cf_ipcountry=headers.get("cf-ipcountry"),
        # Set by Caddy from its own view of the connection, overwriting anything the
        # client sent -- the application only ever sees HTTP/1.1 from Caddy.
        http_version=headers.get("x-tracelet-proto"),
        tls_version=headers.get("x-tracelet-tls"),
        trace_id=getattr(request.state, "trace_id", None),
    )


@router.get(
    "/r/{slug}",
    include_in_schema=False,
    summary="Capture a visit and continue to the link's destination",
)
async def capture(slug: str, request: Request, settings: Config) -> Response:
    """F2.AC1: 200 text/html, never a 3xx -- except when rate-limited (F11.AC3) or answered
    from memory (ADR-0028), both of which send the visitor on at once."""
    return await _capture(slug, request, settings)


# Both spellings, registered explicitly: relying on slash redirection would answer the
# bare path with a 3xx, which F2.AC1 rules out.
@router.get("/r", include_in_schema=False, summary="Capture through the default link")
@router.get("/r/", include_in_schema=False, summary="Capture through the default link")
async def capture_default(request: Request, settings: Config) -> Response:
    """F1.AC3 as amended: the bare capture path goes through the default link -- unless it
    carries ``id`` and ``js``, which only the capture page's no-script marker does."""
    params = request.query_params
    if "id" in params and "js" in params:
        return await _marker(params["id"], request, settings)
    return await _capture(None, request, settings)


async def _marker(token: str, request: Request, settings: Settings) -> Response:
    """ADR-0034: ``<noscript><img src="/r?id=<token>&js=0">``. The same 1x1 GIF whatever
    happened -- a probe learns nothing -- and never a capture or a redirect."""
    try:
        if len(token) <= 128:
            ip = client_address(request, settings).ip
            async with session_scope() as db:
                decision = await gcra.check(
                    db, key=prefix_of(ip) or "unknown", limit=service.HONEYPOT_PER_PREFIX
                )
                if decision.allowed:
                    await service.mark_script_blocked(db, settings, token=token, client_ip=ip)
    except Exception as exc:
        # Deliberately broad, as the honeypot: a marker that answered differently on
        # failure would tell a probe something, and it is never worth a 500.
        log.error("script_marker_failed", error_type=type(exc).__name__, exc_info=exc)
    return pages.marker_image()


# Captures still recording behind their deadline (ADR-0028). Held so the event loop does
# not garbage-collect a running task; each removes itself when it completes.
_behind: set[asyncio.Task[service.CaptureResult]] = set()

# Past the deadline, a slug the cache cannot answer waits for its capture this long in
# all: inside Caddy's 3 s for /r (ADR-0029), after which Caddy serves the link's prepared
# page itself, so waiting longer would only be wasted.
LAST_WAIT_S: Final = 2.5


async def _within_deadline(
    settings: Settings, slug: str | None, facts: service.RequestFacts
) -> service.CaptureResult:
    """Run the capture; past the deadline, answer from memory and let it finish behind.

    The capture is never cancelled: cancelling it would abandon the visit mid-transaction.
    """
    overload.started()
    task = asyncio.create_task(service.capture(settings, slug, facts))
    task.add_done_callback(overload.finished)
    deadline = settings.capture_deadline_ms / 1000
    done, _ = await asyncio.wait({task}, timeout=deadline)
    if task in done:
        return task.result()
    answer = service.from_memory(slug, facts, record=False)
    if answer.outcome is not service.Outcome.FROM_MEMORY:
        # The cache cannot say (a link newer than its last load, or a slug that does
        # not exist): the database decides, within what is left before Caddy's 3 s.
        done, _ = await asyncio.wait({task}, timeout=max(0.0, LAST_WAIT_S - deadline))
        if task in done:
            return task.result()
    _behind.add(task)
    task.add_done_callback(_behind.discard)
    log.info("capture_deadline_passed", deadline_ms=settings.capture_deadline_ms)
    return answer


async def _capture(slug: str | None, request: Request, settings: Settings) -> Response:
    destination: str | None = None
    try:
        facts = _facts(request, settings)
        result = None
        if overload.evaluate(settings):
            # ADR-0028: no database, no await -- the redirect needs only memory.
            result = service.from_memory(slug, facts, record=True)
            if result.outcome is service.Outcome.UNAVAILABLE:
                # The cache cannot say (a newer link, a worker just started, or a slug
                # that does not exist): the database, bounded, decides -- a cache miss
                # must never 404 a live link.
                result = None
        if result is None:
            result = await _within_deadline(settings, slug, facts)
        destination = result.link.destination_url if result.link else None

        if result.outcome is service.Outcome.CAPTURED and result.link is not None:
            return pages.capture_page(
                destination=result.link.destination_url,
                interstitial_ms=result.link.interstitial_ms,
                ask_location=result.link.ask_location,
                nonce=result.nonce,
                webview_host=result.webview_host,
                os_family=result.os_family,
            )
        if (
            result.outcome in (service.Outcome.RATE_LIMITED, service.Outcome.FROM_MEMORY)
            and result.link is not None
        ):
            return pages.redirect(result.link.destination_url)
        if result.outcome is service.Outcome.FALLBACK and result.link is not None:
            # Not recorded, but the visitor still gets where they were going.
            return pages.capture_page(
                destination=result.link.destination_url,
                interstitial_ms=result.link.interstitial_ms,
                nonce=None,
                webview_host=None,
                os_family=None,
                enrich=False,
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        if result.outcome is service.Outcome.UNAVAILABLE:
            return pages.render("unavailable.html", status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return pages.render("not_found.html", status=status.HTTP_404_NOT_FOUND)
    except Exception as exc:
        # Deliberately broad: rendering failed after capture decided what to do. The
        # visitor is still sent on if the destination is known (F15.AC7).
        log.error("capture_render_failed", error_type=type(exc).__name__, exc_info=exc)
        return pages.last_resort(destination)


async def _receive(
    request: Request, db: DbSession, settings: Settings, *, path_token: str | None
) -> Response:
    """One page report: ``POST /r`` (token in the body) or the older path form."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_ENRICHMENT_BYTES:
        raise PayloadTooLarge("Enrichment payload is too large.")
    body = await request.body()
    if len(body) > MAX_ENRICHMENT_BYTES:
        raise PayloadTooLarge("Enrichment payload is too large.")

    payload: EnrichmentPayload
    try:
        if path_token is None:
            handoff = HandoffPayload.model_validate_json(body or b"{}")
            token, payload = handoff.token, handoff
        else:
            token, payload = path_token, EnrichmentPayload.model_validate_json(body or b"{}")
    except ValidationError as exc:
        raise ValidationFailed(
            "Enrichment payload is invalid.",
            errors=[
                FieldError(
                    field=".".join(str(part) for part in err["loc"]) or "body",
                    code=str(err["type"]).upper(),
                    message=str(err["msg"]),
                )
                for err in exc.errors()[:20]
            ],
        ) from exc

    ip = client_address(request, settings).ip
    decision = await gcra.check(db, key=prefix_of(ip) or "unknown", limit=service.ENRICH_PER_PREFIX)
    if not decision.allowed:
        raise RateLimited("Too many requests.", retry_after=decision.retry_after_seconds)

    try:
        await service.enrich(
            db,
            settings,
            token=token,
            client_ip=ip,
            payload=payload,
            # The Client Hints the capture response asked for arrive on this request.
            followup_headers=dict(request.headers),
        )
    except service.EnrichmentRejected as exc:
        # One response for every reason. The reason goes to the log: telling a caller
        # *why* a nonce failed tells them which part to change.
        log.info("enrichment_rejected", reason=exc.reason)
        raise NonceInvalid("This enrichment request is no longer valid.") from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


_RECEIVE_DESCRIPTION = (
    "Additive and always allowed to fail -- nothing a visitor sees depends on it "
    "(ADR-0004). Authorised by a single-use token bound to the visit and the IP "
    "prefix, valid for 60 seconds. Every field is optional and every field is a "
    "claim: the payload is attacker-controlled by construction."
)


@router.post(
    "/r",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="The capture page's report for one visit",
    description=_RECEIVE_DESCRIPTION
    + " The page awaits this answer, at most 400 ms, before it leaves (ADR-0034); the "
    "token travels in the body as `token`.",
    responses={410: {"description": "Token expired, consumed, or from another network"}},
)
async def handoff(request: Request, db: DbSession, settings: Config) -> Response:
    return await _receive(request, db, settings, path_token=None)


@router.post(
    "/api/v1/s/{nonce}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Client enrichment for one visit (pages served before ADR-0034)",
    description=_RECEIVE_DESCRIPTION,
    responses={410: {"description": "Nonce expired, consumed, or from another network"}},
)
async def enrich(nonce: str, request: Request, db: DbSession, settings: Config) -> Response:
    return await _receive(request, db, settings, path_token=nonce)


@router.get("/r/h/{token}", include_in_schema=False)
@router.get("/api/v1/hp/{token}", include_in_schema=False)
async def honeypot(token: str, request: Request, db: DbSession, settings: Config) -> Response:
    """F5.AC6. Always ``204``, whatever happened, so a probe learns nothing. ``/r/h/`` since
    ADR-0034, so the link host serves it; the older path for pages served before."""
    try:
        ip = client_address(request, settings).ip
        decision = await gcra.check(
            db, key=prefix_of(ip) or "unknown", limit=service.HONEYPOT_PER_PREFIX
        )
        if decision.allowed:
            await service.trip_honeypot(db, settings, token=token, client_ip=ip)
    except Exception as exc:
        # Deliberately broad: a honeypot that answered differently on failure would
        # tell a probe something.
        log.error("honeypot_failed", error_type=type(exc).__name__, exc_info=exc)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _retention_days(settings: Settings) -> tuple[int, int]:
    """(visit days, IP days) as the dashboard set them -- the retention_policy row the purges
    obey -- not the environment's first-boot seed (F2.AC13, ERRORS E105). Read only: a public
    page must not write. Falls back to the seed if the database cannot answer."""
    try:
        async with session_scope() as db:
            row = await db.get(RetentionPolicy, 1)
        if row is not None:
            return row.visit_days, row.ip_days
    except Exception as exc:  # noqa: BLE001 - the notice must render whatever happens
        log.warning("privacy_policy_unavailable", error_type=type(exc).__name__)
    return settings.retention_visit_days, settings.retention_ip_days


@router.get("/privacy", include_in_schema=False)
async def privacy(settings: Config) -> Response:
    """F2.AC13. Public, and rendered from live configuration."""
    visit_days, ip_days = await _retention_days(settings)
    return pages.render(
        "privacy.html",
        ip_days=ip_days,
        visit_days=visit_days,
        external_geo_enabled=settings.external_geo_enabled,
    )
