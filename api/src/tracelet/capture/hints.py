"""Server-side fallback hints (ADR-0034).

A visit whose page never reported back -- an in-app browser that cancelled the request,
a browser with no script -- still told the server a good deal in its request: Instagram's
user agent names the hardware model, the OS version, the locale, the screen scale and the
resolution; Facebook's says the same in ``FB..`` tokens; ``Accept-Language`` lists the
languages; Client Hints name a Chromium device's model; behind Cloudflare, ``cf-timezone``
says the zone. This module reads all of it into one small JSON object, every value with
the source it came from, for ``visits.server_hints``.

**Hints are shown, never believed as client facts** (ADR-0034, decision 6). Nothing here
writes a client column, and neither the classifier nor the inference engine reads it: a
user agent is the cheapest thing a bot can fake, and a Cloudflare timezone derived from the
visitor's address must never cross-check a location derived from the same address.

**Nothing here may carry what the database refuses to store.** Coordinates from
``cf-iplatitude`` and ``cf-iplongitude`` are never read (F4.AC3); every string is masked for
the visitor's own address and bounded in length; Cloudflare's headers count only from a
verified edge (F13.AC6). Like ``useragent.py``, this is deliberately modest: it returns
nothing rather than guess.
"""

from __future__ import annotations

import re
import zoneinfo
from collections.abc import Mapping
from typing import Any, Final

from tracelet.capture.signals import mask_addresses, mask_client

HINTS_VERSION: Final = 1
_MAX_TEXT: Final = 64
_MAX_LANGUAGES: Final = 8
_MAX_BRANDS: Final = 5

# ---------------------------------------------------------------------------
# iPhone model identifiers -> (name, CSS width, CSS height, device pixel ratio)
# ---------------------------------------------------------------------------
#
# Used only when a token names the model but not the screen (Facebook's FBDV), and to
# give a model identifier its marketing name. Portrait CSS pixels, as `screen.width` and
# `screen.height` report them in Safari. An identifier missing here yields no screen,
# never a guess (F3.AC5).
IPHONES: Final[dict[str, tuple[str, int, int, float]]] = {
    "iPhone10,1": ("iPhone 8", 375, 667, 2.0),
    "iPhone10,4": ("iPhone 8", 375, 667, 2.0),
    "iPhone10,2": ("iPhone 8 Plus", 414, 736, 3.0),
    "iPhone10,5": ("iPhone 8 Plus", 414, 736, 3.0),
    "iPhone10,3": ("iPhone X", 375, 812, 3.0),
    "iPhone10,6": ("iPhone X", 375, 812, 3.0),
    "iPhone11,2": ("iPhone XS", 375, 812, 3.0),
    "iPhone11,4": ("iPhone XS Max", 414, 896, 3.0),
    "iPhone11,6": ("iPhone XS Max", 414, 896, 3.0),
    "iPhone11,8": ("iPhone XR", 414, 896, 2.0),
    "iPhone12,1": ("iPhone 11", 414, 896, 2.0),
    "iPhone12,3": ("iPhone 11 Pro", 375, 812, 3.0),
    "iPhone12,5": ("iPhone 11 Pro Max", 414, 896, 3.0),
    "iPhone12,8": ("iPhone SE (2nd generation)", 375, 667, 2.0),
    "iPhone13,1": ("iPhone 12 mini", 375, 812, 3.0),
    "iPhone13,2": ("iPhone 12", 390, 844, 3.0),
    "iPhone13,3": ("iPhone 12 Pro", 390, 844, 3.0),
    "iPhone13,4": ("iPhone 12 Pro Max", 428, 926, 3.0),
    "iPhone14,4": ("iPhone 13 mini", 375, 812, 3.0),
    "iPhone14,5": ("iPhone 13", 390, 844, 3.0),
    "iPhone14,2": ("iPhone 13 Pro", 390, 844, 3.0),
    "iPhone14,3": ("iPhone 13 Pro Max", 428, 926, 3.0),
    "iPhone14,6": ("iPhone SE (3rd generation)", 375, 667, 2.0),
    "iPhone14,7": ("iPhone 14", 390, 844, 3.0),
    "iPhone14,8": ("iPhone 14 Plus", 428, 926, 3.0),
    "iPhone15,2": ("iPhone 14 Pro", 393, 852, 3.0),
    "iPhone15,3": ("iPhone 14 Pro Max", 430, 932, 3.0),
    "iPhone15,4": ("iPhone 15", 393, 852, 3.0),
    "iPhone15,5": ("iPhone 15 Plus", 430, 932, 3.0),
    "iPhone16,1": ("iPhone 15 Pro", 393, 852, 3.0),
    "iPhone16,2": ("iPhone 15 Pro Max", 430, 932, 3.0),
    "iPhone17,3": ("iPhone 16", 393, 852, 3.0),
    "iPhone17,4": ("iPhone 16 Plus", 430, 932, 3.0),
    "iPhone17,1": ("iPhone 16 Pro", 402, 874, 3.0),
    "iPhone17,2": ("iPhone 16 Pro Max", 440, 956, 3.0),
    "iPhone17,5": ("iPhone 16e", 390, 844, 3.0),
    "iPhone18,3": ("iPhone 17", 402, 874, 3.0),
    "iPhone18,4": ("iPhone Air", 420, 912, 3.0),
    "iPhone18,1": ("iPhone 17 Pro", 402, 874, 3.0),
    "iPhone18,2": ("iPhone 17 Pro Max", 440, 956, 3.0),
}

# ---------------------------------------------------------------------------
# Patterns
# ---------------------------------------------------------------------------

# "Instagram 337.0.3.23.54 (iPhone15,3; iOS 17_5_1; en_IN; en; scale=3.00; 1290x2796; ...)"
_INSTAGRAM_IOS: Final = re.compile(r"\bInstagram\s+([\d.]+)\s+\(([^)]*)\)")
# "Instagram 330.0.0.40.92 Android (34/14; 450dpi; 1080x2340; samsung; SM-S918B; dm3q; ...)"
_INSTAGRAM_ANDROID: Final = re.compile(r"\bInstagram\s+([\d.]+)\s+Android\s+\(([^)]*)\)")
# "[FBAN/FBIOS;FBAV/459.0.0.40.104;FBDV/iPhone14,5;FBSN/iOS;FBSV/17.4;FBSS/3;FBLC/en_US;...]"
_FB_TOKEN: Final = re.compile(r"\b(FB[A-Z_]{2,4})/([^;\]]*)")
_FB_DM: Final = re.compile(r"density=([\d.]+).*?width=(\d+).*?height=(\d+)")
# "(Linux; Android 14; SM-S918B Build/UP1A.231005.007; wv)" -- a WebView keeps its model.
_ANDROID_MODEL: Final = re.compile(
    r"\(Linux;\s*(?:U;\s*)?Android\s+[\d.]+;\s*([^;)]+?)(?:\s+Build/[^;)]*)?(?:;|\))"
)

_APPLE_MODEL: Final = re.compile(r"^(iPhone|iPad|iPod)\d{1,2},\d{1,2}$")
_IOS_VERSION: Final = re.compile(r"^(?:iOS|iPadOS)\s+(\d+(?:[_.]\d+){0,3})$")
_LOCALE: Final = re.compile(r"^([a-z]{2,3})[_-]([A-Z]{2}|\d{3})$")
_SCALE: Final = re.compile(r"^scale=(\d+(?:\.\d+)?)$")
_RESOLUTION: Final = re.compile(r"^(\d{3,5})x(\d{3,5})$")
_DPI: Final = re.compile(r"^(\d{2,4})dpi$")
_ANDROID_API: Final = re.compile(r"^(\d{1,3})/(\d+(?:\.\d+){0,2})$")
_LANGUAGE_TAG: Final = re.compile(r"^[A-Za-z]{1,8}(?:-[A-Za-z0-9]{1,8}){0,3}$")
_TZ: Final = re.compile(r"^[A-Za-z_]+(?:/[A-Za-z0-9_+\-]+){0,3}$")
_BRAND: Final = re.compile(r'"([^"]{1,48})"\s*;\s*v="([^"]{1,32})"')


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _text(value: str | None, client_ip: str | None, *, free: bool = True) -> str | None:
    """Bounded and masked. ``free=False`` for version-bearing values, where only the exact
    observed address is masked -- ``337.0.3.23.54`` contains a valid IPv4 literal
    (docs/ERRORS.md E23)."""
    if value is None:
        return None
    cleaned = value.strip()[:_MAX_TEXT]
    if not cleaned:
        return None
    cleaned = mask_client(cleaned, client_ip)
    return mask_addresses(cleaned) if free else cleaned


def _utf8(value: str) -> str:
    """Starlette decodes header bytes as Latin-1; Cloudflare sends a city in UTF-8."""
    try:
        return value.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value


def _locale(value: str) -> str | None:
    match = _LOCALE.match(value.strip())
    return f"{match.group(1)}-{match.group(2)}" if match else None


def _css_screen(width: int, height: int, ratio: float) -> dict[str, Any] | None:
    """Portrait CSS pixels from a physical resolution and its device pixel ratio."""
    if ratio <= 0 or ratio > 8:
        return None
    short, long_ = sorted((width, height))
    css_w, css_h = round(short / ratio), round(long_ / ratio)
    if not (100 <= css_w <= 4000 and 100 <= css_h <= 8000):
        return None
    return {"w": css_w, "h": css_h, "dpr": round(ratio, 3), "physical": f"{short}x{long_}"}


# ---------------------------------------------------------------------------
# In-app browser tokens
# ---------------------------------------------------------------------------


def _instagram_ios(version: str, inner: str, ip: str | None) -> dict[str, Any]:
    out: dict[str, Any] = {"app": {"name": "Instagram", "version": _text(version, ip, free=False)}}
    scale: float | None = None
    resolution: tuple[int, int] | None = None
    for raw in inner.split(";"):
        token = raw.strip()
        if _APPLE_MODEL.match(token):
            out["model"] = token
        elif match := _IOS_VERSION.match(token):
            out["os"] = {"name": "iOS", "version": match.group(1).replace("_", ".")}
        elif (locale := _locale(token)) and "locale" not in out:
            out["locale"] = locale
        elif match := _SCALE.match(token):
            scale = float(match.group(1))
        elif match := _RESOLUTION.match(token):
            resolution = (int(match.group(1)), int(match.group(2)))
    if resolution is not None and scale is not None:
        screen = _css_screen(resolution[0], resolution[1], scale)
        if screen is not None:
            out["screen"] = screen
    return out


def _instagram_android(version: str, inner: str, ip: str | None) -> dict[str, Any]:
    out: dict[str, Any] = {"app": {"name": "Instagram", "version": _text(version, ip, free=False)}}
    tokens = [token.strip() for token in inner.split(";")]
    dpi: int | None = None
    resolution: tuple[int, int] | None = None
    rest: list[str] = []
    for token in tokens:
        if match := _ANDROID_API.match(token):
            out["os"] = {"name": "Android", "version": match.group(2)}
        elif match := _DPI.match(token):
            dpi = int(match.group(1))
        elif match := _RESOLUTION.match(token):
            resolution = (int(match.group(1)), int(match.group(2)))
        elif (locale := _locale(token)) and "locale" not in out:
            out["locale"] = locale
        elif token and not token.isdigit():
            rest.append(token)
    # After the numbers come manufacturer, model, device codename and chipset, in order.
    if len(rest) >= 2:
        out["vendor"] = _text(rest[0], ip)
        out["model"] = _text(rest[1], ip)
    if resolution is not None and dpi is not None:
        # Android's density: dots per inch over the 160 dpi baseline.
        screen = _css_screen(resolution[0], resolution[1], dpi / 160)
        if screen is not None:
            out["screen"] = screen
    return out


def _facebook(user_agent: str, ip: str | None) -> dict[str, Any] | None:
    tokens = {name: value.strip() for name, value in _FB_TOKEN.findall(user_agent)}
    if not tokens:
        return None
    app = tokens.get("FBAN", "")
    name = "Messenger" if "messenger" in app.lower() else "Facebook"
    out: dict[str, Any] = {
        "app": {"name": name, "version": _text(tokens.get("FBAV"), ip, free=False)}
    }
    if device := tokens.get("FBDV"):
        out["model"] = _text(device, ip)
    if vendor := tokens.get("FBMF") or tokens.get("FBBD"):
        out["vendor"] = _text(vendor, ip)
    system = tokens.get("FBSN") or ("iOS" if app in {"FBIOS", "MessengerForiOS"} else None)
    if tokens.get("FBSV"):
        os_name = "iOS" if system in {"iOS", "iPadOS", "iPhone OS"} else system or "Android"
        out["os"] = {"name": os_name, "version": _text(tokens["FBSV"], ip, free=False)}
    if (locale := _locale(tokens.get("FBLC", ""))) is not None:
        out["locale"] = locale
    if (match := _FB_DM.search(tokens.get("FBDM", ""))) is not None:
        ratio = float(match.group(1))
        screen = _css_screen(int(match.group(2)), int(match.group(3)), ratio)
        if screen is not None:
            out["screen"] = screen
    elif (scale := tokens.get("FBSS")) and scale.replace(".", "", 1).isdigit():
        out["scale"] = float(scale)
    return out


def _in_app(user_agent: str, ip: str | None) -> tuple[dict[str, Any], str] | None:
    if match := _INSTAGRAM_ANDROID.search(user_agent):
        return _instagram_android(match.group(1), match.group(2), ip), "ua.instagram"
    if match := _INSTAGRAM_IOS.search(user_agent):
        return _instagram_ios(match.group(1), match.group(2), ip), "ua.instagram"
    if (fb := _facebook(user_agent, ip)) is not None:
        source = "ua.messenger" if fb["app"]["name"] == "Messenger" else "ua.facebook"
        return fb, source
    return None


# ---------------------------------------------------------------------------
# Headers
# ---------------------------------------------------------------------------


def languages(accept_language: str | None) -> list[str]:
    """``en-IN,en-GB;q=0.9,en;q=0.7`` -> ``["en-IN", "en-GB", "en"]``, by quality."""
    if not accept_language:
        return []
    ranked: list[tuple[float, int, str]] = []
    for index, part in enumerate(accept_language.split(",")[:32]):
        tag, _, params = part.strip().partition(";")
        tag = tag.strip()
        if not tag or tag == "*" or not _LANGUAGE_TAG.match(tag):
            continue
        quality = 1.0
        for param in params.split(";"):
            key, _, value = param.strip().partition("=")
            if key == "q":
                try:
                    quality = float(value)
                except ValueError:
                    quality = 0.0
        if quality > 0:
            ranked.append((-quality, index, tag))
    seen: list[str] = []
    for _, _, tag in sorted(ranked):
        if tag not in seen:
            seen.append(tag)
    return seen[:_MAX_LANGUAGES]


def client_hints(headers: Mapping[str, str], ip: str | None) -> dict[str, Any]:
    """``Sec-CH-UA*``: brands, mobile, platform and -- once Accept-CH asked -- the model."""
    out: dict[str, Any] = {}
    brands = [
        {"brand": brand, "version": version}
        for brand, version in _BRAND.findall(headers.get("sec-ch-ua", ""))
        # GREASE brands ("Not A(Brand", "Not/A)Brand") exist to be ignored.
        if not brand.lower().startswith("not")
    ]
    if brands:
        out["brands"] = brands[:_MAX_BRANDS]
    mobile = headers.get("sec-ch-ua-mobile", "").strip()
    if mobile in {"?0", "?1"}:
        out["mobile"] = mobile == "?1"
    if platform := _text(headers.get("sec-ch-ua-platform", "").strip().strip('"'), ip):
        out["platform"] = platform
    if model := _text(headers.get("sec-ch-ua-model", "").strip().strip('"'), ip):
        out["model"] = model
    return out


def _timezone(value: str | None) -> str | None:
    if not value:
        return None
    zone = value.strip()
    if not _TZ.match(zone) or len(zone) > _MAX_TEXT:
        return None
    try:
        zoneinfo.ZoneInfo(zone)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return None
    return zone


def edge_location(headers: Mapping[str, str], ip: str | None) -> dict[str, Any]:
    """Cloudflare's "visitor location headers", **coordinates excepted** (F4.AC3). Shown
    beside a visit; never a candidate of the inference engine (ADR-0034)."""
    out: dict[str, Any] = {}
    for key, header in (
        ("city", "cf-ipcity"),
        ("region", "cf-region"),
        ("region_code", "cf-region-code"),
    ):
        raw = headers.get(header)
        if raw and (value := _text(_utf8(raw), ip)):
            out[key] = value
    return out


# ---------------------------------------------------------------------------
# The whole object
# ---------------------------------------------------------------------------


def collect(
    *,
    user_agent: str | None,
    headers: Mapping[str, str],
    client_ip: str | None,
    edge_verified: bool,
) -> dict[str, Any] | None:
    """Every hint the request carries, each with its source; ``None`` when there is none.

    ``headers`` are lower-cased names. Cloudflare's are read only when ``edge_verified``
    -- an unverified ``cf-timezone`` is a visitor choosing their own (F13.AC6).
    """
    out: dict[str, Any] = {}
    sources: dict[str, str] = {}
    ua = user_agent or ""

    if (found := _in_app(ua, client_ip)) is not None:
        fields, source = found
        out["app"] = {k: v for k, v in fields["app"].items() if v}
        sources["app"] = source
        model = fields.get("model")
        vendor = fields.get("vendor")
        if model:
            device: dict[str, Any] = {"model": model}
            if model in IPHONES:
                device["name"] = IPHONES[model][0]
                device["vendor"] = "Apple"
            elif vendor:
                device["vendor"] = vendor
            out["device"] = device
            sources["device"] = source
        if os := fields.get("os"):
            out["os"] = os
            sources["os"] = source
        if locale := fields.get("locale"):
            out["locale"] = locale
            sources["locale"] = source
        if screen := fields.get("screen"):
            out["screen"] = screen
            sources["screen"] = source
        elif model in IPHONES:
            # The model is named but the screen is not (Facebook on iOS).
            _, width, height, ratio = IPHONES[model]
            out["screen"] = {"w": width, "h": height, "dpr": ratio}
            sources["screen"] = "ua.model_table"
        elif isinstance(scale := fields.get("scale"), float) and 0 < scale <= 8:
            # A scale with no resolution and no known model: the ratio alone.
            out["screen"] = {"dpr": scale}
            sources["screen"] = source
    elif (match := _ANDROID_MODEL.search(ua)) is not None:
        model = match.group(1).strip()
        # Chrome's reduced user agent says "K" for every device; a WebView keeps the model.
        if model and model not in {"K", "wv"} and (cleaned := _text(model, client_ip)):
            out["device"] = {"model": cleaned}
            sources["device"] = "ua.android"

    hints = client_hints(headers, client_ip)
    if hints:
        out["ch"] = hints
        if "device" not in out and (model := hints.get("model")):
            out["device"] = {"model": model}
            sources["device"] = "client-hints"

    langs = languages(headers.get("accept-language"))
    if langs:
        out["languages"] = langs
        sources["languages"] = "accept-language"
        if "locale" not in out:
            out["locale"] = langs[0]
            sources["locale"] = "accept-language"

    if edge_verified:
        if zone := _timezone(headers.get("cf-timezone")):
            out["timezone"] = zone
            sources["timezone"] = "cf-timezone"
        if edge := edge_location(headers, client_ip):
            out["edge"] = edge
            sources["edge"] = "cf-location"

    if not out:
        return None
    return {"v": HINTS_VERSION, **out, "sources": sources}


def from_later_request(headers: Mapping[str, str], client_ip: str | None) -> dict[str, Any]:
    """What the page's own ``POST /r`` adds: Client Hints the capture response asked for
    with ``Accept-CH`` -- the model above all. Merged into ``server_hints``."""
    hints = client_hints(headers, client_ip)
    return {"ch_followup": hints} if hints else {}
