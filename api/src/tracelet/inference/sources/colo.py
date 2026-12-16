"""S8 -- the Cloudflare edge that served the request (ARCHITECTURE section 3).

Server-side, so it survives the in-app webview where every client signal may be lost.
It is the nearest PoP *by routing*, which is a metro hint rather than a location: a Jio
visitor in Pune may well be served from Mumbai (RISKS R1). The priors in ``config`` say
so -- strong on the country, weak on the city.

**Only when the edge is in the visitor's country** (ADR-0040). On Cloudflare's free plan
several Indian ISPs are routed to Singapore (measured 2026-12-15: ``colo=SIN``,
``loc=IN``), and the edge would then vote SG with the country prior of 0.85 against every
database. Cloudflare's own geolocation of the visitor, ``CF-IPCountry`` (``cf_country``),
decides: a different country means the edge says where the route went, not where the
visitor is, and the source produces nothing. Unknown (``XX``) or absent, the edge is used
as before.

``visits.cf_colo`` is only ever set from a verified Cloudflare peer (F13.AC6), so this
source cannot be steered by a forged ``CF-Ray`` header. On the free-subdomain path there
is no Cloudflare and no colo (ADR-0012), and the source is simply empty.
"""

from __future__ import annotations

import json
from functools import cache
from importlib import resources
from typing import Any

from tracelet.inference.sources import SourceEmpty, SourceInput
from tracelet.inference.types import Candidate, GeoLevel, InferenceSource


@cache
def colos() -> dict[str, dict[str, Any]]:
    raw: dict[str, Any] = json.loads(
        resources.files("tracelet.inference.data").joinpath("cf_colos.json").read_text()
    )
    table: dict[str, dict[str, Any]] = raw["colos"]
    return table


def routed_abroad(edge_country: str, visitor_country: str | None) -> bool:
    """True when Cloudflare places the visitor in another country than its edge."""
    if visitor_country is None:
        return False
    visitor = visitor_country.strip().upper()
    if visitor in {"", "XX"}:
        return False
    return visitor != edge_country.upper()


async def produce(inp: SourceInput) -> list[Candidate]:
    if not inp.cf_colo:
        raise SourceEmpty("no_cloudflare_edge")
    code = inp.cf_colo.strip().upper()
    entry = colos().get(code)
    if entry is None:
        raise SourceEmpty("edge_not_in_table", colo=code)
    if routed_abroad(entry["country"], inp.cf_country):
        raise SourceEmpty(
            "edge_outside_visitor_country",
            colo=code,
            edge_country=str(entry["country"]),
            visitor_country=str(inp.cf_country).strip().upper(),
        )
    return [
        Candidate(
            source=InferenceSource.CF_COLO,
            level=GeoLevel.CITY,
            country_code=entry["country"],
            admin1=entry["admin1"],
            city=entry["city"],
            lat=entry["lat"],
            lng=entry["lng"],
            evidence={"colo": code},
        )
    ]
