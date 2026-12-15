"""Server-side fallback hints (ADR-0034): what the request itself says about the device.

Every value carries its source; Cloudflare's headers count only from a verified edge;
coordinates are never read; the visitor's address never survives into a value; and a
request that says nothing yields nothing rather than a guess (F3.AC5).
"""

from __future__ import annotations

from typing import Any

import pytest

from tracelet.capture import hints

IG_IOS = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5_1 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Mobile/15E148 Instagram 337.0.3.23.54 (iPhone15,3; iOS 17_5_1; "
    "en_IN; en; scale=3.00; 1290x2796; 609210440)"
)
IG_ANDROID = (
    "Mozilla/5.0 (Linux; Android 14; SM-S918B Build/UP1A.231005.007; wv) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Version/4.0 Chrome/124.0.6367.82 Mobile Safari/537.36 Instagram "
    "330.0.0.40.92 Android (34/14; 450dpi; 1080x2340; samsung; SM-S918B; dm3q; qcom; en_IN; "
    "595322340)"
)
FB_IOS = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like "
    "Gecko) Mobile/15E148 [FBAN/FBIOS;FBAV/459.0.0.40.104;FBBV/602347261;FBDV/iPhone14,5;"
    "FBMD/iPhone;FBSN/iOS;FBSV/17.4;FBSS/3;FBID/phone;FBLC/en_US;FBOP/5;FBRV/0]"
)
FB_ANDROID = (
    "Mozilla/5.0 (Linux; Android 11; SM-A515F Build/RP1A.200720.012; wv) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Version/4.0 Chrome/120.0.6099.193 Mobile Safari/537.36 "
    "[FB_IAB/FB4A;FBAV/455.0.0.48.105;FBLC/en_GB;FBMF/samsung;FBBD/samsung;FBDV/SM-A515F;"
    "FBSV/11;FBDM/{density=2.625,width=1080,height=2186};]"
)
CHROME_ANDROID = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Mobile Safari/537.36"
)
IP = "49.205.10.20"


def _collect(
    ua: str | None, headers: dict[str, str] | None = None, *, edge: bool = False
) -> dict[str, Any] | None:
    return hints.collect(user_agent=ua, headers=headers or {}, client_ip=IP, edge_verified=edge)


def test_instagram_on_ios_gives_model_os_locale_and_screen() -> None:
    found = _collect(IG_IOS)
    assert found is not None
    assert found["device"] == {
        "model": "iPhone15,3",
        "name": "iPhone 14 Pro Max",
        "vendor": "Apple",
    }
    assert found["os"] == {"name": "iOS", "version": "17.5.1"}
    assert found["locale"] == "en-IN"
    # 1290x2796 physical at scale 3 is 430x932 in CSS pixels, as screen.width reports it.
    assert found["screen"] == {"w": 430, "h": 932, "dpr": 3.0, "physical": "1290x2796"}
    assert found["app"] == {"name": "Instagram", "version": "337.0.3.23.54"}
    assert found["sources"]["screen"] == "ua.instagram"
    assert found["v"] == hints.HINTS_VERSION


def test_instagram_on_android_gives_vendor_model_density_and_screen() -> None:
    found = _collect(IG_ANDROID)
    assert found is not None
    assert found["device"] == {"model": "SM-S918B", "vendor": "samsung"}
    assert found["os"] == {"name": "Android", "version": "14"}
    assert found["locale"] == "en-IN"
    # 450 dpi is a density of 2.8125: 1080x2340 is 384x832 CSS pixels.
    assert found["screen"] == {"w": 384, "h": 832, "dpr": 2.812, "physical": "1080x2340"}


def test_facebook_on_ios_names_the_model_and_the_table_gives_its_screen() -> None:
    found = _collect(FB_IOS)
    assert found is not None
    assert found["app"]["name"] == "Facebook"
    assert found["device"]["name"] == "iPhone 13"
    assert found["os"] == {"name": "iOS", "version": "17.4"}
    assert found["locale"] == "en-US"
    assert found["screen"] == {"w": 390, "h": 844, "dpr": 3.0}
    assert found["sources"]["screen"] == "ua.model_table"


def test_facebook_on_android_reads_its_display_metrics() -> None:
    found = _collect(FB_ANDROID)
    assert found is not None
    assert found["device"] == {"model": "SM-A515F", "vendor": "samsung"}
    assert found["screen"]["w"] == 411 and found["screen"]["dpr"] == 2.625
    assert found["sources"]["device"] == "ua.facebook"


def test_a_webview_keeps_its_model_but_chromes_reduced_k_is_no_model() -> None:
    webview = _collect(
        "Mozilla/5.0 (Linux; Android 13; Pixel 7 Build/TQ3A.230805.001; wv) AppleWebKit/537.36"
    )
    assert webview is not None
    assert webview["device"] == {"model": "Pixel 7"}
    assert webview["sources"]["device"] == "ua.android"
    assert _collect(CHROME_ANDROID) is None


def test_languages_come_from_accept_language_in_quality_order() -> None:
    found = _collect(
        CHROME_ANDROID, {"accept-language": "en;q=0.7,en-IN,hi-IN;q=0.9,*;q=0.1,xx_bad;q=1"}
    )
    assert found is not None
    assert found["languages"] == ["en-IN", "hi-IN", "en"]
    assert found["locale"] == "en-IN"
    assert found["sources"]["languages"] == "accept-language"


def test_client_hints_give_brands_platform_mobile_and_model() -> None:
    found = _collect(
        CHROME_ANDROID,
        {
            "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24", "Google Chrome";v="131"',
            "sec-ch-ua-mobile": "?1",
            "sec-ch-ua-platform": '"Android"',
            "sec-ch-ua-model": '"SM-S918B"',
        },
    )
    assert found is not None
    assert found["ch"] == {
        "brands": [
            {"brand": "Chromium", "version": "131"},
            {"brand": "Google Chrome", "version": "131"},
        ],
        "mobile": True,
        "platform": "Android",
        "model": "SM-S918B",
    }
    assert found["device"] == {"model": "SM-S918B"}
    assert found["sources"]["device"] == "client-hints"


def test_cloudflare_timezone_and_place_only_from_a_verified_edge_and_never_coordinates() -> None:
    headers = {
        "cf-timezone": "Asia/Kolkata",
        "cf-ipcity": "Bengaluru",
        "cf-region": "Karnataka",
        "cf-region-code": "KA",
        "cf-iplatitude": "12.97160",
        "cf-iplongitude": "77.59460",
    }
    verified = _collect(IG_IOS, headers, edge=True)
    assert verified is not None
    assert verified["timezone"] == "Asia/Kolkata"
    assert verified["sources"]["timezone"] == "cf-timezone"
    assert verified["edge"] == {"city": "Bengaluru", "region": "Karnataka", "region_code": "KA"}
    flat = repr(verified)
    assert "12.97" not in flat and "77.59" not in flat, "F4.AC3: no coordinates without consent"

    forged = _collect(IG_IOS, headers, edge=False)
    assert forged is not None
    assert "timezone" not in forged and "edge" not in forged


def test_a_city_sent_in_utf8_survives_latin1_header_decoding() -> None:
    found = _collect(IG_IOS, {"cf-ipcity": "Zürich".encode().decode("latin-1")}, edge=True)
    assert found is not None
    assert found["edge"]["city"] == "Zürich"


@pytest.mark.parametrize("zone", ["Mars/Olympus", "../../etc/passwd", "Asia/Kolkata;drop"])
def test_an_unknown_timezone_is_dropped(zone: str) -> None:
    found = _collect(IG_IOS, {"cf-timezone": zone}, edge=True)
    assert found is not None
    assert "timezone" not in found


def test_the_visitors_address_never_survives_into_a_hint() -> None:
    ua = IG_ANDROID.replace("SM-S918B; dm3q", f"{IP}; dm3q")
    found = _collect(ua, {"sec-ch-ua-model": f'"{IP}"'})
    assert found is not None
    assert IP not in repr(found)


def test_versions_that_contain_an_ip_shape_are_not_masked() -> None:
    """ERRORS E23: 337.0.3.23.54 contains a valid IPv4 literal, and is a version."""
    found = _collect(IG_IOS)
    assert found is not None
    assert found["app"]["version"] == "337.0.3.23.54"


def test_a_request_that_says_nothing_yields_nothing() -> None:
    assert _collect(None) is None
    assert _collect("curl/8.4.0") is None


def test_values_are_bounded() -> None:
    found = _collect(IG_ANDROID.replace("SM-S918B; dm3q", "X" * 500 + "; dm3q"))
    assert found is not None
    assert len(found["device"]["model"]) <= 64


def test_the_later_post_adds_only_its_client_hints() -> None:
    extra = hints.from_later_request({"sec-ch-ua-model": '"Pixel 8"', "cookie": "x"}, IP)
    assert extra == {"ch_followup": {"model": "Pixel 8"}}
    assert hints.from_later_request({}, IP) == {}
