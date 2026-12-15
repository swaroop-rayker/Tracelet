"""Visits (docs/API.md section 7).

M2 serves what M2 captures. The response shapes are the documented ones in full, so
the TypeScript client and the dashboard are built against the final contract; fields
filled by later milestones -- location (M3), classification scores and identity (M4),
geofence (M6) -- are present and ``null`` until then, never absent and never zero
(F3.AC5).

**No endpoint here returns a plaintext IP except ``/ip``**, which is ``owner``-only,
rate-limited, and writes an audit row before it answers (F12.AC4).
"""

from __future__ import annotations

import base64
import binascii
import csv
import datetime as dt
import enum
import io
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Annotated, Any, Final

import structlog
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ColumnElement, Select, and_, case, null, or_, select
from sqlalchemy.orm import aliased

from tracelet.accuracy.schemas import LabelOut, label_for_visit
from tracelet.analytics.filters import AUTOMATED, VisitFilter, visit_clauses, visit_filter
from tracelet.analytics.filters import vpn_person as vpn_person_clause
from tracelet.audit import log as audit
from tracelet.auth.dependencies import (
    Config,
    CurrentPrincipal,
    DbSession,
    OwnerPrincipal,
    client_ip,
)
from tracelet.capture.models import Classification, GeofenceState, Link, Visit, VisitStage
from tracelet.capture.service import DECRYPT_PER_ADMIN
from tracelet.crypto.envelope import DecryptionError, Envelope, open_str
from tracelet.db.engine import session_scope
from tracelet.errors import InternalError, IpPurged, NotFound, RateLimited, ValidationFailed
from tracelet.inference.models import VisitCandidate
from tracelet.lifecycle import retention
from tracelet.net import prefix_of
from tracelet.ratelimit import gcra

log = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1/visits", tags=["visits"])

MAX_PAGE = 200


# ---------------------------------------------------------------------------
# Response shapes
# ---------------------------------------------------------------------------


class LinkRef(BaseModel):
    id: str
    slug: str
    label: str


class LocationBlock(BaseModel):
    strict: dict[str, str | None]
    advisory: dict[str, str | None]
    confidence: dict[str, float | None]
    abstain_reason: dict[str, Any]
    primary_source: str | None
    has_gps: bool


class NetworkBlock(BaseModel):
    asn: int | None
    asn_org: str | None
    asn_type: str
    connection_class: str
    ip_prefix: str | None
    is_datacenter: bool | None
    is_vpn_suspected: bool | None
    is_proxy_suspected: bool | None
    cf_colo: str | None
    cf_country: str | None


class DeviceBlock(BaseModel):
    # `class` is the documented wire name (docs/API.md section 7) and a Python
    # keyword, hence the alias.
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    class_: str = Field(alias="class")
    os: str | None
    browser: str | None
    is_inapp_webview: bool
    webview_host: str | None
    # ADR-0034: the client's own value where it reported one, else the request's hint;
    # each `*_source` says which ("client", or the hint's source such as "ua.instagram",
    # "ua.model_table", "cf-timezone", "accept-language"). Never a guess (F3.AC5).
    screen: str | None
    screen_source: str | None
    dpr: float | None
    dpr_source: str | None
    model: str | None
    model_source: str | None
    timezone: str | None
    timezone_source: str | None
    languages: list[str] | None
    languages_source: str | None
    cpu_cores: int | None
    device_memory_gb: float | None
    gpu_renderer: str | None


class GeofenceBlock(BaseModel):
    # null: no active geofence applied to the visit (ADR-0020 decision 5).
    state: GeofenceState | None
    matched: list[str]


class AutomationBlock(BaseModel):
    """What makes an automated visit automated (ADR-0037), for the Automated traffic
    section: an AI agent or crawler by name, a hosting network or Tor by its operator, or
    the heaviest rule behind a bot, spam or spoofed verdict."""

    kind: str
    name: str | None


class VisitSummary(BaseModel):
    id: str
    occurred_at: dt.datetime
    link: LinkRef
    stage: VisitStage
    classification: Classification
    # NULL until the inference job has located and classified the visit: the dashboard
    # shows "Processing…" meanwhile rather than "Location unknown" (M9).
    inferred_at: dt.datetime | None
    bot_score: int | None
    spoof_score: int | None
    location: LocationBlock
    network: NetworkBlock
    device: DeviceBlock
    geofence: GeofenceBlock
    visitor_id: str | None
    is_returning: bool | None
    # ADR-0034: how the visit was enriched -- client_js, server_fallback, js_blocked --
    # or null while pending and on rate-limited rows.
    capture_mode: str | None
    # ADR-0037: a datacenter visit whose device was seen as a person elsewhere; listed with
    # people, still classified (and never notified) as it is.
    vpn_person: bool
    automation: AutomationBlock | None


class VisitPage(BaseModel):
    items: list[VisitSummary]
    next_cursor: str | None


class CandidateOut(BaseModel):
    """One row of the derivation trail (F4.AC11, DATA_MODEL section 5.4)."""

    source: str
    level: str
    country_code: str | None
    admin1: str | None
    admin2: str | None
    city: str | None
    lat: float | None
    lng: float | None
    raw_confidence: float
    weight: float
    effective_weight: float
    accepted: bool
    suppressed_reason: str | None
    evidence: dict[str, Any]
    latency_ms: int


class VisitDetail(VisitSummary):
    finalized_at: dt.datetime | None
    trace_id: str | None
    classifier_version: str | None
    inference_version: str | None
    consent_state: str
    signals: list[dict[str, Any]]
    candidates: list[CandidateOut]
    client: dict[str, Any]
    # ADR-0034: what the request itself said about the device, each value with its source.
    fallback: dict[str, Any] | None
    request: dict[str, Any]
    referer: str | None
    utm: dict[str, str] | None
    honeypot_tripped: bool
    # The owner's truth for this visit, when labelled (M8, F4.AC15); it never changes the
    # inference above.
    ground_truth_label: LabelOut | None = None


class DecryptedIp(BaseModel):
    ip: str
    decrypted_at: dt.datetime


class ExportRetention(BaseModel):
    """When what this export describes is deleted, under the policy in force now."""

    visit_deleted_after: dt.datetime
    encrypted_address_deleted_after: dt.datetime | None
    policy_visit_days: int
    policy_ip_days: int


class VisitExport(BaseModel):
    """Everything stored about one visit, for the person it describes (F12.AC14)."""

    exported_at: dt.datetime
    visit: VisitDetail
    retention: ExportRetention
    # Stored about this visit but deliberately not in the file, each with why.
    withheld: list[str]


WITHHELD: Final = (
    "The full network address. It is stored only encrypted (AES-256-GCM) until the date in "
    "retention.encrypted_address_deleted_after, and reading it takes an audited request by "
    "the owner. The network block it belongs to is in visit.network.ip_prefix.",
    "A keyed one-way hash of the address (ip_hmac), kept for rate limiting and repeat "
    "detection. It cannot be turned back into the address.",
)


# ---------------------------------------------------------------------------
# Mapping
# ---------------------------------------------------------------------------


def _f(value: Decimal | None) -> float | None:
    return float(value) if value is not None else None


def _join(*parts: str | None) -> str | None:
    present = [part for part in parts if part]
    return " ".join(present) if present else None


def _effective_device(visit: Visit) -> dict[str, Any]:
    """The client's own values where it reported them, else the request's hints, each with
    where it came from (ADR-0034, decision 6). A hint never fills a client column; it is
    only shown, labelled, beside the gap."""
    found: dict[str, Any] = visit.server_hints or {}
    sources: dict[str, Any] = found.get("sources") or {}
    out: dict[str, Any] = dict.fromkeys(
        (
            "screen",
            "screen_source",
            "dpr",
            "dpr_source",
            "model",
            "model_source",
            "timezone",
            "timezone_source",
            "languages",
            "languages_source",
        )
    )

    hinted_screen: dict[str, Any] = found.get("screen") or {}
    if visit.screen_w and visit.screen_h:
        out["screen"], out["screen_source"] = f"{visit.screen_w}x{visit.screen_h}", "client"
    elif hinted_screen.get("w") and hinted_screen.get("h"):
        out["screen"] = f"{hinted_screen['w']}x{hinted_screen['h']}"
        out["screen_source"] = sources.get("screen")
    if visit.dpr is not None:
        out["dpr"], out["dpr_source"] = float(visit.dpr), "client"
    elif isinstance(hinted_screen.get("dpr"), int | float):
        out["dpr"], out["dpr_source"] = float(hinted_screen["dpr"]), sources.get("screen")

    device: dict[str, Any] = found.get("device") or {}
    followup: dict[str, Any] = found.get("ch_followup") or {}
    if device.get("model"):
        name, model = device.get("name"), device["model"]
        out["model"] = f"{name} ({model})" if name else model
        out["model_source"] = sources.get("device")
    elif followup.get("model"):
        out["model"], out["model_source"] = followup["model"], "client-hints"

    if visit.tz_iana:
        out["timezone"], out["timezone_source"] = visit.tz_iana, "client"
    elif found.get("timezone"):
        out["timezone"], out["timezone_source"] = found["timezone"], sources.get("timezone")

    if visit.languages:
        out["languages"], out["languages_source"] = list(visit.languages), "client"
    elif found.get("languages"):
        out["languages"] = list(found["languages"])
        out["languages_source"] = sources.get("languages")
    return out


_SCORED_CATEGORIES: Final = frozenset({"bot", "spam", "spoof"})


def _automation(visit: Visit) -> AutomationBlock | None:
    """ADR-0037: the reason an automated visit is automated, from what is already stored."""
    cls = visit.classification
    if cls not in AUTOMATED:
        return None
    signals = list(visit.signals or [])
    if cls is Classification.CRAWLER:
        for signal in signals:
            if signal.get("rule_id") == "ua.link_preview_fetcher":
                detail = signal.get("detail") or {}
                kind = "ai_agent" if detail.get("kind") == "ai_agent" else "crawler"
                fetcher = detail.get("fetcher")
                return AutomationBlock(kind=kind, name=str(fetcher) if fetcher else None)
        return AutomationBlock(kind="crawler", name=None)
    if cls is Classification.DATACENTER:
        return AutomationBlock(kind="tor" if visit.is_tor else "hosting", name=visit.asn_org)
    scored = [
        s
        for s in signals
        if s.get("category") in _SCORED_CATEGORIES and isinstance(s.get("weight"), int)
    ]
    top = max(scored, key=lambda s: int(s["weight"]), default=None)
    return AutomationBlock(kind=cls.value, name=str(top["rule_id"]) if top else None)


def summarize(
    visit: Visit, link: Link, *, is_returning: bool | None, vpn_person: bool = False
) -> VisitSummary:
    return VisitSummary(
        id=str(visit.id),
        occurred_at=visit.occurred_at,
        link=LinkRef(id=str(link.id), slug=link.slug, label=link.label),
        stage=visit.stage,
        classification=visit.classification,
        inferred_at=visit.inferred_at,
        bot_score=visit.bot_score,
        spoof_score=visit.spoof_score,
        location=LocationBlock(
            strict={
                "country_code": visit.strict_country_code,
                "admin1": visit.strict_admin1,
                "admin2": visit.strict_admin2,
                "city": visit.strict_city,
            },
            advisory={
                "country_code": visit.advisory_country_code,
                "admin1": visit.advisory_admin1,
                "admin2": visit.advisory_admin2,
                "city": visit.advisory_city,
            },
            confidence={
                "country": _f(visit.confidence_country),
                "admin1": _f(visit.confidence_admin1),
                "admin2": _f(visit.confidence_admin2),
                "city": _f(visit.confidence_city),
            },
            abstain_reason=dict(visit.abstain_reason),
            primary_source=visit.geo_source_primary.value if visit.geo_source_primary else None,
            has_gps=visit.gps_lat is not None,
        ),
        network=NetworkBlock(
            asn=visit.asn,
            asn_org=visit.asn_org,
            asn_type=visit.asn_type.value,
            connection_class=visit.connection_class.value,
            # The prefix is the durable network identity, not an address (RW-3).
            ip_prefix=str(visit.ip_prefix) if visit.ip_prefix is not None else None,
            is_datacenter=visit.is_datacenter,
            is_vpn_suspected=visit.is_vpn_suspected,
            is_proxy_suspected=visit.is_proxy_suspected,
            cf_colo=visit.cf_colo,
            cf_country=visit.cf_country,
        ),
        device=DeviceBlock(
            class_=visit.device_class.value,
            os=_join(visit.os_family, visit.os_version),
            browser=_join(visit.ua_family, visit.ua_version),
            is_inapp_webview=visit.is_inapp_webview,
            webview_host=visit.webview_host,
            cpu_cores=visit.cpu_cores,
            device_memory_gb=_f(visit.device_memory_gb),
            gpu_renderer=visit.gpu_renderer,
            **_effective_device(visit),
        ),
        geofence=GeofenceBlock(
            state=visit.geofence_state,
            matched=[str(g) for g in visit.matched_geofence_ids],
        ),
        visitor_id=visit.visitor_id.hex() if visit.visitor_id else None,
        # Null without a visitor_id (a server_only visit, F3.AC5) -- unknown, not "new".
        is_returning=is_returning if visit.visitor_id else None,
        capture_mode=visit.capture_mode.value if visit.capture_mode else None,
        vpn_person=vpn_person,
        automation=_automation(visit),
    )


def is_returning_column() -> ColumnElement[bool | None]:
    """Whether the same visitor has an earlier visit, on any link.

    A correlated EXISTS on the ``(visitor_id, occurred_at)`` index, so it costs one
    index probe per row of a page rather than a scan.
    """
    earlier = aliased(Visit)
    seen_before = (
        select(earlier.id)
        .where(earlier.visitor_id == Visit.visitor_id, earlier.occurred_at < Visit.occurred_at)
        .exists()
    )
    return case((Visit.visitor_id.is_(None), null()), else_=seen_before).label("is_returning")


def _hex(value: bytes | None) -> str | None:
    return value.hex() if value else None


def _candidate(c: VisitCandidate) -> CandidateOut:
    return CandidateOut(
        source=c.source.value,
        level=c.level.value,
        country_code=c.country_code,
        admin1=c.admin1,
        admin2=c.admin2,
        city=c.city,
        lat=_f(c.lat),
        lng=_f(c.lng),
        raw_confidence=float(c.raw_confidence),
        weight=float(c.weight),
        effective_weight=float(c.effective_weight),
        accepted=c.accepted,
        suppressed_reason=c.suppressed_reason,
        evidence=dict(c.evidence),
        latency_ms=c.latency_ms,
    )


def _detail(
    visit: Visit,
    link: Link,
    candidates: list[VisitCandidate],
    *,
    is_returning: bool | None,
    vpn_person: bool = False,
) -> VisitDetail:
    base = summarize(visit, link, is_returning=is_returning, vpn_person=vpn_person).model_dump()
    return VisitDetail(
        **base,
        finalized_at=visit.finalized_at,
        trace_id=visit.trace_id,
        classifier_version=visit.classifier_version,
        inference_version=visit.inference_version,
        consent_state=visit.consent_state.value,
        signals=list(visit.signals),
        candidates=[_candidate(c) for c in candidates],
        client={
            "screen_w": visit.screen_w,
            "screen_h": visit.screen_h,
            "viewport_w": visit.viewport_w,
            "viewport_h": visit.viewport_h,
            "dpr": _f(visit.dpr),
            "color_depth": visit.color_depth,
            "touch_points": visit.touch_points,
            "cpu_cores": visit.cpu_cores,
            "device_memory_gb": _f(visit.device_memory_gb),
            "gpu_vendor": visit.gpu_vendor,
            "gpu_renderer": visit.gpu_renderer,
            "languages": visit.languages,
            "tz_iana": visit.tz_iana,
            "tz_offset_min": visit.tz_offset_min,
            "canvas_hash": _hex(visit.canvas_hash),
            "audio_hash": _hex(visit.audio_hash),
            "font_hash": _hex(visit.font_hash),
            "webgl_hash": _hex(visit.webgl_hash),
            # M4: the headless probes as reported -- evidence behind client.* rules (F5.AC2).
            "probes": dict(visit.client_probes) if visit.client_probes is not None else None,
            "gps": {
                "lat": _f(visit.gps_lat),
                "lng": _f(visit.gps_lng),
                "accuracy_m": _f(visit.gps_accuracy_m),
            }
            if visit.gps_lat is not None
            else None,
        },
        fallback=dict(visit.server_hints) if visit.server_hints is not None else None,
        request={
            "user_agent": visit.user_agent,
            "http_version": visit.http_version,
            "tls_version": visit.tls_version,
            # Sanitised at capture: no address-bearing or credential header survives
            # to be stored (capture/signals.py).
            "headers": visit.request_headers,
        },
        referer=visit.referer,
        utm=visit.utm,
        honeypot_tripped=visit.honeypot_tripped,
    )


# ---------------------------------------------------------------------------
# Cursor: keyset over (occurred_at, id)
# ---------------------------------------------------------------------------


class Sort(enum.StrEnum):
    NEWEST = "newest"
    OLDEST = "oldest"


def _encode_cursor(visit: Visit) -> str:
    raw = f"{visit.occurred_at.isoformat()}|{visit.id}".encode()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str) -> tuple[dt.datetime, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        stamp, _, ident = raw.partition("|")
        return dt.datetime.fromisoformat(stamp), uuid.UUID(ident)
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        msg = "The cursor is not valid."
        raise ValidationFailed(msg) from exc


def _filtered(f: VisitFilter, sort: Sort) -> Select[tuple[Visit, Link, bool | None, bool]]:
    """Visits matching ``f``, in ``sort`` order, with their link and returning flag."""
    stmt = (
        select(Visit, Link, is_returning_column(), vpn_person_clause().label("vpn_person"))
        .join(Link, Link.id == Visit.link_id)
        .where(*visit_clauses(f))
    )
    if f.from_ is not None:
        stmt = stmt.where(Visit.occurred_at >= f.from_)
    if f.to is not None:
        stmt = stmt.where(Visit.occurred_at < f.to)
    if sort is Sort.NEWEST:
        return stmt.order_by(Visit.occurred_at.desc(), Visit.id.desc())
    return stmt.order_by(Visit.occurred_at, Visit.id)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

Filter = Annotated[VisitFilter, Depends(visit_filter)]


@router.get(
    "",
    response_model=VisitPage,
    summary="List visits",
    description=(
        "Every F9.AC13 filter, composable. Automated traffic -- crawlers, bots and the "
        "rest -- is excluded unless include_automated is set, so the default view is "
        "people; the exclusion is a flag rather than hidden so that what is being left out "
        "stays visible. `audience=people` or `audience=automated` (ADR-0037) replaces that "
        "flag with the Visits page's two sections: people include a datacenter visit whose "
        "device was classified human on another visit (`vpn_person`), and automated traffic "
        "excludes it. Location filters match the best-guess (advisory) fields (ADR-0018). "
        "`search` matches link slug and label, ISP, city, browser, OS and webview host."
    ),
)
async def list_visits(
    principal: CurrentPrincipal,
    db: DbSession,
    f: Filter,
    sort: Annotated[Sort, Query()] = Sort.NEWEST,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 50,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
) -> VisitPage:
    del principal
    stmt = _filtered(f, sort)
    if cursor is not None:
        at, ident = _decode_cursor(cursor)
        if sort is Sort.NEWEST:
            after = or_(Visit.occurred_at < at, and_(Visit.occurred_at == at, Visit.id < ident))
        else:
            after = or_(Visit.occurred_at > at, and_(Visit.occurred_at == at, Visit.id > ident))
        stmt = stmt.where(after)

    rows = (await db.execute(stmt.limit(limit + 1))).tuples().all()
    page = rows[:limit]
    return VisitPage(
        items=[
            summarize(visit, link, is_returning=returning, vpn_person=linked)
            for visit, link, returning, linked in page
        ],
        next_cursor=_encode_cursor(page[-1][0]) if len(rows) > limit and page else None,
    )


# ---------------------------------------------------------------------------
# Export (F9.AC15)
# ---------------------------------------------------------------------------


class ExportFormat(enum.StrEnum):
    CSV = "csv"
    NDJSON = "ndjson"


EXPORT_COLUMNS: tuple[str, ...] = (
    "id",
    "occurred_at",
    "link_slug",
    "stage",
    "classification",
    "bot_score",
    "spoof_score",
    "strict_country_code",
    "strict_admin1",
    "strict_admin2",
    "strict_city",
    "advisory_country_code",
    "advisory_admin1",
    "advisory_admin2",
    "advisory_city",
    "confidence_country",
    "confidence_admin1",
    "confidence_admin2",
    "confidence_city",
    "primary_source",
    "has_gps",
    "asn",
    "asn_org",
    "asn_type",
    "connection_class",
    "ip_prefix",
    "is_datacenter",
    "is_vpn_suspected",
    "is_proxy_suspected",
    "device_class",
    "os",
    "browser",
    "is_inapp_webview",
    "webview_host",
    "screen",
    "visitor_id",
    "is_returning",
    "geofence_state",
    # ADR-0034, ADR-0037: appended, so a spreadsheet built on the first 38 still lines up.
    "screen_source",
    "device_model",
    "capture_mode",
    "vpn_person",
)

# A cell beginning with one of these is a formula to a spreadsheet. User agents and
# ISP names are attacker-controlled text, so a crafted UA would otherwise execute when
# the owner opens the export (CSV injection).
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_cell(value: object) -> str:
    if value is None:
        return ""
    text_value = str(value).lower() if isinstance(value, bool) else str(value)
    if text_value.startswith(_FORMULA_PREFIXES):
        return "'" + text_value
    return text_value


def _flat(item: VisitSummary) -> list[object]:
    loc = item.location
    net = item.network
    dev = item.device
    return [
        item.id,
        item.occurred_at.isoformat(),
        item.link.slug,
        item.stage.value,
        item.classification.value,
        item.bot_score,
        item.spoof_score,
        loc.strict["country_code"],
        loc.strict["admin1"],
        loc.strict["admin2"],
        loc.strict["city"],
        loc.advisory["country_code"],
        loc.advisory["admin1"],
        loc.advisory["admin2"],
        loc.advisory["city"],
        loc.confidence["country"],
        loc.confidence["admin1"],
        loc.confidence["admin2"],
        loc.confidence["city"],
        loc.primary_source,
        loc.has_gps,
        net.asn,
        net.asn_org,
        net.asn_type,
        net.connection_class,
        net.ip_prefix,
        net.is_datacenter,
        net.is_vpn_suspected,
        net.is_proxy_suspected,
        dev.class_,
        dev.os,
        dev.browser,
        dev.is_inapp_webview,
        dev.webview_host,
        dev.screen,
        item.visitor_id,
        item.is_returning,
        item.geofence.state,
        dev.screen_source,
        dev.model,
        item.capture_mode,
        item.vpn_person,
    ]


def _csv_line(cells: list[object]) -> str:
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\n").writerow([_csv_cell(c) for c in cells])
    return buffer.getvalue()


async def _export_lines(f: VisitFilter, sort: Sort, fmt: ExportFormat) -> AsyncIterator[str]:
    """Rows as they are read, never the whole result in memory (1 GB box, F9.AC15).

    Runs after the response has started, so it opens its own session: the request's
    session was committed and closed when the handler returned (ARCHITECTURE 5.8). A
    failure part-way cannot change a status already sent; it ends the stream short
    and is logged.
    """
    if fmt is ExportFormat.CSV:
        yield _csv_line(list(EXPORT_COLUMNS))
    try:
        async with session_scope() as db:
            result = await db.stream(_filtered(f, sort).execution_options(yield_per=500))
            async for visit, link, returning, linked in result.tuples():
                item = summarize(visit, link, is_returning=returning, vpn_person=linked)
                if fmt is ExportFormat.CSV:
                    yield _csv_line(_flat(item))
                else:
                    yield item.model_dump_json(by_alias=True) + "\n"
    except Exception as exc:
        log.error("export_failed", error_type=type(exc).__name__, exc_info=exc)
        raise


@router.get(
    "/export",
    summary="Export visits as CSV or NDJSON, streamed (F9.AC15)",
    description=(
        "Honours every filter the list takes. Streamed row by row rather than buffered. "
        "**No plaintext IP**: the network prefix is the only address-derived column, as in "
        "the list. CSV cells that a spreadsheet would read as a formula are prefixed with "
        "an apostrophe."
    ),
    response_class=StreamingResponse,
    responses={200: {"content": {"text/csv": {}, "application/x-ndjson": {}}}},
)
async def export_visits(
    principal: CurrentPrincipal,
    f: Filter,
    format_: Annotated[ExportFormat, Query(alias="format")] = ExportFormat.CSV,
    sort: Annotated[Sort, Query()] = Sort.NEWEST,
) -> StreamingResponse:
    del principal
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    media = "text/csv; charset=utf-8" if format_ is ExportFormat.CSV else "application/x-ndjson"
    filename = f"tracelet-visits-{stamp}.{format_.value}"
    return StreamingResponse(
        _export_lines(f, sort, format_),
        media_type=media,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


async def _load(db: DbSession, visit_id: str) -> tuple[Visit, Link, bool | None, bool]:
    try:
        parsed = uuid.UUID(visit_id)
    except ValueError as exc:
        raise NotFound("No such visit.") from exc
    row = (
        await db.execute(
            select(Visit, Link, is_returning_column(), vpn_person_clause().label("vpn_person"))
            .join(Link, Link.id == Visit.link_id)
            .where(Visit.id == parsed)
        )
    ).first()
    if row is None:
        raise NotFound("No such visit.")
    return row[0], row[1], row[2], bool(row[3])


@router.get("/{visit_id}", response_model=VisitDetail, summary="One visit, in full")
async def get_visit(visit_id: str, principal: CurrentPrincipal, db: DbSession) -> VisitDetail:
    del principal
    visit, link, returning, linked = await _load(db, visit_id)
    candidates = (
        await db.execute(
            select(VisitCandidate)
            .where(VisitCandidate.visit_id == visit.id)
            .order_by(VisitCandidate.id)
        )
    ).scalars()
    detail = _detail(visit, link, list(candidates), is_returning=returning, vpn_person=linked)
    detail.ground_truth_label = await label_for_visit(db, visit.id)
    return detail


@router.get(
    "/{visit_id}/ip",
    response_model=DecryptedIp,
    summary="Decrypt the address for one visit (owner only)",
    description=(
        "The only way a plaintext address leaves the system. Owner-only, limited to 10 "
        "an hour per admin, and it writes an audit row naming the actor and the visit "
        "before it answers (F12.AC4). 410 IP_PURGED past the TTL is expected, not a "
        "fault (ADR-0007)."
    ),
)
async def decrypt_ip(
    visit_id: str,
    request: Request,
    principal: OwnerPrincipal,
    db: DbSession,
    settings: Config,
) -> DecryptedIp:
    visit, _, _, _ = await _load(db, visit_id)

    decision = await gcra.check(db, key=str(principal.admin.id), limit=DECRYPT_PER_ADMIN)
    if not decision.allowed:
        raise RateLimited(
            "Too many address decryptions. Try again later.",
            retry_after=decision.retry_after_seconds,
        )

    if visit.ip_enc is None or visit.ip_key_version is None:
        raise IpPurged("This address has passed its retention period and was deleted.")

    try:
        ip = open_str(
            Envelope(key_version=visit.ip_key_version, payload=visit.ip_enc),
            aad=str(visit.id),
            key_path=str(settings.ip_key_file),
        )
    except DecryptionError as exc:
        # Wrong key, a row it was not sealed for, or tampering -- indistinguishable by
        # design. A known failure mode, so a typed error the owner can read rather than
        # an unhandled crash; the specifics go to the log, never the address.
        log.error("ip_decrypt_failed", visit_id=str(visit.id))
        msg = (
            "The stored address could not be decrypted. The encryption key may have "
            "changed, or the record may have been altered."
        )
        raise InternalError(msg) from exc

    # Recorded BEFORE the address is returned, on the same transaction: there is no
    # path that yields a plaintext address without the row that says who asked.
    await audit.record(
        db,
        action=audit.Action.IP_DECRYPTED,
        actor_admin_id=principal.admin.id,
        actor_ip_prefix=prefix_of(client_ip(request, settings)),
        target_type="visit",
        target_id=str(visit.id),
        trace_id=getattr(request.state, "trace_id", None),
    )
    return DecryptedIp(ip=ip, decrypted_at=dt.datetime.now(dt.UTC))


@router.get(
    "/{visit_id}/export",
    summary="Everything stored about one visit, as a JSON file (F12.AC14)",
    description=(
        "The data-subject export: the visit in full -- what was captured, every location "
        "candidate and classification signal -- with when each part is deleted, and what is "
        "stored but withheld from the file, and why. **Never the plaintext address**: the "
        "network block is the only address-derived value. Any admin, as the bulk export; "
        "audited, because it is a person's data leaving the system."
    ),
    response_model=VisitExport,
    responses={200: {"content": {"application/json": {}}}},
)
async def export_visit(
    visit_id: str,
    request: Request,
    principal: CurrentPrincipal,
    db: DbSession,
    settings: Config,
) -> Response:
    visit, link, returning, linked = await _load(db, visit_id)
    candidates = (
        await db.execute(
            select(VisitCandidate)
            .where(VisitCandidate.visit_id == visit.id)
            .order_by(VisitCandidate.id)
        )
    ).scalars()
    detail = _detail(visit, link, list(candidates), is_returning=returning, vpn_person=linked)
    detail.ground_truth_label = await label_for_visit(db, visit.id)
    policy = await retention.current_policy(db)
    export = VisitExport(
        exported_at=dt.datetime.now(dt.UTC),
        visit=detail,
        retention=ExportRetention(
            visit_deleted_after=visit.occurred_at + dt.timedelta(days=policy.visit_days),
            encrypted_address_deleted_after=(
                visit.ip_purge_after if visit.ip_enc is not None else None
            ),
            policy_visit_days=policy.visit_days,
            policy_ip_days=policy.ip_days,
        ),
        withheld=list(WITHHELD),
    )
    await audit.record(
        db,
        action=audit.Action.VISIT_EXPORTED,
        actor_admin_id=principal.admin.id,
        actor_ip_prefix=prefix_of(client_ip(request, settings)),
        target_type="visit",
        target_id=str(visit.id),
        trace_id=getattr(request.state, "trace_id", None),
    )
    return Response(
        content=export.model_dump_json(by_alias=True, indent=2),
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="tracelet-visit-{visit.id}.json"',
            "Cache-Control": "no-store",
        },
    )
