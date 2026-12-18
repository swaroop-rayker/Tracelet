"""The edge configuration's Cloudflare ranges and host split (ADR-0033).

Caddy cannot import Python, so the published Cloudflare ranges live in three places: the
Caddyfile's ``trusted_proxies`` (Caddy's own idea of the client, for its log), the
``cloudflare`` edge profile's gate (only Cloudflare may use the soliton.in names) and
``net.CLOUDFLARE_RANGES`` (what the application believes, F13.AC6). If one is updated and
another is not, a range is trusted in one layer and not the next -- quietly. This test
fails instead.

It also pins the two structural promises of the link host: it imports the capture-only
snippet, never the full application, and its Cloudflare gate comes first.
"""

from __future__ import annotations

import ipaddress
import os
import re
from pathlib import Path

import pytest

from tracelet.capture.links_router import RESERVED_SLUGS
from tracelet.net import CLOUDFLARE_RANGES


def _repo_root() -> Path:
    """The checkout in CI; ``/repo`` in the api-tools container, which mounts the edge
    files there (docker-compose.yml)."""
    candidates = [
        Path(os.environ["TRACELET_REPO_ROOT"]) if "TRACELET_REPO_ROOT" in os.environ else None,
        Path(__file__).resolve().parents[3],
        Path("/repo"),
    ]
    for candidate in candidates:
        if candidate is not None and (candidate / "Caddyfile").is_file():
            return candidate
    pytest.fail("Caddyfile not found: run from the checkout, or mount it at /repo.")


ROOT = _repo_root()
CADDYFILE = (ROOT / "Caddyfile").read_text(encoding="utf-8")
CLOUDFLARE_PROFILE = (ROOT / "caddy" / "edge" / "cloudflare.caddy").read_text(encoding="utf-8")
DIRECT_PROFILE = (ROOT / "caddy" / "edge" / "direct.caddy").read_text(encoding="utf-8")
EXPECTED = {str(network) for network in CLOUDFLARE_RANGES}


def _ranges(line: str) -> set[str]:
    return {
        str(ipaddress.ip_network(token))
        for token in line.split()
        if re.fullmatch(r"[0-9a-fA-F:.]+/\d+", token)
    }


def test_trusted_proxies_are_exactly_the_cloudflare_ranges() -> None:
    line = next(raw for raw in CADDYFILE.splitlines() if raw.strip().startswith("trusted_proxies"))
    assert "private_ranges" in line  # the Docker gateway and the dev tunnel (ADR-0025)
    assert _ranges(line) == EXPECTED


def test_the_link_host_gate_names_exactly_the_cloudflare_ranges() -> None:
    line = next(
        raw for raw in CLOUDFLARE_PROFILE.splitlines() if raw.strip().startswith("not remote_ip")
    )
    assert "private_ranges" in line  # `curl --resolve ...:127.0.0.1` on the VM
    assert _ranges(line) == EXPECTED


def _site_block(text: str, address: str) -> str:
    """The block opened by ``address {`` -- counted from that brace, because an address
    such as ``{$TRACELET_LINK_HOST:go.invalid}`` has braces of its own."""
    start = text.index(address + " {")
    depth = 0
    for index in range(start + len(address), len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    raise AssertionError(f"unterminated site block {address}")


def test_the_link_host_serves_capture_only_behind_the_gate() -> None:
    block = _site_block(CLOUDFLARE_PROFILE, "{$TRACELET_LINK_HOST:go.invalid}")
    assert "import capture_only" in block
    assert "import full_app" not in block
    # The gate is a handle block too; imported first, it is the first one evaluated.
    assert block.index("import cloudflare_gate") < block.index("import capture_only")
    assert "tls /etc/caddy/origin/origin.pem /etc/caddy/origin/origin.key" in block


def test_the_dashboard_host_serves_the_app_behind_the_gate() -> None:
    block = _site_block(CLOUDFLARE_PROFILE, "{$TRACELET_DASHBOARD_HOST:dashboard.invalid}")
    assert block.index("import cloudflare_gate") < block.index("import full_app")
    assert "tls /etc/caddy/origin/origin.pem /etc/caddy/origin/origin.key" in block


def test_the_capture_only_snippet_proxies_nothing_but_capture_and_privacy() -> None:
    snippet = _site_block(CADDYFILE, "(capture_only)")
    proxied = re.findall(r"@\w+ path ([^\n]+)", snippet)
    assert proxied == ["/r /r/*", "/privacy"]
    assert "/api" not in snippet
    assert "file_server" not in snippet.split("import fallback_pages")[0]


def test_clean_links_exist_on_the_link_host_only_and_skip_the_reserved_names() -> None:
    """ADR-0042. Beside the dashboard, ``/{slug}`` would shadow the app's own pages."""
    snippet = _site_block(CADDYFILE, "(capture_only)")
    assert "rewrite @clean /r/{re.clean.1}" in snippet
    assert CADDYFILE.count("@clean {") == 1
    excluded = re.search(r"@clean \{.*?not path ([^\n]+)", snippet, re.DOTALL)
    assert excluded is not None
    assert {name.strip("/") for name in excluded.group(1).split()} == RESERVED_SLUGS


def test_the_fallback_pages_cover_the_address_each_host_uses() -> None:
    """Caddy restores the visitor's own address before its error routes run, so the
    rewrite above does not reach them."""
    assert 'import fallback_pages "/(?:r/)?"' in _site_block(CADDYFILE, "(capture_only)")
    assert 'import fallback_pages "/r/"' in _site_block(CADDYFILE, "(full_app)")


def test_only_the_direct_profile_has_a_main_site() -> None:
    """ADR-0038: under `cloudflare` the origin answers the two proxied hosts and nothing
    else, so the main site lives in `direct` alone."""
    assert "{$TRACELET_SITE_ADDRESS:localhost} {" not in CADDYFILE
    assert "{$TRACELET_SITE_ADDRESS:localhost} {\n\timport full_app\n}" in DIRECT_PROFILE
    assert "TRACELET_SITE_ADDRESS" not in CLOUDFLARE_PROFILE


def test_the_access_log_never_writes_the_peer_address() -> None:
    """Behind Cloudflare the peer is an edge; on the VM's own checks, the Docker gateway."""
    snippet = _site_block(CADDYFILE, "(access_log)")
    assert "request>remote_ip delete" in snippet
    assert "request>client_ip ip_mask" in snippet
    assert "request>headers delete" in snippet


def test_the_access_log_keeps_no_one_time_token() -> None:
    """ERRORS E101. Setup, reset and verification links carry their token in the query,
    and the database keeps only its hash: the log must not keep the token."""
    snippet = _site_block(CADDYFILE, "(access_log)")
    uri_filter = snippet.split("request>uri query {", 1)[1].split("}", 1)[0]
    for key in ("token", "ev", "id"):
        assert f"delete {key}" in uri_filter


def test_no_unfiltered_access_logger_remains() -> None:
    """ERRORS E101. Only the filtered per-site logs may write access lines; the default
    logger wrote a full address for any request that matched neither site."""
    default = CADDYFILE.split("log default {", 1)[1].split("}", 1)[0]
    assert "exclude http.log.access admin.api" in default
