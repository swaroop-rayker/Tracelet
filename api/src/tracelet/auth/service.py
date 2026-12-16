"""Authentication use cases.

The routers translate HTTP; this module holds the decisions. Kept separate so the
CLI and the API share one implementation -- the break-glass reset (F8.AC8) must
behave identically to the API path, including writing the same audit row.

Two rules run through everything here:

**No user enumeration, in body or in timing** (F8.AC10). Every failure on the login,
reset-request and recovery paths returns the same shape, and an unknown identifier
burns a dummy Argon2 verification so the response time does not reveal existence.

**Every consequential action writes an audit row**, on the same session, so it
commits or rolls back with the action it describes.
"""

from __future__ import annotations

import datetime as dt
import re
import secrets
import uuid
from collections.abc import Iterable
from dataclasses import dataclass

import structlog
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tracelet.audit import log as audit
from tracelet.auth import challenges, channels, passwords, recovery, sessions, totp
from tracelet.auth.challenges import ChallengeKind
from tracelet.auth.models import (
    Admin,
    AdminRole,
    AdminStatus,
    EnrollmentToken,
    PasswordResetToken,
)
from tracelet.config import Settings
from tracelet.crypto.envelope import Envelope
from tracelet.crypto.hashing import (
    constant_time_equals,
    new_token,
    off_loop,
    sha256_bytes,
    verify_dummy_password,
)
from tracelet.db.dml import execute_rowcount
from tracelet.errors import (
    AccountLocked,
    DependencyUnavailable,
    MfaInvalid,
    NotFound,
    StepUpFailed,
    Unauthenticated,
    ValidationFailed,
)
from tracelet.notify import telegram

log = structlog.get_logger(__name__)

ENROLLMENT_TTL = dt.timedelta(hours=24)
RESET_TTL = dt.timedelta(minutes=30)
MFA_TOKEN_TTL = dt.timedelta(minutes=5)
# Longer than the MFA window: before the admin can produce a code they have to
# add the account to an authenticator app and save ten recovery codes.
ENROLLMENT_CONFIRM_TTL = dt.timedelta(minutes=20)

# After this many consecutive failures the account locks for LOCKOUT_DURATION.
# Separate from rate limiting: the limiter throttles a network, the lockout protects
# one identity from a distributed attempt that stays under the per-prefix limit.
MAX_FAILED_LOGINS = 8
LOCKOUT_DURATION = dt.timedelta(minutes=30)

MIN_PASSWORD_LENGTH = 12


def now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


# ---------------------------------------------------------------------------
# Password policy (F8.AC17)
# ---------------------------------------------------------------------------

# Not a curated breach corpus -- that would be a large data file for little gain at
# two admins. These are the values people actually reach for when a form demands
# twelve characters.
_OBVIOUS_PASSWORDS = frozenset(
    {
        "password",
        "password1",
        "password123",
        "passw0rd",
        "changeme",
        "letmein",
        "welcome1",
        "admin123",
        "qwertyuiop",
        "123456789012",
        "iloveyou",
        "tracelet",
        "tracelet123",
        "administrator",
    }
)


# Four characters, so short fragments such as "rk" or "dev" do not make ordinary
# passphrases unusable.
_MIN_TOKEN_LENGTH = 4


def _tokenise(value: str) -> set[str]:
    """Split on anything that is not a letter or digit, keeping useful fragments."""
    return {
        token for token in re.split(r"[^a-z0-9]+", value.lower()) if len(token) >= _MIN_TOKEN_LENGTH
    }


# Labels of a host name that say nothing about this deployment.
_GENERIC_LABELS = frozenset({"www", "duckdns", "com", "org", "net", "co"})


def _site_tokens(hosts: Iterable[str]) -> set[str]:
    """Every name label of every host this deployment answers to (ADR-0033) -- "tracelet"
    and "soliton" for tracelet.soliton.in -- but never the top-level domain."""
    tokens: set[str] = set()
    for raw in hosts:
        host = raw.split(":", 1)[0].lower()
        if not host or host in {"localhost", "127.0.0.1"}:
            continue
        labels = host.split(".")[:-1] or host.split(".")
        for label in labels:
            if label not in _GENERIC_LABELS:
                tokens |= _tokenise(label)
    return tokens


def validate_password(
    password: str, *, email: str, site_address: str, extra_hosts: Iterable[str] = ()
) -> None:
    """Raise :class:`ValidationFailed` with a field-level error, or return.

    Every rule that can be decided without the network (F8.AC17 as extended, ADR-0036);
    the breach check is :func:`validate_new_password`'s, as it needs one.
    """
    from tracelet.errors import FieldError  # noqa: PLC0415 - avoids a module import cycle

    errors: list[FieldError] = []
    lowered = password.lower()

    if len(password) < MIN_PASSWORD_LENGTH:
        errors.append(
            FieldError(
                field="new_password",
                code="TOO_SHORT",
                message=f"Must be at least {MIN_PASSWORD_LENGTH} characters.",
            )
        )
    if lowered in _OBVIOUS_PASSWORDS or passwords.common_base(password) is not None:
        errors.append(
            FieldError(
                field="new_password",
                code="TOO_COMMON",
                message="This is, or is built around, a commonly used password. Choose "
                "something else.",
            )
        )
    if passwords.predictable_share(password) >= 0.6:
        errors.append(
            FieldError(
                field="new_password",
                code="TOO_PREDICTABLE",
                message="Mostly a run of neighbouring keys or characters (like 2345 or "
                "qwerty). Mix it up.",
            )
        )
    # A password built from the account name or the site name is the first thing
    # an attacker tries against this specific deployment.
    #
    # Tokenised, not substring-matched: swaroop.rayker@... and
    # "swaroop-rayker-secret" share no substring because the separators differ,
    # and swapping a dot for a hyphen is exactly the variation people reach for.
    password_tokens = _tokenise(lowered)
    identifier_tokens = _tokenise(email.split("@", 1)[0])
    if identifier_tokens & password_tokens:
        errors.append(
            FieldError(
                field="new_password",
                code="CONTAINS_IDENTIFIER",
                message="Must not contain your account name.",
            )
        )
    # Only name labels: a password containing "com" or "in" is not a problem.
    if _site_tokens([site_address, *extra_hosts]) & password_tokens:
        errors.append(
            FieldError(
                field="new_password",
                code="CONTAINS_SITE_NAME",
                message="Must not contain the site name.",
            )
        )
    if len(set(password)) < 5:
        errors.append(
            FieldError(
                field="new_password",
                code="TOO_REPETITIVE",
                message="Uses too few distinct characters.",
            )
        )
    # Only once the rules above are met: a too-short password is not also "weak" news.
    if not errors and passwords.score(password) < passwords.MIN_SCORE:
        errors.append(
            FieldError(
                field="new_password",
                code="TOO_WEAK",
                message="Too easy to guess. Make it longer, or mix in other kinds of character.",
            )
        )

    if errors:
        raise ValidationFailed("Password does not meet the policy.", errors=errors)


async def validate_new_password(password: str, *, email: str, settings: Settings) -> None:
    """:func:`validate_password` against every host this deployment answers to, then the
    breach check (ADR-0036): k-anonymity, and silent if the service cannot be reached."""
    validate_password(
        password, email=email, site_address=settings.site_address, extra_hosts=settings.own_hosts
    )
    if await passwords.breached(password, settings):
        from tracelet.errors import FieldError  # noqa: PLC0415 - avoids a module import cycle

        raise ValidationFailed(
            "Password does not meet the policy.",
            errors=[
                FieldError(
                    field="new_password",
                    code="BREACHED",
                    message="This password has appeared in a data breach, so it is on "
                    "attackers' lists. Choose another.",
                )
            ],
        )


# ---------------------------------------------------------------------------
# Lookup
# ---------------------------------------------------------------------------


async def get_by_email(db: AsyncSession, email: str) -> Admin | None:
    return (
        await db.execute(select(Admin).where(Admin.email == email.strip()))
    ).scalar_one_or_none()


async def get_by_id(db: AsyncSession, admin_id: uuid.UUID) -> Admin:
    admin = (await db.execute(select(Admin).where(Admin.id == admin_id))).scalar_one_or_none()
    if admin is None:
        raise NotFound("No such admin.")
    return admin


async def count_active_owners(db: AsyncSession, *, excluding: uuid.UUID | None = None) -> int:
    stmt = (
        select(func.count())
        .select_from(Admin)
        .where(Admin.role == AdminRole.OWNER, Admin.status == AdminStatus.ACTIVE)
    )
    if excluding is not None:
        stmt = stmt.where(Admin.id != excluding)
    return int((await db.execute(stmt)).scalar_one())


# ---------------------------------------------------------------------------
# Step 1: password
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MfaChallenge:
    """Issued after a correct password. Not yet a session."""

    token: str
    expires_at: dt.datetime
    admin_id: uuid.UUID

    def __repr__(self) -> str:
        return f"MfaChallenge(admin_id={self.admin_id}, token=<redacted>)"


# Multi-step auth state lives in the database, never in process memory. There are
# two Gunicorn workers, so a module-level dict made login a coin flip depending on
# which worker received the follow-up request (docs/ERRORS.md E10).
# See tracelet.auth.challenges.


async def authenticate_password(
    db: AsyncSession,
    settings: Settings,
    *,
    email: str,
    password: str,
    ip: str | None,
    trace_id: str | None,
) -> MfaChallenge:
    """Verify the password and issue an MFA challenge.

    Raises :class:`Unauthenticated` for every failure -- wrong password, unknown
    account, disabled account, enrollment incomplete. The caller cannot tell which,
    and neither can an attacker.
    """
    admin = await get_by_email(db, email)
    prefix = sessions.prefix_of(ip)

    if admin is None:
        # Equalise timing against the real Argon2 verification below (F8.AC10).
        await off_loop(verify_dummy_password)
        await audit.record(
            db,
            action=audit.Action.LOGIN_FAILED,
            actor_ip_prefix=prefix,
            trace_id=trace_id,
            detail={"reason": "unknown_identifier"},
            independent=True,
        )
        raise Unauthenticated("Incorrect credentials.")

    if admin.locked_until is not None and admin.locked_until > now():
        await audit.record(
            db,
            action=audit.Action.LOGIN_LOCKED,
            actor_admin_id=admin.id,
            actor_ip_prefix=prefix,
            trace_id=trace_id,
            independent=True,
        )
        retry_seconds = int((admin.locked_until - now()).total_seconds())
        raise AccountLocked(f"Too many failed attempts. Try again in {retry_seconds} seconds.")

    if admin.password_hash is None or admin.status is not AdminStatus.ACTIVE:
        # Enrollment incomplete or account disabled. Still burn the time, so the
        # response is indistinguishable from a wrong password.
        await off_loop(verify_dummy_password)
        await audit.record(
            db,
            action=audit.Action.LOGIN_FAILED,
            actor_admin_id=admin.id,
            actor_ip_prefix=prefix,
            trace_id=trace_id,
            detail={"reason": f"status_{admin.status.value}"},
            independent=True,
        )
        raise Unauthenticated("Incorrect credentials.")

    if not await off_loop(
        passwords.verify, admin.password_hash, admin.password_params, password, settings
    ):
        failed = await _count_failure(db, admin.id)
        await audit.record(
            db,
            action=audit.Action.LOGIN_FAILED,
            actor_admin_id=admin.id,
            actor_ip_prefix=prefix,
            trace_id=trace_id,
            detail={"reason": "bad_password", "failed_count": failed},
            independent=True,
        )
        raise Unauthenticated("Incorrect credentials.")

    # Correct -- but this is half a sign-in, so the failure counter is NOT cleared here
    # (ERRORS E97): authenticator-code failures count toward the same lockout, and an
    # attacker who has the password would otherwise reset the count at every attempt and
    # guess codes forever. It is cleared by a completed sign-in (_signed_in). One
    # exception: a lockout that has run out starts a fresh count, or the first typo after
    # it would lock the account again at once.
    values: dict[str, object] = {}
    if admin.locked_until is not None:
        values |= {"failed_login_count": 0, "locked_until": None}
    # Upgrade the hash if the policy moved on -- new Argon2 parameters, or a pepper added
    # or rotated (ADR-0036).
    if passwords.needs_upgrade(admin.password_hash, admin.password_params, settings):
        values["password_hash"], values["password_params"] = await off_loop(
            passwords.make_hash, password, settings
        )
        log.info("password_rehashed", admin_id=str(admin.id))
    if values:
        await db.execute(update(Admin).where(Admin.id == admin.id).values(**values))

    issued = await challenges.issue(
        db, kind=ChallengeKind.MFA, admin_id=admin.id, ttl=MFA_TOKEN_TTL
    )
    return MfaChallenge(token=issued.token, expires_at=issued.expires_at, admin_id=admin.id)


async def _count_failure(db: AsyncSession, admin_id: uuid.UUID) -> int:
    """One more consecutive failure -- a wrong password or a wrong authenticator code --
    and the lockout once there are ``MAX_FAILED_LOGINS``. Returns the new count.

    Incremented in SQL, not from the row read earlier: two guesses arriving together must
    both count. Written on the request's session, which commits on a 4xx (ARCHITECTURE
    5.8), so the count survives the refusal it causes.
    """
    failed = int(
        (
            await db.execute(
                update(Admin)
                .where(Admin.id == admin_id)
                .values(failed_login_count=Admin.failed_login_count + 1)
                .returning(Admin.failed_login_count)
            )
        ).scalar_one()
    )
    if failed >= MAX_FAILED_LOGINS:
        await db.execute(
            update(Admin).where(Admin.id == admin_id).values(locked_until=now() + LOCKOUT_DURATION)
        )
    return failed


async def _signed_in(db: AsyncSession, admin_id: uuid.UUID) -> None:
    """A completed sign-in clears the failure count: both factors, or a recovery code."""
    await db.execute(
        update(Admin).where(Admin.id == admin_id).values(failed_login_count=0, locked_until=None)
    )


async def verify_step_up(
    db: AsyncSession,
    settings: Settings,
    *,
    admin: Admin,
    session_id: uuid.UUID,
    password: str,
    code: str,
    purpose: str,
    ip: str | None,
    trace_id: str | None,
) -> None:
    """Both factors again, for a change a session alone must not make (ERRORS E100).

    A session proves someone signed in, not that the person at the keyboard now is the
    account holder: an unlocked browser or a hostile extension rides it. Recovery codes each
    sign in without password or authenticator, so minting them needs both factors again.

    Both are always checked, and a failure names neither. A failure counts toward the
    account lockout like a sign-in failure (E97); reaching it also ends this session, so
    whoever is guessing from it is out as well. A success records the code's step, so the
    same code cannot be replayed at sign-in.
    """
    _refuse_if_locked(admin)

    password_ok = admin.password_hash is not None and await off_loop(
        passwords.verify, admin.password_hash, admin.password_params, password, settings
    )
    step: int | None = None
    if admin.totp_secret_enc is not None and admin.totp_key_version is not None:
        result = totp.verify(
            sealed=Envelope(key_version=admin.totp_key_version, payload=admin.totp_secret_enc),
            admin_id=admin.id,
            code=code,
            last_counter=admin.totp_last_counter,
            key_path=str(settings.ip_key_file),
        )
        step = result.step if result.ok else None

    if password_ok and step is not None:
        await db.execute(
            update(Admin)
            .where(Admin.id == admin.id)
            .values(totp_last_counter=step, failed_login_count=0, locked_until=None)
        )
        return

    await _refuse_reauth(
        db, admin_id=admin.id, session_id=session_id, purpose=purpose, ip=ip, trace_id=trace_id
    )
    raise StepUpFailed("The password or the authenticator code is not right.")


def _refuse_if_locked(admin: Admin) -> None:
    if admin.locked_until is not None and admin.locked_until > now():
        retry_seconds = int((admin.locked_until - now()).total_seconds())
        raise AccountLocked(f"Too many failed attempts. Try again in {retry_seconds} seconds.")


async def _refuse_reauth(
    db: AsyncSession,
    *,
    admin_id: uuid.UUID,
    session_id: uuid.UUID,
    purpose: str,
    ip: str | None,
    trace_id: str | None,
) -> None:
    """A signed-in admin failed to prove a factor again (E100, E103): it counts toward the
    lockout, reaching the lockout ends the session it came from, and it is audited."""
    failed = await _count_failure(db, admin_id)
    if failed >= MAX_FAILED_LOGINS:
        await sessions.revoke(db, session_id, reason="step_up_lockout")
    await audit.record(
        db,
        action=audit.Action.STEP_UP_FAILED,
        actor_admin_id=admin_id,
        actor_ip_prefix=sessions.prefix_of(ip),
        trace_id=trace_id,
        detail={"purpose": purpose, "failed_count": failed},
        independent=True,
    )


# ---------------------------------------------------------------------------
# Step 2: TOTP
# ---------------------------------------------------------------------------


async def complete_mfa(
    db: AsyncSession,
    settings: Settings,
    *,
    mfa_token: str,
    code: str,
    ip: str | None,
    user_agent: str | None,
    trace_id: str | None,
) -> tuple[Admin, sessions.IssuedSession]:
    # peek, not consume: mistyping a code must not send the admin back to the
    # password step. The challenge is spent only once a code is accepted.
    claim = await challenges.peek(db, kind=ChallengeKind.MFA, token=mfa_token)
    if claim is None:
        raise MfaInvalid("The sign-in attempt has expired. Start again.")

    admin = await get_by_id(db, claim.admin_id)
    if admin.totp_secret_enc is None or admin.totp_key_version is None:
        raise MfaInvalid("Two-factor authentication is not set up for this account.")

    # A lockout reached while this challenge was open applies to it too: the codes are
    # what the lockout now protects (ERRORS E97).
    if admin.locked_until is not None and admin.locked_until > now():
        await challenges.consume(db, kind=ChallengeKind.MFA, token=mfa_token)
        retry_seconds = int((admin.locked_until - now()).total_seconds())
        raise AccountLocked(f"Too many failed attempts. Try again in {retry_seconds} seconds.")

    result = totp.verify(
        sealed=Envelope(key_version=admin.totp_key_version, payload=admin.totp_secret_enc),
        admin_id=admin.id,
        code=code,
        last_counter=admin.totp_last_counter,
        key_path=str(settings.ip_key_file),
    )
    if not result.ok:
        # Counted with wrong passwords (ERRORS E97). Without it, the only limit on
        # guessing codes was per network, and anyone holding the password could spread
        # guesses across networks indefinitely.
        failed = await _count_failure(db, admin.id)
        if failed >= MAX_FAILED_LOGINS:
            # The account is now locked: this challenge is spent, so the next code needs
            # the password again, which the lockout refuses.
            await challenges.consume(db, kind=ChallengeKind.MFA, token=mfa_token)
        await audit.record(
            db,
            action=audit.Action.MFA_FAILED,
            actor_admin_id=admin.id,
            actor_ip_prefix=sessions.prefix_of(ip),
            trace_id=trace_id,
            detail={"reason": result.reason, "failed_count": failed},
            independent=True,
        )
        # "replayed" is reported as invalid on purpose: telling a caller their code
        # was correct-but-already-used confirms they hold a real code.
        raise MfaInvalid("Invalid or reused code.")

    # Consume the challenge and record the accepted step, without which replay
    # prevention does nothing.
    await challenges.consume(db, kind=ChallengeKind.MFA, token=mfa_token)
    await db.execute(
        update(Admin).where(Admin.id == admin.id).values(totp_last_counter=result.step)
    )
    await _signed_in(db, admin.id)

    issued = await sessions.create(db, admin_id=admin.id, ip=ip, user_agent=user_agent)
    await audit.record(
        db,
        action=audit.Action.LOGIN_SUCCEEDED,
        actor_admin_id=admin.id,
        actor_ip_prefix=sessions.prefix_of(ip),
        trace_id=trace_id,
        target_type="session",
        target_id=str(issued.session_id),
    )
    return admin, issued


# ---------------------------------------------------------------------------
# Enrollment (F8.AC15)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EnrollmentOffer:
    url: str
    expires_at: dt.datetime

    def __repr__(self) -> str:
        return "EnrollmentOffer(url=<redacted>)"


async def issue_enrollment_token(
    db: AsyncSession,
    settings: Settings,
    *,
    admin_id: uuid.UUID,
    created_by: uuid.UUID | None,
    trace_id: str | None = None,
) -> EnrollmentOffer:
    token = new_token(32)
    expires = now() + ENROLLMENT_TTL
    # A fresh link replaces any earlier one (ERRORS E98): a link sent to the wrong place,
    # or simply superseded, must not stay usable for the rest of its 24 hours.
    replaced = await _retire_tokens(db, EnrollmentToken, admin_id)
    db.add(
        EnrollmentToken(
            admin_id=admin_id,
            token_hash=sha256_bytes(token),
            expires_at=expires,
            created_by=created_by,
        )
    )
    await audit.record(
        db,
        action=audit.Action.ENROLLMENT_TOKEN_ISSUED,
        actor_admin_id=created_by,
        target_type="admin",
        target_id=str(admin_id),
        trace_id=trace_id,
        detail={"replaced": replaced},
    )
    return EnrollmentOffer(
        url=f"{settings.dashboard_base_url}/enroll?token={token}", expires_at=expires
    )


async def _retire_tokens(
    db: AsyncSession,
    model: type[EnrollmentToken] | type[PasswordResetToken],
    admin_id: uuid.UUID,
) -> int:
    """Spend every unused token of one kind for one admin; returns how many."""
    return await execute_rowcount(
        db,
        update(model)
        .where(model.admin_id == admin_id, model.used_at.is_(None))
        .values(used_at=now()),
    )


async def _peek_single_use_token(
    db: AsyncSession, model: type[EnrollmentToken] | type[PasswordResetToken], token: str
) -> uuid.UUID | None:
    """Find a live token WITHOUT spending it.

    Lets the password policy reject a weak choice while leaving the link usable. The
    caller must still call :func:`_consume_single_use_token` before applying any
    change -- this lookup decides nothing about the race.
    """
    return (
        await db.execute(
            select(model.admin_id).where(
                model.token_hash == sha256_bytes(token),
                model.used_at.is_(None),
                model.expires_at > now(),
            )
        )
    ).scalar_one_or_none()


async def _consume_single_use_token(
    db: AsyncSession, model: type[EnrollmentToken] | type[PasswordResetToken], token: str
) -> uuid.UUID | None:
    """Spend a token atomically. Returns the admin id, or None."""
    # A conditional UPDATE rather than SELECT-then-UPDATE: two concurrent submissions
    # of the same link must not both succeed.
    result = await db.execute(
        update(model)
        .where(
            model.token_hash == sha256_bytes(token),
            model.used_at.is_(None),
            model.expires_at > now(),
        )
        .values(used_at=now())
        .returning(model.admin_id)
    )
    row = result.first()
    return row[0] if row else None


@dataclass(frozen=True, slots=True)
class EnrollmentResult:
    admin: Admin
    otpauth_uri: str
    secret: str
    recovery_codes: list[str]
    confirm_token: str

    def __repr__(self) -> str:
        return f"EnrollmentResult(admin_id={self.admin.id}, secrets=<redacted>)"


async def complete_enrollment(
    db: AsyncSession,
    settings: Settings,
    *,
    token: str,
    password: str,
    trace_id: str | None,
    email_token: str | None = None,
) -> EnrollmentResult:
    """Set the first password, enrol TOTP, and issue recovery codes.

    The account only becomes ``active`` once TOTP is *confirmed*, not here -- the
    CHECK constraint on ``admins`` would reject an active row without
    ``totp_enrolled_at`` anyway.
    """
    admin_id = await _peek_single_use_token(db, EnrollmentToken, token)
    if admin_id is None:
        raise NotFound("This enrollment link is invalid or has expired.")

    admin = await get_by_id(db, admin_id)
    # ERRORS E98. A disabled account is never re-enabled by a link, and an active one is
    # re-enrolled only by a link the host issued (`tracelet admin reset-totp`, created_by
    # NULL, E17) -- never by one an owner issued, which would let them become a colleague.
    # The answer is the same as for a dead link, and the link is spent.
    issuer = (
        await db.execute(
            select(EnrollmentToken.created_by).where(
                EnrollmentToken.token_hash == sha256_bytes(token)
            )
        )
    ).scalar_one_or_none()
    if admin.status is AdminStatus.DISABLED or (
        admin.status is AdminStatus.ACTIVE and issuer is not None
    ):
        await _consume_single_use_token(db, EnrollmentToken, token)
        await audit.record(
            db,
            action=audit.Action.ENROLLMENT_REFUSED,
            target_type="admin",
            target_id=str(admin.id),
            trace_id=trace_id,
            detail={"status": admin.status.value, "issued_by_owner": issuer is not None},
        )
        log.warning("enrollment_refused", admin_id=str(admin.id), status=admin.status.value)
        raise NotFound("This enrollment link is invalid or has expired.")

    # Validated BEFORE the token is spent, so a rejected password does not cost the
    # admin their invite (docs/ERRORS.md E14).
    await validate_new_password(password, email=admin.email, settings=settings)

    if await _consume_single_use_token(db, EnrollmentToken, token) is None:
        # Lost a race with a concurrent submission of the same link.
        raise NotFound("This enrollment link is invalid or has expired.")
    # Any other link for this admin dies with this one (ERRORS E98).
    await _retire_tokens(db, EnrollmentToken, admin.id)

    # The invitation came by email (ADR-0035): finishing from it proves the address.
    email_verified = await channels.confirm_invited_email(db, admin=admin, token=email_token)

    enrollment = totp.generate_enrollment(
        admin_id=admin.id, email=admin.email, key_path=str(settings.ip_key_file)
    )
    codes = await recovery.issue(db, admin.id)

    password_hash, password_params = await off_loop(passwords.make_hash, password, settings)
    await db.execute(
        update(Admin)
        .where(Admin.id == admin.id)
        .values(
            password_hash=password_hash,
            password_params=password_params,
            password_changed_at=now(),
            totp_secret_enc=enrollment.sealed.payload,
            totp_key_version=enrollment.sealed.key_version,
            failed_login_count=0,
            locked_until=None,
        )
    )
    await audit.record(
        db,
        action=audit.Action.ENROLLMENT_COMPLETED,
        actor_admin_id=admin.id,
        target_type="admin",
        target_id=str(admin.id),
        trace_id=trace_id,
        detail={"email_verified": email_verified},
    )
    await db.refresh(admin)

    # A one-time token bound to THIS admin, required by /totp/confirm.
    #
    # The account has no session yet and cannot have one -- the CHECK constraint
    # forbids `active` without `totp_enrolled_at` -- so confirmation needs some other
    # proof of who is confirming. Taking the admin id from a request header instead
    # would let anyone activate any pending account with a code from their own
    # authenticator, which is a complete authentication bypass.
    issued = await challenges.issue(
        db,
        kind=ChallengeKind.TOTP_CONFIRM,
        admin_id=admin.id,
        ttl=ENROLLMENT_CONFIRM_TTL,
    )
    confirm_token = issued.token

    return EnrollmentResult(
        admin=admin,
        otpauth_uri=enrollment.otpauth_uri,
        secret=enrollment.secret,
        recovery_codes=codes,
        confirm_token=confirm_token,
    )


async def confirm_totp(
    db: AsyncSession,
    settings: Settings,
    *,
    confirm_token: str,
    code: str,
    ip: str | None,
    user_agent: str | None,
    trace_id: str | None,
) -> tuple[Admin, sessions.IssuedSession]:
    """Prove the authenticator works, then activate the account.

    Identified by the one-time token issued at enrolment, never by a caller-supplied
    admin id.
    """
    claim = await challenges.peek(db, kind=ChallengeKind.TOTP_CONFIRM, token=confirm_token)
    if claim is None:
        raise NotFound("This enrolment step has expired. Use the enrollment link again.")

    admin = await get_by_id(db, claim.admin_id)
    if admin.totp_secret_enc is None or admin.totp_key_version is None:
        raise MfaInvalid("No pending two-factor enrolment.")
    # Confirming sets the account active: never for one disabled since (ERRORS E98).
    if admin.status is AdminStatus.DISABLED:
        await challenges.consume(db, kind=ChallengeKind.TOTP_CONFIRM, token=confirm_token)
        raise NotFound("This enrolment step has expired. Use the enrollment link again.")

    result = totp.verify(
        sealed=Envelope(key_version=admin.totp_key_version, payload=admin.totp_secret_enc),
        admin_id=admin.id,
        code=code,
        last_counter=admin.totp_last_counter,
        key_path=str(settings.ip_key_file),
    )
    if not result.ok:
        raise MfaInvalid("Invalid or reused code.")

    await challenges.consume(db, kind=ChallengeKind.TOTP_CONFIRM, token=confirm_token)
    await db.execute(
        update(Admin)
        .where(Admin.id == admin.id)
        .values(
            totp_enrolled_at=now(),
            totp_last_counter=result.step,
            status=AdminStatus.ACTIVE,
        )
    )
    await audit.record(
        db,
        action=audit.Action.TOTP_ENROLLED,
        actor_admin_id=admin.id,
        target_type="admin",
        target_id=str(admin.id),
        trace_id=trace_id,
    )

    # Sign them in. Both factors were just proved: the password at /enroll and a
    # live code here. Asking for a second code would also be refused as a replay,
    # since the step just accepted is now the stored high-water mark.
    await db.refresh(admin)
    issued = await sessions.create(db, admin_id=admin.id, ip=ip, user_agent=user_agent)
    await audit.record(
        db,
        action=audit.Action.LOGIN_SUCCEEDED,
        actor_admin_id=admin.id,
        actor_ip_prefix=sessions.prefix_of(ip),
        trace_id=trace_id,
        target_type="session",
        target_id=str(issued.session_id),
        detail={"via": "enrollment"},
    )
    return admin, issued


# ---------------------------------------------------------------------------
# Password change and reset
# ---------------------------------------------------------------------------


async def change_password(
    db: AsyncSession,
    settings: Settings,
    *,
    admin: Admin,
    current_password: str,
    new_password: str,
    keep_session_id: uuid.UUID,
    ip: str | None,
    trace_id: str | None,
) -> int:
    """Change a password, then revoke every other session.

    Revoking is the point: changing a password is the one action a victim takes
    believing it locks an attacker out, and without this an attacker holding a live
    session keeps it.

    A wrong current password counts toward the lockout and is audited (ERRORS E103):
    otherwise a ridden session could guess the password at Argon2 speed, unrecorded. It is
    a field error, 422, not a 401 that reads as a dead session.
    """
    _refuse_if_locked(admin)
    if admin.password_hash is None or not await off_loop(
        passwords.verify, admin.password_hash, admin.password_params, current_password, settings
    ):
        await _refuse_reauth(
            db,
            admin_id=admin.id,
            session_id=keep_session_id,
            purpose="change_password",
            ip=ip,
            trace_id=trace_id,
        )
        from tracelet.errors import FieldError  # noqa: PLC0415 - avoids a module import cycle

        msg = "This is not your current password."
        raise ValidationFailed(
            msg, errors=[FieldError(field="current_password", code="INCORRECT", message=msg)]
        )

    await validate_new_password(new_password, email=admin.email, settings=settings)

    password_hash, password_params = await off_loop(passwords.make_hash, new_password, settings)
    await db.execute(
        update(Admin)
        .where(Admin.id == admin.id)
        .values(
            password_hash=password_hash,
            password_params=password_params,
            password_changed_at=now(),
        )
    )
    revoked = await sessions.revoke_all_for_admin(
        db, admin.id, reason="password_changed", except_id=keep_session_id
    )
    await audit.record(
        db,
        action=audit.Action.PASSWORD_CHANGED,
        actor_admin_id=admin.id,
        actor_ip_prefix=sessions.prefix_of(ip),
        target_type="admin",
        target_id=str(admin.id),
        trace_id=trace_id,
        detail={"sessions_revoked": revoked},
    )
    return revoked


async def request_password_reset(
    db: AsyncSession,
    settings: Settings,
    *,
    email: str,
    ip: str | None,
    trace_id: str | None,
) -> channels.ResetDelivery | None:
    """Mint a reset link for the account's channel -- Telegram or email, as the account
    holder chose (ADR-0035) -- and return what to deliver, or ``None``.

    **Delivers nothing itself.** The caller schedules :func:`channels.deliver_reset` to run
    after the response has been sent, so the answer takes the same time whether or not the
    account exists, has a verified channel, or the channel is slow (F8.AC10, ERRORS E93).
    The endpoint answers 202 unconditionally; the truth goes to the audit trail.
    """
    admin = await get_by_email(db, email)
    prefix = sessions.prefix_of(ip)
    channel = channels.resolve(admin, settings) if admin is not None else None

    if admin is None or channel is None:
        await audit.record(
            db,
            action=audit.Action.PASSWORD_RESET_REQUESTED,
            actor_admin_id=admin.id if admin else None,
            actor_ip_prefix=prefix,
            trace_id=trace_id,
            detail={"delivered": False, "reason": "no_verified_channel"},
        )
        log.info("password_reset_no_channel", has_admin=admin is not None)
        return None

    token = new_token(32)
    # The newest link is the only live one (ERRORS E98).
    await _retire_tokens(db, PasswordResetToken, admin.id)
    db.add(
        PasswordResetToken(
            admin_id=admin.id,
            token_hash=sha256_bytes(token),
            expires_at=now() + RESET_TTL,
            requested_ip_prefix=prefix,
        )
    )

    await audit.record(
        db,
        action=audit.Action.PASSWORD_RESET_REQUESTED,
        actor_admin_id=admin.id,
        actor_ip_prefix=prefix,
        trace_id=trace_id,
        # The outcome is admin.password_reset_delivered, written after the response.
        detail={"channel": channel, "delivery": "queued"},
    )
    return channels.ResetDelivery(
        admin_id=admin.id,
        channel=channel,
        name=admin.display_name,
        email=admin.email,
        chat_id=admin.telegram_chat_id,
        url=f"{settings.dashboard_base_url}/reset?token={token}",
        minutes=int(RESET_TTL.total_seconds() // 60),
    )


async def confirm_password_reset(
    db: AsyncSession,
    settings: Settings,
    *,
    token: str,
    new_password: str,
    ip: str | None,
    trace_id: str | None,
) -> None:
    admin_id = await _peek_single_use_token(db, PasswordResetToken, token)
    if admin_id is None:
        raise NotFound("This reset link is invalid or has expired.")

    admin = await get_by_id(db, admin_id)
    # Validated BEFORE the token is spent: being told the password is too weak must
    # not also invalidate the link (docs/ERRORS.md E14).
    await validate_new_password(new_password, email=admin.email, settings=settings)

    if await _consume_single_use_token(db, PasswordResetToken, token) is None:
        raise NotFound("This reset link is invalid or has expired.")
    await _retire_tokens(db, PasswordResetToken, admin.id)

    password_hash, password_params = await off_loop(passwords.make_hash, new_password, settings)
    await db.execute(
        update(Admin)
        .where(Admin.id == admin.id)
        .values(
            password_hash=password_hash,
            password_params=password_params,
            password_changed_at=now(),
            failed_login_count=0,
            locked_until=None,
        )
    )
    revoked = await sessions.revoke_all_for_admin(db, admin.id, reason="password_reset")
    await audit.record(
        db,
        action=audit.Action.PASSWORD_RESET_COMPLETED,
        actor_admin_id=admin.id,
        actor_ip_prefix=sessions.prefix_of(ip),
        target_type="admin",
        target_id=str(admin.id),
        trace_id=trace_id,
        detail={"sessions_revoked": revoked},
    )


# ---------------------------------------------------------------------------
# Recovery codes
# ---------------------------------------------------------------------------


async def authenticate_recovery_code(
    db: AsyncSession,
    *,
    email: str,
    code: str,
    ip: str | None,
    user_agent: str | None,
    trace_id: str | None,
) -> tuple[Admin, sessions.IssuedSession, int]:
    """Sign in with a recovery code, bypassing both password and TOTP.

    That is the whole point of a recovery code, and why they are Argon2-hashed and
    single-use. Returns the number remaining so the UI can warn when it runs low.
    """
    admin = await get_by_email(db, email)
    if admin is None or admin.status is not AdminStatus.ACTIVE:
        # The same work and the same audit write as a wrong code on a real account, so
        # neither the time nor anything else tells the two apart (F8.AC10, ERRORS E96).
        await recovery.burn_equivalent_time()
        await audit.record(
            db,
            action=audit.Action.LOGIN_FAILED,
            actor_admin_id=admin.id if admin is not None else None,
            actor_ip_prefix=sessions.prefix_of(ip),
            trace_id=trace_id,
            detail={
                "reason": "bad_recovery_code",
                "account": "unknown" if admin is None else f"status_{admin.status.value}",
            },
            independent=True,
        )
        raise Unauthenticated("Incorrect credentials.")

    if not await recovery.consume(db, admin.id, code):
        await audit.record(
            db,
            action=audit.Action.LOGIN_FAILED,
            actor_admin_id=admin.id,
            actor_ip_prefix=sessions.prefix_of(ip),
            trace_id=trace_id,
            detail={"reason": "bad_recovery_code"},
            independent=True,
        )
        raise Unauthenticated("Incorrect credentials.")

    await _signed_in(db, admin.id)
    issued = await sessions.create(db, admin_id=admin.id, ip=ip, user_agent=user_agent)
    left = await recovery.remaining(db, admin.id)
    await audit.record(
        db,
        action=audit.Action.RECOVERY_CODE_USED,
        actor_admin_id=admin.id,
        actor_ip_prefix=sessions.prefix_of(ip),
        trace_id=trace_id,
        detail={"remaining": left},
    )
    return admin, issued, left


# ---------------------------------------------------------------------------
# Telegram chat verification
# ---------------------------------------------------------------------------

CHAT_VERIFY_TTL = dt.timedelta(minutes=10)


async def begin_chat_verification(
    db: AsyncSession, settings: Settings, *, admin: Admin, chat_id: int
) -> None:
    """Send a numeric code to the proposed chat.

    Proving the chat is reachable *before* trusting it for recovery matters: an
    unverified chat id means reset links go to a chat that may not be the admin's,
    or may not exist at all -- and the failure would only surface when they needed it.
    """
    code = f"{secrets.randbelow(900000) + 100000}"
    await challenges.issue(
        db,
        kind=ChallengeKind.CHAT_VERIFY,
        admin_id=admin.id,
        ttl=CHAT_VERIFY_TTL,
        payload={"code": code, "chat_id": chat_id},
        # The secret is the 6-digit code in the payload, not a token the client
        # holds, so the row is keyed by the admin instead.
        token=str(admin.id),
    )
    # Translated here rather than allowed to propagate. `TelegramError` is a
    # RuntimeError, not a TraceletError, so an uncaught one reaches the global
    # handler as an *unexpected* failure and the admin is told "Internal error" with
    # no detail -- while they sit in front of a form whose input is very likely the
    # thing that is wrong (docs/ERRORS.md E20).
    try:
        token = settings.require("telegram_bot_token", "Telegram chat verification")
        await telegram.send_message(
            bot_token=token,
            chat_id=chat_id,
            text=telegram.chat_verification_message(display_name=admin.display_name, code=code),
        )
    except telegram.TelegramError as exc:
        log.warning("chat_verification_send_failed", permanent=exc.permanent)
        if exc.permanent:
            # Telegram refused it outright, so the chat id is the thing to fix.
            from tracelet.errors import FieldError  # noqa: PLC0415 - avoids an import cycle

            msg = (
                "Telegram would not accept a message for that chat. Check the id, and "
                "make sure you have sent the bot a message first -- a bot cannot open a "
                "conversation."
            )
            raise ValidationFailed(
                msg,
                errors=[
                    FieldError(field="chat_id", code="UNREACHABLE_CHAT", message=msg),
                ],
            ) from exc
        msg = (
            "Could not reach Telegram from the server. The code has not been sent; "
            "try again shortly."
        )
        raise DependencyUnavailable(msg) from exc
    except RuntimeError as exc:
        # settings.require(): the feature is not configured on this deployment.
        log.error("chat_verification_not_configured")
        msg = "Telegram is not configured on this server, so a code cannot be sent."
        raise DependencyUnavailable(msg) from exc


async def confirm_chat_verification(
    db: AsyncSession, *, admin: Admin, code: str, trace_id: str | None
) -> None:
    claim = await challenges.peek_for_admin(db, kind=ChallengeKind.CHAT_VERIFY, admin_id=admin.id)
    if claim is None:
        raise MfaInvalid("No pending chat verification. Start again.")

    expected = str(claim.payload.get("code", ""))
    chat_id = int(claim.payload.get("chat_id", 0))
    if not expected or not constant_time_equals(code.strip(), expected):
        raise MfaInvalid("Incorrect code.")

    await challenges.consume_for_admin(db, kind=ChallengeKind.CHAT_VERIFY, admin_id=admin.id)
    await db.execute(
        update(Admin)
        .where(Admin.id == admin.id)
        .values(telegram_chat_id=chat_id, telegram_verified_at=now())
    )
    await audit.record(
        db,
        action=audit.Action.TELEGRAM_VERIFIED,
        actor_admin_id=admin.id,
        target_type="admin",
        target_id=str(admin.id),
        trace_id=trace_id,
    )
