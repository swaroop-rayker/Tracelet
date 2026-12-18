"""The two Cloudflare hosts in the application (ADR-0033, ADR-0038).

* share URLs name the link host, message links the dashboard host;
* CSRF accepts every dashboard host and compares origins whole (ERRORS E94);
* the link host reaches the capture surface and nothing else, whatever Caddy routes.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr, ValidationError
from starlette.requests import Request

from tracelet.auth import csrf
from tracelet.config import Settings
from tracelet.errors import CsrfInvalid
from tracelet.middleware import HostGateMiddleware, link_host_allows

# --- settings ---------------------------------------------------------------------


def test_without_the_new_hosts_everything_is_the_site_address() -> None:
    settings = Settings(site_address="tracelet.example.com")
    assert settings.link_base_url == "https://tracelet.example.com/r"
    assert settings.dashboard_base_url == "https://tracelet.example.com"
    assert settings.dashboard_hosts == frozenset({"tracelet.example.com"})
    assert settings.own_hosts == frozenset({"tracelet.example.com"})


def test_share_urls_use_the_link_host_and_messages_the_dashboard_host() -> None:
    settings = Settings(
        site_address="tracelet.soliton.in",
        link_host="go.soliton.in",
        dashboard_host="tracelet.soliton.in",
    )
    assert settings.link_base_url == "https://go.soliton.in"
    assert settings.dashboard_base_url == "https://tracelet.soliton.in"
    # ADR-0038: one dashboard origin, the Cloudflare-proxied one.
    assert settings.dashboard_hosts == frozenset({"tracelet.soliton.in"})
    assert settings.own_hosts == frozenset({"go.soliton.in", "tracelet.soliton.in"})


@pytest.mark.parametrize(
    "value", ["https://go.soliton.in", "go.soliton.in:443", "go.soliton.in/r", "*.soliton.in", "x"]
)
def test_a_host_setting_is_a_bare_host_name(value: str) -> None:
    with pytest.raises(ValidationError, match="not a host name"):
        Settings(link_host=value)


def test_host_settings_are_normalised() -> None:
    assert Settings(link_host=" Go.Soliton.IN. ").link_host == "go.soliton.in"


_PRODUCTION = {
    "env": "production",
    "session_secret": SecretStr("s" * 64),
    "pepper_stable": SecretStr("a" * 64),
    "pepper_rotating": SecretStr("b" * 64),
    "pepper_fp": SecretStr("c" * 64),
    "database_url": SecretStr("postgresql+asyncpg://tracelet_app:x1@db:5432/tracelet"),
    "migrate_database_url": SecretStr("postgresql+psycopg://tracelet_migrate:x2@db:5432/tracelet"),
    "site_address": "tracelet.soliton.in",
    # A developer's .env may set the development tunnel, which production refuses.
    "dev_trusted_tunnel": None,
}


def test_production_refuses_one_host_for_links_and_the_dashboard() -> None:
    with pytest.raises(ValidationError, match="must not serve the dashboard"):
        Settings.model_validate(
            {
                **_PRODUCTION,
                "site_address": "x.soliton.in",
                "link_host": "x.soliton.in",
                "dashboard_host": "x.soliton.in",
            }
        )


def test_production_refuses_a_site_address_caddy_does_not_serve() -> None:
    """ADR-0038: with the dashboard host set, Caddy serves no main site."""
    with pytest.raises(ValidationError, match="must equal TRACELET_DASHBOARD_HOST"):
        Settings.model_validate(
            {
                **_PRODUCTION,
                "site_address": "tracelet.duckdns.org",
                "dashboard_host": "tracelet.soliton.in",
            }
        )
    Settings.model_validate(
        {**_PRODUCTION, "link_host": "go.soliton.in", "dashboard_host": "tracelet.soliton.in"}
    )


# --- CSRF origins (F8.AC11, ERRORS E94) -------------------------------------------


def _request(headers: dict[str, str], method: str = "POST") -> Request:
    return Request(
        {
            "type": "http",
            "method": method,
            "path": "/api/v1/links",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        }
    )


HOSTS = frozenset({"tracelet.example.com", "tracelet.soliton.in"})


@pytest.mark.parametrize("origin", ["https://tracelet.example.com", "https://tracelet.soliton.in"])
def test_every_dashboard_host_is_an_accepted_origin(origin: str) -> None:
    csrf.verify(_request({"Origin": origin, "X-CSRF-Token": "t"}), csrf_secret="t", hosts=HOSTS)


@pytest.mark.parametrize(
    "origin", ["https://go.soliton.in", "http://tracelet.soliton.in", "https://evil.example"]
)
def test_other_origins_are_refused(origin: str) -> None:
    with pytest.raises(CsrfInvalid):
        csrf.verify(_request({"Origin": origin, "X-CSRF-Token": "t"}), csrf_secret="t", hosts=HOSTS)


def test_a_referer_is_compared_by_origin_not_by_prefix() -> None:
    """E94: ``https://tracelet.soliton.in.evil.example/`` starts with the real origin."""
    forged = _request(
        {"Referer": "https://tracelet.soliton.in.evil.example/settings", "X-CSRF-Token": "t"}
    )
    with pytest.raises(CsrfInvalid):
        csrf.verify(forged, csrf_secret="t", hosts=HOSTS)
    genuine = _request({"Referer": "https://tracelet.soliton.in/settings", "X-CSRF-Token": "t"})
    csrf.verify(genuine, csrf_secret="t", hosts=HOSTS)


def test_safe_methods_need_no_token() -> None:
    csrf.verify(_request({}, method="GET"), csrf_secret="t", hosts=HOSTS)


# --- the host gate ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "allowed"),
    [
        ("/r", True),
        ("/r/", True),
        ("/r/ig-bio", True),
        ("/r/h/token", True),
        ("/privacy", True),
        ("/api/v1/auth/me", False),
        ("/api/v1/s/nonce", False),
        ("/healthz", False),
        ("/rogue", False),
        ("/", False),
    ],
)
def test_the_link_host_allows_the_capture_surface_only(path: str, allowed: bool) -> None:
    assert link_host_allows(path) is allowed


def _gated_app() -> AsyncClient:
    inner = FastAPI()

    @inner.get("/api/v1/auth/me")
    async def me() -> dict[str, str]:
        return {"ok": "admin"}

    @inner.get("/r/{slug}")
    async def capture(slug: str) -> dict[str, str]:
        return {"slug": slug}

    inner.add_middleware(HostGateMiddleware, link_host="go.soliton.in")
    return AsyncClient(transport=ASGITransport(app=inner), base_url="https://go.soliton.in")


async def test_the_admin_api_is_not_found_on_the_link_host() -> None:
    async with _gated_app() as client:
        refused = await client.get("/api/v1/auth/me", headers={"Host": "go.soliton.in"})
        assert refused.status_code == 404
        assert refused.text == "Not found"
        # The same path on the dashboard host, and capture on the link host, pass.
        allowed = await client.get("/api/v1/auth/me", headers={"Host": "tracelet.soliton.in"})
        assert allowed.json() == {"ok": "admin"}
        capture = await client.get("/r/ig-bio", headers={"Host": "GO.soliton.in:443"})
        assert capture.json() == {"slug": "ig-bio"}
