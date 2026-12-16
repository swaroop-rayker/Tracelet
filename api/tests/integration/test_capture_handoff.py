"""Capture handoff v2 against the real database (ADR-0034).

* ``POST /r`` carries the page's report with its token in the body, single use, and sets
  ``capture_mode='client_js'``; the Client Hints that follow join ``server_hints``.
* ``GET /r?id=<token>&js=0`` -- the no-script marker -- finalises a pending visit at once as
  ``js_blocked`` and always answers the same 1x1 GIF; it is never a capture.
* A ``server_only`` visit from Instagram's in-app browser behind a verified Cloudflare edge
  still shows a device, a screen, a scale and a timezone, each with its source, and the
  sweeper marks it ``server_fallback``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text, update

from tests.conftest import BASE_URL
from tests.integration import capture_helpers as ch
from tests.integration.helpers import SignedIn
from tracelet.capture import pages, service
from tracelet.capture.models import CaptureMode, Visit, VisitStage
from tracelet.config import Settings
from tracelet.db.engine import session_scope
from tracelet.main import create_app

pytestmark = pytest.mark.integration

IG_IOS_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5_1 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Mobile/15E148 Instagram 337.0.3.23.54 (iPhone15,3; iOS 17_5_1; "
    "en_IN; en; scale=3.00; 1290x2796; 609210440)"
)
CLOUDFLARE_EDGE = "173.245.48.10"  # inside 173.245.48.0/20
REPORT = {
    "screen": {"w": 412, "h": 915, "dpr": 2.625, "colorDepth": 24, "touchPoints": 5},
    "locale": {"tzIana": "Asia/Kolkata", "tzOffsetMin": 330, "languages": ["en-IN", "en"]},
    "geolocation": {"state": "prompt"},
    "timing": {"prepMs": 12},
}


async def _page(client: AsyncClient, **kwargs: object) -> tuple[str, str]:
    link = await ch.create_link()
    page = await ch.visit(client, link.slug, **kwargs)  # type: ignore[arg-type]  # forwards ch.visit's keywords
    assert page.status_code == 200
    return link.slug, ch.nonce_from(page)


async def _state(slug: str) -> Visit:
    async with session_scope() as db:
        link_id = (
            await db.execute(text("SELECT id FROM links WHERE slug = :s"), {"s": slug})
        ).scalar_one()
    return await ch.latest_visit(link_id)


# ---------------------------------------------------------------------------
# POST /r
# ---------------------------------------------------------------------------


async def test_the_report_posted_to_r_enriches_the_visit_once(db_client: AsyncClient) -> None:
    slug, token = await _page(db_client)
    response = await db_client.post(
        "/r",
        json={**REPORT, "token": token},
        headers={
            "X-Tracelet-Peer-IP": ch.VISITOR_IP,
            # Asked for by the capture response's Accept-CH; arrives on this request.
            "Sec-CH-UA-Model": '"SM-S918B"',
        },
    )
    assert response.status_code == 204
    visit = await _state(slug)
    assert visit.stage is VisitStage.ENRICHED
    assert visit.capture_mode is CaptureMode.CLIENT_JS
    assert (visit.screen_w, visit.screen_h) == (412, 915)
    assert visit.server_hints is not None
    assert visit.server_hints["ch_followup"] == {"model": "SM-S918B"}

    replay = await db_client.post(
        "/r", json={**REPORT, "token": token}, headers={"X-Tracelet-Peer-IP": ch.VISITOR_IP}
    )
    assert replay.status_code == 410


async def test_a_report_without_its_token_is_a_422_and_spends_nothing(
    db_client: AsyncClient,
) -> None:
    slug, token = await _page(db_client)
    missing = await db_client.post("/r", json=REPORT, headers={"X-Tracelet-Peer-IP": ch.VISITOR_IP})
    assert missing.status_code == 422
    assert (await _state(slug)).stage is VisitStage.SERVER
    ok = await db_client.post(
        "/r", json={**REPORT, "token": token}, headers={"X-Tracelet-Peer-IP": ch.VISITOR_IP}
    )
    assert ok.status_code == 204


async def test_a_report_from_another_network_is_refused(db_client: AsyncClient) -> None:
    _, token = await _page(db_client)
    response = await db_client.post(
        "/r", json={**REPORT, "token": token}, headers={"X-Tracelet-Peer-IP": "203.0.113.9"}
    )
    assert response.status_code == 410


async def test_pages_served_before_the_rename_still_report(db_client: AsyncClient) -> None:
    slug, token = await _page(db_client)
    response = await db_client.post(
        f"/api/v1/s/{token}", json=REPORT, headers={"X-Tracelet-Peer-IP": ch.VISITOR_IP}
    )
    assert response.status_code == 204
    assert (await _state(slug)).capture_mode is CaptureMode.CLIENT_JS


async def test_the_capture_page_asks_for_client_hints(db_client: AsyncClient) -> None:
    link = await ch.create_link()
    page = await ch.visit(db_client, link.slug)
    assert page.headers["accept-ch"] == pages.ACCEPT_CH
    assert '"waitMs": 400' in page.text


# ---------------------------------------------------------------------------
# The no-script marker
# ---------------------------------------------------------------------------


async def test_the_marker_finalises_a_script_less_visit_at_once(db_client: AsyncClient) -> None:
    slug, token = await _page(db_client)
    marker = await db_client.get(
        "/r", params={"id": token, "js": "0"}, headers={"X-Tracelet-Peer-IP": ch.VISITOR_IP}
    )
    assert marker.status_code == 200
    assert marker.headers["content-type"] == "image/gif"
    assert marker.content == pages.PIXEL_GIF
    assert "no-store" in marker.headers["cache-control"]

    visit = await _state(slug)
    assert visit.stage is VisitStage.SERVER_ONLY
    assert visit.capture_mode is CaptureMode.JS_BLOCKED
    assert visit.finalized_at is not None
    assert any(s["rule_id"] == "client.script_blocked" for s in visit.signals)
    # A script that "runs" afterwards cannot contradict it.
    late = await db_client.post(
        "/r", json={**REPORT, "token": token}, headers={"X-Tracelet-Peer-IP": ch.VISITOR_IP}
    )
    assert late.status_code == 410


async def test_the_marker_never_contradicts_a_report_that_arrived(db_client: AsyncClient) -> None:
    slug, token = await _page(db_client)
    await db_client.post(
        "/r", json={**REPORT, "token": token}, headers={"X-Tracelet-Peer-IP": ch.VISITOR_IP}
    )
    await db_client.get(
        "/r", params={"id": token, "js": "0"}, headers={"X-Tracelet-Peer-IP": ch.VISITOR_IP}
    )
    visit = await _state(slug)
    assert visit.capture_mode is CaptureMode.CLIENT_JS
    assert visit.stage is VisitStage.ENRICHED


@pytest.mark.parametrize("token", ["forged", "A" * 48, "x" * 200])
async def test_the_marker_answers_the_same_to_anything(db_client: AsyncClient, token: str) -> None:
    slug, _ = await _page(db_client)
    marker = await db_client.get(
        "/r", params={"id": token, "js": "0"}, headers={"X-Tracelet-Peer-IP": ch.VISITOR_IP}
    )
    assert marker.status_code == 200
    assert marker.content == pages.PIXEL_GIF
    assert (await _state(slug)).stage is VisitStage.SERVER


async def test_the_marker_from_another_network_marks_nothing(db_client: AsyncClient) -> None:
    slug, token = await _page(db_client)
    await db_client.get(
        "/r", params={"id": token, "js": "0"}, headers={"X-Tracelet-Peer-IP": "203.0.113.50"}
    )
    assert (await _state(slug)).stage is VisitStage.SERVER


async def test_the_bare_path_with_utm_tags_is_still_a_capture(db_client: AsyncClient) -> None:
    """Only `id` together with `js` makes the bare path a marker."""
    async with session_scope() as db:
        # A fresh t- default; the autouse _restore_default_link puts the real one back.
        await db.execute(
            text("UPDATE links SET is_default = false WHERE is_default AND archived_at IS NULL")
        )
    await ch.create_link(is_default=True)
    page = await db_client.get(
        "/r",
        params={"utm_source": "instagram", "id": "x"},
        headers={"X-Tracelet-Peer-IP": ch.VISITOR_IP, "User-Agent": ch.CHROME_UA},
    )
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")


async def test_the_honeypot_under_r_marks_the_visit(db_client: AsyncClient) -> None:
    slug, token = await _page(db_client)
    response = await db_client.get(f"/r/h/{token}", headers={"X-Tracelet-Peer-IP": ch.VISITOR_IP})
    assert response.status_code == 204
    assert (await _state(slug)).honeypot_tripped is True


# ---------------------------------------------------------------------------
# Server-side fallback hints
# ---------------------------------------------------------------------------


@pytest.fixture
async def cloudflare_client(
    db_app: object, integration_settings: Settings
) -> AsyncIterator[AsyncClient]:
    """The same database, behind Cloudflare: CF headers believed from a verified edge."""
    del db_app  # requested for its engine, which the second app shares
    app = create_app(integration_settings.model_copy(update={"behind_cloudflare": True}))
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        yield client


EDGE_HEADERS = {
    "CF-Connecting-IP": ch.VISITOR_IP,
    "CF-Ray": "8f1c2a3b4c5d6e7f-BLR",
    "CF-IPCountry": "IN",
    "cf-timezone": "Asia/Kolkata",
    "cf-ipcity": "Bengaluru",
    "cf-region": "Karnataka",
    "cf-region-code": "KA",
    "cf-iplatitude": "12.97160",
    "cf-iplongitude": "77.59460",
    "Accept-Language": "en-IN,en;q=0.9",
}


async def test_an_instagram_visit_with_no_report_still_shows_its_device(
    cloudflare_client: AsyncClient, owner: SignedIn
) -> None:
    """The owner's acceptance check (ADR-0034): a server_only hit from Instagram on iOS,
    behind Cloudflare, has device, screen, DPR and timezone -- with sources -- instead of
    nulls, and the client columns stay empty."""
    link = await ch.create_link()
    page = await ch.visit(
        cloudflare_client, link.slug, ua=IG_IOS_UA, peer=CLOUDFLARE_EDGE, headers=EDGE_HEADERS
    )
    assert page.status_code == 200
    visit = await ch.latest_visit(link.id)
    assert str(visit.ip_prefix) == ch.VISITOR_PREFIX, "the address came from the verified edge"
    assert visit.cf_colo == "BLR"
    hints = visit.server_hints
    assert hints is not None
    assert hints["device"]["name"] == "iPhone 14 Pro Max"
    assert hints["timezone"] == "Asia/Kolkata"
    assert hints["edge"] == {"city": "Bengaluru", "region": "Karnataka", "region_code": "KA"}
    assert "12.97" not in repr(hints) and "77.59" not in repr(hints)

    # The page never reports back; the sweeper finalises the visit (F2.AC7).
    async with session_scope() as db:
        await db.execute(
            update(Visit)
            .where(Visit.id == visit.id)
            .values(occurred_at=Visit.occurred_at - service.SWEEP_AFTER * 2)
        )
    async with session_scope() as db:
        assert await service.sweep(db) >= 1
    swept = await ch.latest_visit(link.id)
    assert swept.stage is VisitStage.SERVER_ONLY
    assert swept.capture_mode is CaptureMode.SERVER_FALLBACK
    assert swept.screen_w is None and swept.tz_iana is None, "hints never fill client columns"

    detail = (await owner.client.get(f"/api/v1/visits/{visit.id}")).json()
    device = detail["device"]
    assert detail["capture_mode"] == "server_fallback"
    assert (device["screen"], device["screen_source"]) == ("430x932", "ua.instagram")
    assert (device["dpr"], device["dpr_source"]) == (3.0, "ua.instagram")
    assert device["model"] == "iPhone 14 Pro Max (iPhone15,3)"
    assert (device["timezone"], device["timezone_source"]) == ("Asia/Kolkata", "cf-timezone")
    assert device["languages"] == ["en-IN", "en"]
    assert detail["client"]["screen_w"] is None
    assert detail["fallback"]["sources"]["screen"] == "ua.instagram"


async def test_cloudflare_headers_from_anyone_else_are_not_hints(
    db_client: AsyncClient,
) -> None:
    """F13.AC6: without a verified edge, cf-timezone is a visitor choosing their own."""
    link = await ch.create_link()
    await ch.visit(db_client, link.slug, ua=IG_IOS_UA, headers=EDGE_HEADERS)
    visit = await ch.latest_visit(link.id)
    assert visit.server_hints is not None
    assert "timezone" not in visit.server_hints
    assert "edge" not in visit.server_hints
    assert visit.server_hints["device"]["model"] == "iPhone15,3", "the user agent still counts"
