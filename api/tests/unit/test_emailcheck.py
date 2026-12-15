"""Checking an address before an account is made for it (ADR-0035, decision 2).

Shape, throwaway services, likely typos, and DNS at any depth of subdomain -- the domain
must exist, must not refuse mail with a null MX, and must have somewhere to deliver. DNS
is substituted here: the suite must not depend on the internet.
"""

from __future__ import annotations

from collections.abc import Iterator

import dns.exception
import pytest
from pydantic import SecretStr

from tracelet.auth import emailcheck
from tracelet.config import Settings
from tracelet.errors import ValidationFailed

ZONE: dict[tuple[str, str], list[str] | None] = {
    ("gmail.com", "MX"): ["5 gmail-smtp-in.l.google.com."],
    ("mail.dept.example.co.in", "MX"): ["10 mx.dept.example.co.in."],
    ("example.com", "MX"): ["0 ."],
    ("no-mx.example.org", "MX"): [],
    ("no-mx.example.org", "A"): ["93.184.215.14"],
    ("nothing.example.org", "MX"): [],
    ("nothing.example.org", "A"): [],
    ("nothing.example.org", "AAAA"): [],
}


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    async def lookup(name: str, rdtype: str) -> list[str]:
        if name == "flaky.example.net":
            raise dns.exception.Timeout
        if (name, rdtype) not in ZONE and not any(n == name for n, _ in ZONE):
            raise emailcheck.NoSuchDomain(name)
        records = ZONE.get((name, rdtype))
        if not records:
            raise emailcheck.NoRecords(name)
        return records

    monkeypatch.setattr(emailcheck, "lookup", lookup)
    yield


DEV = Settings(env="development")
PROD = Settings(
    env="production",
    session_secret=SecretStr("s" * 64),
    pepper_stable=SecretStr("a" * 64),
    pepper_rotating=SecretStr("b" * 64),
    pepper_fp=SecretStr("c" * 64),
    database_url=SecretStr("postgresql+asyncpg://tracelet_app:x1@db:5432/tracelet"),
    migrate_database_url=SecretStr("postgresql+psycopg://tracelet_migrate:x2@db:5432/tracelet"),
    site_address="tracelet.duckdns.org",
    # A developer's .env may set the development tunnel, which production refuses.
    dev_trusted_tunnel=None,
)


async def _code(
    address: str, settings: Settings = PROD, *, confirm_domain: bool = False
) -> str | None:
    try:
        await emailcheck.check_address(address, settings=settings, confirm_domain=confirm_domain)
    except ValidationFailed as caught:
        return caught.errors[0].code
    return None


@pytest.mark.parametrize(
    "address", ["plainaddress", "two@@ats.com", "a@b", "spaces in@gmail.com", '"quoted"@gmail.com']
)
async def test_a_malformed_address_is_refused(address: str) -> None:
    assert await _code(address) == "INVALID_EMAIL"


async def test_a_good_address_is_normalised_and_verified() -> None:
    checked = await emailcheck.check_address("  Owner.Name@GMAIL.com ", settings=PROD)
    assert checked.address == "owner.name@gmail.com"
    assert checked.dns == "verified"


async def test_any_depth_of_subdomain_is_accepted_when_it_receives_mail() -> None:
    checked = await emailcheck.check_address("ops@mail.dept.example.co.in", settings=PROD)
    assert checked.domain == "mail.dept.example.co.in"
    assert checked.dns == "verified"


async def test_a_domain_that_does_not_exist_is_refused() -> None:
    assert await _code("someone@does-not-exist-anywhere.in") == "DOMAIN_NOT_FOUND"


async def test_a_null_mx_domain_refuses_mail() -> None:
    """RFC 7505: example.com publishes "0 ." -- it accepts no email."""
    assert await _code("someone@example.com") == "DOMAIN_REFUSES_MAIL"


async def test_an_address_record_is_an_implicit_mx() -> None:
    """RFC 5321 section 5.1: no MX, but an A record, still delivers."""
    assert await _code("someone@no-mx.example.org") is None


async def test_a_domain_with_nowhere_to_deliver_is_refused() -> None:
    assert await _code("someone@nothing.example.org") == "NO_MAIL_SERVER"


async def test_a_resolver_that_cannot_answer_blocks_nothing() -> None:
    checked = await emailcheck.check_address("someone@flaky.example.net", settings=PROD)
    assert checked.dns == "unverified"


@pytest.mark.parametrize("address", ["x@mailinator.com", "x@inbox.yopmail.com"])
async def test_a_throwaway_service_is_refused(address: str) -> None:
    assert await _code(address) == "DISPOSABLE_DOMAIN"


async def test_a_likely_typo_is_questioned_with_a_suggestion() -> None:
    with pytest.raises(ValidationFailed) as caught:
        await emailcheck.check_address("owner@gmial.com", settings=PROD)
    error = caught.value.errors[0]
    assert error.code == "LIKELY_TYPO"
    assert "owner@gmail.com" in error.message
    assert emailcheck.suggestion("hotmial.com") == "hotmail.com"
    assert emailcheck.suggestion("gmail.com") is None
    assert emailcheck.suggestion("soliton.in") is None


async def test_the_owner_can_confirm_a_questioned_domain() -> None:
    """The check then goes on to DNS, which decides for itself."""
    assert await _code("owner@gmial.com", confirm_domain=True) == "DOMAIN_NOT_FOUND"


async def test_test_domains_only_in_development() -> None:
    assert await _code("qa@example.test") == "INVALID_EMAIL"
    checked = await emailcheck.check_address("qa@example.test", settings=DEV)
    assert checked.dns == "skipped"


async def test_dns_checks_can_be_switched_off() -> None:
    quiet = PROD.model_copy(update={"email_dns_check": False})
    checked = await emailcheck.check_address("someone@nothing.example.org", settings=quiet)
    assert checked.dns == "skipped"
