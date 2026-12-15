"""The Visits page's two sections (ADR-0037), against the real database.

* ``audience=people``: every classification but the automated ones, plus a ``datacenter``
  visit whose device (``fingerprint_id``) was classified ``human`` on another visit and that
  scores within the human ceilings -- a person behind a VPN;
* ``audience=automated``: the rest of the automated traffic, AI agents named;
* no audience: exactly what the list returned before.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import update

from tests.integration import capture_helpers as ch
from tests.integration.helpers import SignedIn
from tracelet.capture.models import Classification, Link, Visit, VisitStage
from tracelet.db.engine import session_scope

pytestmark = pytest.mark.integration

VISITS = "/api/v1/visits"
DEVICE = b"\x11" * 16
OTHER_DEVICE = b"\x22" * 16
AI_AGENT_UA = (
    "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; ChatGPT-User/1.0; "
    "+https://openai.com/bot)"
)
_peer = iter(range(1, 250))


async def _shaped(client: AsyncClient, link: Link, ua: str = ch.CHROME_UA, **values: Any) -> str:
    await ch.visit(client, link.slug, ua=ua, peer=f"198.51.100.{next(_peer)}")
    visit = await ch.latest_visit(link.id)
    if values:
        values.setdefault("stage", VisitStage.ENRICHED)
        values.setdefault("finalized_at", dt.datetime.now(dt.UTC))
        values.setdefault("inferred_at", dt.datetime.now(dt.UTC))
        async with session_scope() as db:
            await db.execute(update(Visit).where(Visit.id == visit.id).values(**values))
    return str(visit.id)


@pytest.fixture
async def population(db_client: AsyncClient) -> dict[str, str]:
    link = await ch.create_link()
    return {
        "link": str(link.id),
        "person": await _shaped(
            db_client,
            link,
            classification=Classification.HUMAN,
            fingerprint_id=DEVICE,
            bot_score=5,
            spoof_score=0,
        ),
        "person_on_vpn": await _shaped(
            db_client,
            link,
            classification=Classification.DATACENTER,
            fingerprint_id=DEVICE,
            bot_score=10,
            spoof_score=5,
            asn_org="M247 Europe SRL",
            is_datacenter=True,
        ),
        "hosting": await _shaped(
            db_client,
            link,
            classification=Classification.DATACENTER,
            fingerprint_id=OTHER_DEVICE,
            bot_score=10,
            spoof_score=0,
            asn_org="Amazon.com, Inc.",
            is_datacenter=True,
        ),
        "scripted_on_vpn": await _shaped(
            db_client,
            link,
            classification=Classification.DATACENTER,
            fingerprint_id=DEVICE,
            bot_score=40,
            spoof_score=0,
            asn_org="M247 Europe SRL",
            is_datacenter=True,
        ),
        "undecided": await _shaped(db_client, link, classification=Classification.UNKNOWN),
        "ai_agent": await _shaped(db_client, link, ua=AI_AGENT_UA),
    }


async def _listed(owner: SignedIn, **params: str) -> dict[str, dict[str, Any]]:
    response = await owner.client.get(VISITS, params={"limit": "50", **params})
    assert response.status_code == 200, response.text
    return {item["id"]: item for item in response.json()["items"]}


async def test_without_an_audience_the_list_is_unchanged(
    owner: SignedIn, population: dict[str, str]
) -> None:
    listed = await _listed(owner, link_id=population["link"])
    assert set(listed) == {population["person"], population["undecided"]}


async def test_people_include_a_person_seen_through_a_vpn(
    owner: SignedIn, population: dict[str, str]
) -> None:
    listed = await _listed(owner, link_id=population["link"], audience="people")
    assert set(listed) == {
        population["person"],
        population["person_on_vpn"],
        population["undecided"],
    }
    linked = listed[population["person_on_vpn"]]
    assert linked["vpn_person"] is True
    # Still classified as it is: never notified, location still abstains (ADR-0037).
    assert linked["classification"] == "datacenter"
    assert listed[population["person"]]["vpn_person"] is False


async def test_automated_traffic_is_the_rest_with_what_made_it_automated(
    owner: SignedIn, population: dict[str, str]
) -> None:
    listed = await _listed(owner, link_id=population["link"], audience="automated")
    assert set(listed) == {
        population["hosting"],
        population["scripted_on_vpn"],
        population["ai_agent"],
    }
    assert listed[population["ai_agent"]]["classification"] == "crawler"
    assert listed[population["ai_agent"]]["automation"] == {"kind": "ai_agent", "name": "openai"}
    assert listed[population["hosting"]]["automation"] == {
        "kind": "hosting",
        "name": "Amazon.com, Inc.",
    }
    # Same device as the person, but scoring above the human ceiling: not linked.
    assert listed[population["scripted_on_vpn"]]["vpn_person"] is False


async def test_a_classification_still_narrows_an_audience(
    owner: SignedIn, population: dict[str, str]
) -> None:
    crawlers = await _listed(
        owner, link_id=population["link"], audience="automated", classification="crawler"
    )
    assert set(crawlers) == {population["ai_agent"]}
    vpn_people = await _listed(
        owner, link_id=population["link"], audience="people", classification="datacenter"
    )
    assert set(vpn_people) == {population["person_on_vpn"]}


async def test_the_export_carries_the_new_columns(
    owner: SignedIn, population: dict[str, str]
) -> None:
    response = await owner.client.get(
        f"{VISITS}/export",
        params={"link_id": population["link"], "audience": "people", "format": "csv"},
    )
    assert response.status_code == 200
    rows = list(csv.DictReader(io.StringIO(response.text)))
    by_id = {row["id"]: row for row in rows}
    assert by_id[population["person_on_vpn"]]["vpn_person"] == "true"
    assert by_id[population["person"]]["vpn_person"] == "false"
    assert {"screen_source", "device_model", "capture_mode", "vpn_person"} <= set(rows[0])


async def test_an_unknown_audience_is_a_422(owner: SignedIn) -> None:
    response = await owner.client.get(VISITS, params={"audience": "robots"})
    assert response.status_code == 422


async def test_the_detail_says_vpn_person_too(owner: SignedIn, population: dict[str, str]) -> None:
    detail = (await owner.client.get(f"{VISITS}/{population['person_on_vpn']}")).json()
    assert detail["vpn_person"] is True
    other = uuid.UUID(population["hosting"])
    assert (await owner.client.get(f"{VISITS}/{other}")).json()["vpn_person"] is False
