"""Admin passwords: peppered Argon2id hashes and the strength rules (ADR-0036).

**Hashing.** A password is never encrypted -- a password that can be decrypted is a
password one key away from disclosure. It is hashed with Argon2id at the pinned
``m=32 MiB, t=3, p=1`` (CLAUDE.md section 5), and, when ``TRACELET_PASSWORD_PEPPER`` is
set, the input to Argon2 is ``HMAC-SHA256(pepper, label || password)``. The pepper lives
beside ``ip_key``, never in the database or a backup, so the weekly backup the owner
downloads (F12.AC11) is useless for guessing passwords on its own.

``password_params`` records which pepper a hash used -- its identifier, the first 8 hex
characters of the pepper's SHA-256, never the pepper -- so a rotation can verify with the
previous pepper and rehash with the current one at the next sign-in, exactly as a change
of Argon2 parameters already does.

**Strength** (F8.AC17 as extended). On top of the length, the obvious-password list, the
account and site names and the repetition rule in ``service.validate_password``: runs of
sequential or keyboard-adjacent characters, a common base word dressed with digits and
symbols, an estimated strength, and -- by k-anonymity -- Have I Been Pwned's breach corpus.
The same rules, minus the breach check, run as a live meter in the three password forms.
"""

from __future__ import annotations

import hashlib
import hmac
import math
from dataclasses import dataclass
from typing import Any, Final

import httpx
import structlog

from tracelet.config import Settings
from tracelet.crypto.hashing import (
    argon2_parameters,
    hash_password,
    needs_rehash,
    verify_dummy_password,
    verify_password,
)

log = structlog.get_logger(__name__)

_PEPPER_LABEL: Final = b"tracelet.password.v1"

# ---------------------------------------------------------------------------
# Peppers
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Pepper:
    ident: str
    key: bytes

    def __repr__(self) -> str:
        return f"Pepper(ident={self.ident})"


def _pepper(value: str | None) -> Pepper | None:
    if not value:
        return None
    key = value.encode("utf-8")
    return Pepper(ident=hashlib.sha256(key).hexdigest()[:8], key=key)


def peppers(settings: Settings) -> tuple[Pepper | None, Pepper | None]:
    """(current, previous). Either may be absent."""
    current = settings.password_pepper.get_secret_value() if settings.password_pepper else None
    previous = (
        settings.password_pepper_previous.get_secret_value()
        if settings.password_pepper_previous
        else None
    )
    return _pepper(current), _pepper(previous)


def _input(password: str, pepper: Pepper | None) -> str | bytes:
    if pepper is None:
        return password
    return hmac.new(pepper.key, _PEPPER_LABEL + password.encode("utf-8"), hashlib.sha256).digest()


def make_hash(password: str, settings: Settings) -> tuple[str, dict[str, Any]]:
    """The PHC string and the ``password_params`` that describe it."""
    current, _ = peppers(settings)
    params: dict[str, Any] = dict(argon2_parameters())
    if current is not None:
        params["pepper_id"] = current.ident
    return hash_password(_input(password, current)), params


def verify(password_hash: str, params: dict[str, Any], password: str, settings: Settings) -> bool:
    """Verify against whichever pepper the hash was made with.

    A hash made with a pepper this server no longer has cannot be verified: the
    break-glass CLI (F8.AC8) is the way back, and the runbook says so. The dummy
    verification keeps the timing of that case equal to a real one (F8.AC10).
    """
    wanted = params.get("pepper_id")
    if not wanted:
        return verify_password(password_hash, password)
    current, previous = peppers(settings)
    for pepper in (current, previous):
        if pepper is not None and pepper.ident == wanted:
            return verify_password(password_hash, _input(password, pepper))
    log.error("password_pepper_unknown", pepper_id=str(wanted))
    verify_dummy_password()
    return False


def needs_upgrade(password_hash: str, params: dict[str, Any], settings: Settings) -> bool:
    """True when the hash should be remade at this sign-in: weaker Argon2 parameters, or
    not made with the current pepper (none at all, or the previous one)."""
    if needs_rehash(password_hash):
        return True
    current, _ = peppers(settings)
    wanted = params.get("pepper_id")
    return current is not None and wanted != current.ident


# ---------------------------------------------------------------------------
# Strength
# ---------------------------------------------------------------------------

# Base words people dress up with digits and symbols to reach twelve characters
# ("Password2024!", "Welcome@1234"). Matched after undoing common substitutions.
COMMON_BASES: Final = frozenset(
    {
        "password",
        "welcome",
        "admin",
        "administrator",
        "qwerty",
        "letmein",
        "iloveyou",
        "monkey",
        "dragon",
        "football",
        "cricket",
        "baseball",
        "sunshine",
        "princess",
        "master",
        "shadow",
        "superman",
        "batman",
        "trustno",
        "freedom",
        "whatever",
        "secret",
        "login",
        "changeme",
        "default",
        "india",
        "bharat",
        "hello",
        "access",
        "computer",
        "internet",
        "starwars",
        "pokemon",
        "mustang",
        "michael",
        "jennifer",
        "charlie",
        "summer",
        "winter",
        "spring",
        "autumn",
        "tracelet",
        "dashboard",
    }
)
_LEET: Final = str.maketrans(
    {"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"}
)
_KEYBOARD_ROWS: Final = ("`1234567890-=", "qwertyuiop[]\\", "asdfghjkl;'", "zxcvbnm,./")
_RUN: Final = 4


def _adjacent(a: str, b: str) -> bool:
    """One step along the alphabet, the digits or a keyboard row, either direction."""
    x, y = a.lower(), b.lower()
    if x.isalnum() and y.isalnum() and abs(ord(x) - ord(y)) == 1 and x.isdigit() == y.isdigit():
        return True
    for row in _KEYBOARD_ROWS:
        i, j = row.find(x), row.find(y)
        if i >= 0 and j >= 0 and abs(i - j) == 1:
            return True
    return False


def predictable_share(password: str) -> float:
    """The share of characters inside a run of 4+ sequential, keyboard-adjacent or
    repeated characters (``2345``, ``qwer``, ``zyxw``, ``aaaa``)."""
    if not password:
        return 0.0
    covered = [False] * len(password)
    start = 0
    for i in range(1, len(password) + 1):
        continuing = i < len(password) and (
            _adjacent(password[i - 1], password[i]) or password[i - 1] == password[i]
        )
        if not continuing:
            if i - start >= _RUN:
                for k in range(start, i):
                    covered[k] = True
            start = i
    return sum(covered) / len(password)


def common_base(password: str) -> str | None:
    """The common word a password is built around, if it covers half of it or more."""
    folded = password.lower().translate(_LEET)
    for word in COMMON_BASES:
        if word in folded and len(word) * 2 >= len(password):
            return word
    return None


def estimate_bits(password: str) -> float:
    """A conservative guess at the entropy: character variety, with repeats and steps
    counted for a fraction of a character each."""
    pool = 0
    if any(c.islower() for c in password):
        pool += 26
    if any(c.isupper() for c in password):
        pool += 26
    if any(c.isdigit() for c in password):
        pool += 10
    if any((not c.isalnum()) and c.isascii() for c in password):
        pool += 33
    if any(not c.isascii() for c in password):
        pool += 100
    if pool == 0:
        return 0.0
    effective = 0.0
    for i, char in enumerate(password):
        if i and char == password[i - 1]:
            effective += 0.25
        elif i and _adjacent(password[i - 1], char):
            effective += 0.5
        else:
            effective += 1.0
    return effective * math.log2(pool)


def score(password: str) -> int:
    """0 (very weak) to 4 (strong), from :func:`estimate_bits`. The meter's scale."""
    bits = estimate_bits(password)
    for threshold, value in ((28, 0), (40, 1), (60, 2), (80, 3)):
        if bits < threshold:
            return value
    return 4


MIN_SCORE: Final = 2


# ---------------------------------------------------------------------------
# The breach check (k-anonymity)
# ---------------------------------------------------------------------------

HIBP_RANGE: Final = "https://api.pwnedpasswords.com/range/"
HIBP_TIMEOUT: Final = httpx.Timeout(2.0)
# Tests set an httpx.MockTransport here: the suite never reaches the service.
transport: httpx.AsyncBaseTransport | None = None


async def breached(password: str, settings: Settings) -> bool | None:
    """Whether the password is in Have I Been Pwned's corpus; ``None`` when not checked.

    Only the first five hexadecimal characters of its SHA-1 leave the server, and the
    response is padded so its size says nothing either. Fails open: a password is never
    refused because a third party was unreachable (ADR-0036).
    """
    if not settings.check_breached_passwords:
        return None
    # SHA-1 is what the range API is keyed on; it protects nothing here by itself.
    digest = hashlib.sha1(password.encode("utf-8")).hexdigest().upper()  # noqa: S324 - k-anonymity protocol
    prefix, suffix = digest[:5], digest[5:]
    try:
        async with httpx.AsyncClient(timeout=HIBP_TIMEOUT, transport=transport) as client:
            response = await client.get(
                HIBP_RANGE + prefix,
                headers={"Add-Padding": "true", "User-Agent": "tracelet-password-check"},
            )
    except httpx.HTTPError as exc:
        log.warning("breach_check_unavailable", error_type=type(exc).__name__)
        return None
    if response.status_code != 200:
        log.warning("breach_check_unavailable", status=response.status_code)
        return None
    for line in response.text.splitlines():
        candidate, _, count = line.partition(":")
        if candidate.strip() == suffix:
            try:
                return int(count.strip() or "0") > 0  # padding rows carry a count of 0
            except ValueError:
                return False
    return False
