"""Checking an address before an account is made for it (ADR-0035, decision 2).

What can be known about an address without writing to it, in order:

1. **Shape.** RFC 5321/5322 by ``email-validator``: dot-atom local parts (no quoted local
   parts, no IP-literal domains), IDNA 2008 for internationalised domains, the length
   limits in octets. Special-use domains (``.test``, ``.invalid``, ``.localhost`` ...) are
   refused in production and allowed in development, where the test suite lives on
   ``example.test``.
2. **A throwaway service** (``DISPOSABLE_DOMAIN``), or a subdomain of one.
3. **A near-miss of a common mail domain** (``LIKELY_TYPO``: ``gmial.com``), with the
   suggestion. The owner may override it: ``confirm_domain``.
4. **DNS**, any depth of subdomain: the domain must exist (``DOMAIN_NOT_FOUND``), must not
   publish a null MX -- RFC 7505, "this domain accepts no mail" (``DOMAIN_REFUSES_MAIL``) --
   and must have an MX, or failing that an A or AAAA record, which RFC 5321 section 5.1
   treats as an implicit MX (``NO_MAIL_SERVER``). A resolver that cannot answer does not
   block anything: the result says the domain is unverified.

What cannot be known this way is whether the **mailbox** exists. Asking the mail server
(``RCPT TO``) is unreliable -- catch-all domains say yes to everything, greylisting says no
-- and impossible here: GCP blocks outbound port 25. The verification link, and the
provider's bounce report afterwards, are what settle it (ADR-0035, decisions 3 and 4).
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import cache
from importlib import resources
from typing import Final, Literal

import dns.asyncresolver
import dns.exception
import dns.resolver
import structlog
from email_validator import EmailNotValidError, validate_email

from tracelet.config import Settings
from tracelet.errors import FieldError, ValidationFailed

log = structlog.get_logger(__name__)

DNS_LIFETIME_S: Final = 3.0
# Never checked against DNS: reserved for documentation and testing (RFC 2606, RFC 6761).
_RESERVED_SUFFIXES: Final = (".test", ".example", ".invalid", ".localhost", ".local")

DnsState = Literal["verified", "unverified", "skipped"]


@dataclass(frozen=True, slots=True)
class CheckedAddress:
    address: str
    domain: str
    dns: DnsState


@cache
def _domains() -> tuple[frozenset[str], tuple[str, ...]]:
    raw = resources.files("tracelet.auth").joinpath("data/mail_domains.json").read_text("utf-8")
    data = json.loads(raw)
    return frozenset(data["disposable"]), tuple(data["common"])


def _distance(a: str, b: str) -> int:
    """Optimal string alignment distance: an adjacent swap (``gmial``) costs one."""
    rows = [list(range(len(b) + 1))]
    for i in range(1, len(a) + 1):
        row = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            row[j] = min(rows[i - 1][j] + 1, row[j - 1] + 1, rows[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                row[j] = min(row[j], rows[i - 2][j - 2] + 1)
        rows.append(row)
    return rows[-1][-1]


def suggestion(domain: str) -> str | None:
    """The common mail domain this one is probably a typo of, or ``None``."""
    _, common = _domains()
    if domain in common:
        return None
    best: tuple[int, str] | None = None
    for candidate in common:
        allowed = 1 if len(candidate) < 10 else 2
        distance = _distance(domain, candidate)
        if 0 < distance <= allowed and (best is None or distance < best[0]):
            best = (distance, candidate)
    return best[1] if best else None


def is_disposable(domain: str) -> bool:
    disposable, _ = _domains()
    labels = domain.split(".")
    return any(".".join(labels[i:]) in disposable for i in range(len(labels) - 1))


# ---------------------------------------------------------------------------
# DNS
# ---------------------------------------------------------------------------

# Module-level so a test can substitute it: the suite must not depend on the internet.
Lookup = Callable[[str, str], Awaitable[list[str]]]


class NoSuchDomain(Exception):  # noqa: N818 - an answer, not a failure
    pass


class NoRecords(Exception):  # noqa: N818 - an answer, not a failure
    pass


async def _system_lookup(name: str, rdtype: str) -> list[str]:
    resolver = dns.asyncresolver.Resolver()
    resolver.lifetime = DNS_LIFETIME_S
    try:
        answer = await resolver.resolve(name, rdtype)
    except dns.resolver.NXDOMAIN as exc:
        raise NoSuchDomain(name) from exc
    except dns.resolver.NoAnswer as exc:
        raise NoRecords(name) from exc
    return [record.to_text() for record in answer]


lookup: Lookup = _system_lookup


async def mail_domain_state(domain: str) -> tuple[DnsState, str | None]:
    """``("verified", None)``, ``("unverified", None)`` when DNS cannot say, or a failure
    code: ``DOMAIN_NOT_FOUND``, ``DOMAIN_REFUSES_MAIL``, ``NO_MAIL_SERVER``."""
    try:
        try:
            exchanges = await lookup(domain, "MX")
        except NoRecords:
            exchanges = []
        if exchanges:
            # "0 ." -- RFC 7505's null MX: the domain says it receives no mail at all.
            targets = [record.split()[-1].rstrip(".") for record in exchanges]
            if len(targets) == 1 and targets[0] == "":
                return "verified", "DOMAIN_REFUSES_MAIL"
            return "verified", None
        for rdtype in ("A", "AAAA"):
            try:
                if await lookup(domain, rdtype):
                    return "verified", None
            except NoRecords:
                continue
        return "verified", "NO_MAIL_SERVER"
    except NoSuchDomain:
        return "verified", "DOMAIN_NOT_FOUND"
    except (dns.exception.DNSException, OSError, TimeoutError) as exc:
        # SERVFAIL, a timeout, no nameserver: DNS could not say. Never a reason to refuse.
        log.info("email_dns_unanswered", error_type=type(exc).__name__)
        return "unverified", None


_MESSAGES: Final[dict[str, str]] = {
    "DOMAIN_NOT_FOUND": "That domain does not exist. Check the part after the @.",
    "DOMAIN_REFUSES_MAIL": "That domain says it accepts no email.",
    "NO_MAIL_SERVER": "That domain has no mail server, so nothing could be delivered to it.",
    "DISPOSABLE_DOMAIN": "Use a lasting address, not a throwaway inbox service.",
}


def _refuse(field: str, code: str, message: str) -> ValidationFailed:
    return ValidationFailed(
        "The email address cannot be used.",
        errors=[FieldError(field=field, code=code, message=message)],
    )


async def check_address(
    raw: str, *, settings: Settings, confirm_domain: bool = False, field: str = "email"
) -> CheckedAddress:
    """Every check in the module docstring, or a field-level 422 naming the first failure."""
    production = settings.is_production
    try:
        result = validate_email(
            raw.strip(),
            check_deliverability=False,
            allow_smtputf8=False,
            allow_quoted_local=False,
            allow_domain_literal=False,
            allow_display_name=False,
            globally_deliverable=production,
            test_environment=not production,
        )
    except EmailNotValidError as exc:
        raise _refuse(field, "INVALID_EMAIL", str(exc)) from exc

    # The column is citext: normalise the whole address the way it will be compared.
    address = result.normalized.lower()
    domain = result.ascii_domain.lower()

    if is_disposable(domain):
        raise _refuse(field, "DISPOSABLE_DOMAIN", _MESSAGES["DISPOSABLE_DOMAIN"])
    if not confirm_domain and (better := suggestion(domain)) is not None:
        local = address.rsplit("@", 1)[0]
        raise _refuse(
            field,
            "LIKELY_TYPO",
            f"Did you mean {local}@{better}? If {domain} is right, confirm it.",
        )

    if not settings.email_dns_check or domain.endswith(_RESERVED_SUFFIXES):
        return CheckedAddress(address=address, domain=domain, dns="skipped")
    state, failure = await mail_domain_state(domain)
    if failure is not None:
        raise _refuse(field, failure, _MESSAGES[failure])
    return CheckedAddress(address=address, domain=domain, dns=state)
