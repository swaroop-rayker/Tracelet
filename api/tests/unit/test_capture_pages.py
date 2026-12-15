"""The rendered capture page (F2.AC1-F2.AC5, F2.AC10, F2.AC12, RW-4).

The page must work with no JavaScript at all, load nothing from another origin, never
be cached, and never let a destination URL escape into script. The escaping tests pass
a destination directly to the renderer rather than through a link: a validated
``https://`` URL cannot normally carry ``</script>``, but the template must be safe on
its own terms, not only because validation happened to run first.
"""

from __future__ import annotations

import json
import re

import pytest
from starlette.responses import Response

from tracelet.capture import pages

DEST = "https://example.com/landing?ref=bio"


def _page(**overrides: object) -> Response:
    kwargs: dict[str, object] = {
        "destination": DEST,
        "interstitial_ms": 700,
        "nonce": "N" * 48,
        "webview_host": None,
        "os_family": None,
    }
    kwargs.update(overrides)
    return pages.capture_page(**kwargs)  # type: ignore[arg-type]  # test helper forwards typed kwargs


def _body(response: Response) -> str:
    return bytes(response.body).decode("utf-8")


def _csp_nonce(response: Response) -> str:
    match = re.search(r"'nonce-([A-Za-z0-9_-]+)'", response.headers["content-security-policy"])
    assert match is not None
    return match.group(1)


# ---------------------------------------------------------------------------
# Works without JavaScript (F2.AC3)
# ---------------------------------------------------------------------------


def test_the_page_carries_a_noscript_refresh_to_the_destination() -> None:
    body = _body(_page())
    assert '<noscript><meta http-equiv="refresh" content="0;url=' in body
    assert "example.com/landing" in body


def _visible(body: str) -> str:
    """What a person sees: the <main> element without the off-screen honeypot and marker."""
    main = body.split("<main>", 1)[1].split("</main>", 1)[0]
    main = re.sub(r'<div class="hp".*?</div>', "", main, flags=re.S)
    main = re.sub(r"<noscript>.*?</noscript>", "", main, flags=re.S)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", main)).strip()


def test_a_link_that_does_not_ask_shows_only_a_privacy_link() -> None:
    """RW-4 as amended by SPEC section 11 row 49: a blank page, one small privacy link."""
    body = _body(_page())
    assert _visible(body) == "privacy"
    assert '<a class="pv" href="/privacy">privacy</a>' in body
    assert "Continue now" not in body
    assert "Taking you to" not in body


def test_the_tab_title_is_the_destination_host() -> None:
    """An in-app browser shows the title in its header bar: no "Redirecting..." there."""
    assert "<title>example.com</title>" in _body(_page())


# ---------------------------------------------------------------------------
# Headers
# ---------------------------------------------------------------------------


def test_the_page_is_never_cached() -> None:
    """A cached interstitial skips the server, and the visit is never recorded."""
    response = _page()
    assert "no-store" in response.headers["cache-control"]


def test_the_page_asks_not_to_be_indexed() -> None:
    assert "noindex" in _page().headers["x-robots-tag"]


def test_every_response_gets_a_fresh_csp_nonce() -> None:
    assert _csp_nonce(_page()) != _csp_nonce(_page())


def test_the_inline_style_and_script_carry_the_header_nonce() -> None:
    response = _page()
    nonce = _csp_nonce(response)
    body = _body(response)
    assert f'<style nonce="{nonce}">' in body
    assert f'<script nonce="{nonce}">' in body


def test_the_csp_permits_nothing_from_another_origin() -> None:
    """F2.AC12: no third-party request of any kind."""
    csp = _page().headers["content-security-policy"]
    assert "default-src 'none'" in csp
    assert "connect-src 'self'" in csp
    assert "unsafe-inline" not in csp
    assert "://" not in csp, "no origin other than the page's own may appear"


def test_the_page_references_no_external_resource() -> None:
    body = _body(_page())
    for tag in ("<iframe", 'src="http', "src='http", 'src="//'):
        assert tag not in body
    # The one <link> is the empty inline icon (E63): it loads nothing from anywhere.
    assert re.findall(r"<link [^>]*>", body) == ['<link rel="icon" href="data:,">']
    # The one image is the no-script marker (ADR-0034), same origin, inside <noscript>.
    images = re.findall(r"<img [^>]*>", body)
    assert len(images) == 1
    assert 'src="/r?id=' + "N" * 48 + '&amp;js=0"' in images[0]
    assert re.search(r"<noscript><img [^>]*></noscript>", body)


def test_the_report_is_a_json_post_to_r_with_sendbeacon_only_as_its_fallback() -> None:
    """B6 fix 4 and ADR-0034: a same-origin JSON POST to /r, kept alive across the
    navigation; ``sendBeacon`` only where ``fetch`` throws or rejects."""
    body = _body(_page())
    assert 'fetch("/r", {' in body
    assert "keepalive: true" in body
    assert 'method: "POST"' in body
    assert '"Content-Type": "application/json"' in body
    assert 'navigator.sendBeacon("/r", new Blob([body], { type: "application/json" }))' in body
    # The fallback is reached only from fetch's rejection and its synchronous throw.
    assert body.count("deferSend(body)") == 3  # the definition and its two calls
    assert "function () { return deferSend(body); }" in body
    assert "return Promise.resolve(deferSend(body));" in body
    assert "new Image(" not in body
    # The legacy path is no longer what a page uses.
    assert "/api/v1/s/" not in body


def test_the_page_waits_for_its_report_at_most_400_ms_then_leaves() -> None:
    """ADR-0034: WKWebView cancels an in-flight request on navigation, so the page races
    its POST against a 400 ms pause before ``location.replace`` -- and the hard timer at
    ``interstitial_ms`` still fires whatever happens (F2.AC5)."""
    body = _body(_page())
    assert 'Promise.race([send(lastGeo || { state: "timeout" }), pause]).then(leave, leave)' in body
    assert "setTimeout(leave, leaveAt);" in body
    assert "window.location.replace(cfg.dest)" in body
    assert _config(_page())["waitMs"] == 400


def test_continue_without_sharing_sends_then_waits_before_leaving() -> None:
    body = _body(_page(ask_location=True))
    assert '<a class="go" id="skip" href="https://example.com/landing?ref=bio"' in body
    assert 'goNow("skip", { state: "denied" });' in body
    assert "event.preventDefault();" in body


def test_nothing_shipped_reads_like_a_content_blocker_keyword() -> None:
    """B6: explanations live in Jinja comments, stripped by the server. What ships may name
    the browser APIs ``sendBeacon`` and ``devicePixelRatio``, and nothing else from the list."""
    body = _body(_page()).replace("sendBeacon", "").replace("devicePixelRatio", "")
    for word in ("track", "collect", "analytics", "pixel", "beacon", "telemetry"):
        assert word not in body.lower(), word


def test_the_page_asks_for_client_hints_but_never_critically() -> None:
    """ADR-0034: the model arrives on the POST that follows; Critical-CH would make the
    browser repeat the navigation, which would be a second capture."""
    response = _page()
    assert response.headers["accept-ch"] == (
        "Sec-CH-UA, Sec-CH-UA-Mobile, Sec-CH-UA-Platform, Sec-CH-UA-Model"
    )
    assert "critical-ch" not in response.headers


# ---------------------------------------------------------------------------
# Escaping
# ---------------------------------------------------------------------------


def test_a_destination_cannot_close_the_script_tag() -> None:
    """``tojson`` escapes ``<``, so ``</script>`` in the destination stays data."""
    hostile = 'https://example.com/"</script><script>alert(1)</script>'
    body = _body(_page(destination=hostile))
    assert "<script>alert(1)</script>" not in body
    assert body.count("</script>") == 2, "only the two script blocks the template writes"


def test_a_destination_cannot_break_out_of_an_attribute() -> None:
    hostile = 'https://example.com/" onmouseover="alert(1)'
    body = _body(_page(destination=hostile))
    assert 'onmouseover="alert(1)"' not in body


# ---------------------------------------------------------------------------
# Enrichment and the fallback page
# ---------------------------------------------------------------------------


def test_the_enrichment_config_carries_the_token_and_the_timer() -> None:
    body = _body(_page(interstitial_ms=900))
    assert '"ms": 900' in body
    assert '"token": "' + "N" * 48 + '"' in body


def test_the_honeypot_is_present_and_hidden_from_people() -> None:
    body = _body(_page())
    assert 'class="hp" aria-hidden="true"' in body
    # Under /r since ADR-0034, so the link host serves it.
    assert 'href="/r/h/' + "N" * 48 + '"' in body
    assert 'tabindex="-1"' in body


def test_without_a_nonce_there_is_no_honeypot_and_no_marker() -> None:
    """A honeypot link or a marker with no token would be a dead end that marks nothing."""
    body = _body(_page(nonce=None))
    assert "/r/h/" not in body
    assert "<img" not in body


def test_the_fallback_page_redirects_immediately_and_runs_no_script() -> None:
    """Used when the visit could not be recorded: nothing to enrich, so no timer --
    straight to the destination."""
    response = _page(enrich=False, nonce=None, status=503)
    body = _body(response)
    assert response.status_code == 503
    assert '<meta http-equiv="refresh" content="0;url=' in body
    assert "<script nonce" not in body


# ---------------------------------------------------------------------------
# Open-in-browser affordance (F2.AC10)
# ---------------------------------------------------------------------------


def test_an_android_webview_gets_an_intent_handoff_when_asking() -> None:
    body = _body(_page(webview_host="instagram", os_family="Android", ask_location=True))
    assert "intent://example.com/landing" in body
    assert "package=com.android.chrome" in body
    # The fallback URL keeps the link working on a device with no Chrome.
    assert "S.browser_fallback_url=https%3A%2F%2Fexample.com" in body


def test_an_ios_webview_gets_a_copy_control_instead_when_asking() -> None:
    """iOS has no reliable intent equivalent."""
    body = _body(_page(webview_host="instagram", os_family="iOS", ask_location=True))
    assert 'id="copy"' in body
    assert "intent://" not in body


@pytest.mark.parametrize(
    ("webview", "os_family"), [(None, "Android"), (None, "iOS"), ("instagram", "Windows")]
)
def test_no_affordance_outside_a_mobile_webview(webview: str | None, os_family: str) -> None:
    body = _body(_page(webview_host=webview, os_family=os_family, ask_location=True))
    assert "intent://" not in body
    assert 'id="copy"' not in body


@pytest.mark.parametrize("os_family", ["Android", "iOS"])
def test_no_affordance_when_the_link_does_not_ask(os_family: str) -> None:
    """Row 49: a link without a location request shows nothing but the privacy link."""
    body = _body(_page(webview_host="instagram", os_family=os_family))
    assert "intent://" not in body
    assert 'id="copy"' not in body


def test_the_intent_url_encodes_the_fallback() -> None:
    url = pages.android_intent("https://example.com/a?b=c&d=e")
    assert url.startswith("intent://example.com/a?b=c&d=e#Intent;scheme=https;")
    assert "S.browser_fallback_url=https%3A%2F%2Fexample.com%2Fa%3Fb%3Dc%26d%3De" in url


# ---------------------------------------------------------------------------
# Other pages
# ---------------------------------------------------------------------------


def test_the_not_found_page_says_nothing_about_which_links_exist() -> None:
    body = _body(pages.render("not_found.html", status=404))
    assert "not available" in body
    for revealing in ("inactive", "archived", "exists", "slug"):
        assert revealing not in body.lower()


def test_the_last_resort_still_redirects_when_the_destination_is_known() -> None:
    """F15.AC7: rendering failed, and the visitor is sent on anyway."""
    response = pages.last_resort(DEST)
    body = _body(response)
    assert response.status_code == 503
    assert 'http-equiv="refresh"' in body
    assert "example.com/landing" in body


def test_the_last_resort_without_a_destination_says_so() -> None:
    response = pages.last_resort(None)
    assert response.status_code == 503
    assert "unavailable" in _body(response).lower()


def test_the_rate_limited_redirect_is_a_302_that_is_never_cached() -> None:
    response = pages.redirect(DEST)
    assert response.status_code == 302
    assert response.headers["location"] == DEST
    assert "no-store" in response.headers["cache-control"]


# ---------------------------------------------------------------------------
# Links that ask for location (ADR-0021, F1.AC11, F4.AC1 and F2.AC5 as amended)
# ---------------------------------------------------------------------------


def _config(response: Response) -> dict[str, object]:
    match = re.search(r'<script type="application/json" id="cfg">(.*?)</script>', _body(response))
    assert match is not None
    parsed = json.loads(match.group(1))
    assert isinstance(parsed, dict)
    return parsed


def test_a_link_that_asks_explains_why_and_offers_to_go_on_without_sharing() -> None:
    body = _body(_page(ask_location=True))
    assert "would like your location, to tell its owner roughly where you opened it" in body
    assert "You can say no" in body
    assert 'id="skip" href="https://example.com/landing?ref=bio"' in body
    assert "Continue without sharing" in body
    assert 'href="/privacy"' in body


def test_a_link_that_asks_waits_at_most_15_seconds() -> None:
    config = _config(_page(ask_location=True))
    assert config["ask"] is True
    assert config["askMs"] == 15_000
    assert config["ms"] == 700, "the ordinary interstitial is kept for when the answer is quick"


def test_a_link_that_asks_still_works_without_javascript() -> None:
    """Invariant 1: the noscript refresh and the Continue link reach the destination."""
    body = _body(_page(ask_location=True))
    assert re.search(r'<noscript><meta http-equiv="refresh" content="0;url=', body)
    assert "Continue without sharing</a>" in body


def test_a_link_that_does_not_ask_shows_no_text() -> None:
    body = _body(_page())
    assert "would like your location" not in body
    assert _visible(body) == "privacy"
    assert _config(_page())["ask"] is False


def test_nothing_is_asked_where_nothing_is_recorded() -> None:
    """The fallback page (not recorded, no nonce) has no script to ask with."""
    body = _body(_page(ask_location=True, nonce=None, enrich=False))
    assert "would like your location" not in body


def test_the_page_declares_an_empty_icon_so_no_favicon_is_fetched() -> None:
    """ERRORS E63: Firefox requested /favicon.ico on every visit and the CSP refused it."""
    response = _page()
    assert '<link rel="icon" href="data:,">' in _body(response)
    # 'self' only for the no-script marker (ADR-0034); still no other origin.
    assert "img-src 'self' data:;" in response.headers["content-security-policy"]


def test_every_server_rendered_page_declares_the_empty_icon() -> None:
    """E63 fixed the capture page alone; the 404, privacy and unavailable pages still let
    Firefox fetch /favicon.ico against their CSP, found live in M9 (ERRORS E81). Every
    template, including any added later, must declare the inline icon."""
    from pathlib import Path  # noqa: PLC0415 - local to this structural check

    templates = sorted((Path(pages.__file__).parent / "templates").glob("*.html"))
    assert templates, "no capture templates found"
    missing = [t.name for t in templates if '<link rel="icon" href="data:,">' not in t.read_text()]
    assert missing == []
