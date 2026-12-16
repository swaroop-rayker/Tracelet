"""S8, the Cloudflare edge, stands down when routed abroad (ADR-0040, RISKS R1)."""

from __future__ import annotations

import pytest

from tracelet.inference.sources import SourceEmpty, SourceInput
from tracelet.inference.sources.colo import produce, routed_abroad


async def test_an_indian_visitor_served_from_singapore_gets_no_edge_candidate() -> None:
    """2026-12-15, the owner's PC: ``colo=SIN``, ``loc=IN``. The edge must not vote SG,
    and the derivation trail says why."""
    with pytest.raises(SourceEmpty) as raised:
        await produce(SourceInput(ip=None, cf_colo="SIN", cf_country="IN"))
    assert raised.value.reason == "edge_outside_visitor_country"
    assert raised.value.detail == {"colo": "SIN", "edge_country": "SG", "visitor_country": "IN"}


async def test_no_edge_and_an_unknown_edge_say_so() -> None:
    with pytest.raises(SourceEmpty, match="no_cloudflare_edge"):
        await produce(SourceInput(ip=None))
    with pytest.raises(SourceEmpty, match="edge_not_in_table"):
        await produce(SourceInput(ip=None, cf_colo="ZZZ", cf_country="IN"))


async def test_an_edge_in_the_visitors_country_still_counts() -> None:
    [candidate] = await produce(SourceInput(ip=None, cf_colo="BOM", cf_country="IN"))
    assert (candidate.country_code, candidate.city) == ("IN", "Mumbai")


@pytest.mark.parametrize("country", [None, "", "XX", "xx"])
async def test_an_unknown_visitor_country_keeps_the_old_behaviour(country: str | None) -> None:
    [candidate] = await produce(SourceInput(ip=None, cf_colo="SIN", cf_country=country))
    assert candidate.country_code == "SG"


@pytest.mark.parametrize(
    ("edge", "visitor", "abroad"),
    [("IN", "IN", False), ("SG", "IN", True), ("SG", "in", True), ("IN", "T1", True)],
)
def test_routed_abroad(edge: str, visitor: str, abroad: bool) -> None:
    """``T1`` is Cloudflare's code for Tor: no country, so no edge vote either."""
    assert routed_abroad(edge, visitor) is abroad
