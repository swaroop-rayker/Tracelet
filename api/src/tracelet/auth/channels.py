"""The account channels: Telegram and email, and the account holder's choice (ADR-0035).

Telegram was the only channel (ADR-0008). Email is the second, and each admin chooses
where their reset links and sign-in alerts go (``admins.recovery_channel``). A channel
counts only once it is **verified**: a Telegram chat by the code sent to it, an address by
the link sent to it. A delivery goes to the chosen channel when it is verified, else to the
other when that one is, else nowhere -- and the caller says nothing different either way.

**Nothing that depends on an account's existence happens before the answer** (F8.AC10,
ERRORS E93). A reset link and a sign-in alert are delivered by :func:`deliver_reset` and
:func:`deliver_signin_alert`, scheduled as background tasks that run after the response
has been sent, each with its own database session for its outcome.
"""

from __future__ import annotations

import datetime as dt
import html
import uuid
import zoneinfo
from dataclasses import dataclass
from typing import Final, Literal

import structlog
from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tracelet.audit import log as audit
from tracelet.auth import challenges
from tracelet.auth.challenges import ChallengeKind
from tracelet.auth.models import Admin, EmailMessage
from tracelet.capture.useragent import parse as parse_agent
from tracelet.config import Settings, get_settings
from tracelet.db.engine import session_scope
from tracelet.errors import DependencyUnavailable, FieldError, NotFound, ValidationFailed
from tracelet.notify import mailer, telegram

log = structlog.get_logger(__name__)

Channel = Literal["telegram", "email"]

EMAIL_VERIFY_TTL: Final = dt.timedelta(hours=24)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


# ---------------------------------------------------------------------------
# Which channels an account has
# ---------------------------------------------------------------------------


def telegram_ready(admin: Admin, settings: Settings) -> bool:
    configured = settings.telegram_bot_token is not None and bool(
        settings.telegram_bot_token.get_secret_value()
    )
    return (
        configured and admin.telegram_chat_id is not None and admin.telegram_verified_at is not None
    )


def email_ready(admin: Admin, settings: Settings) -> bool:
    return settings.email_enabled and admin.email_verified_at is not None


def resolve(admin: Admin, settings: Settings) -> Channel | None:
    """The chosen channel when verified, else the other when verified, else none."""
    ready: dict[Channel, bool] = {
        "telegram": telegram_ready(admin, settings),
        "email": email_ready(admin, settings),
    }
    preferred: Channel = "email" if admin.recovery_channel == "email" else "telegram"
    other: Channel = "telegram" if preferred == "email" else "email"
    if ready[preferred]:
        return preferred
    if ready[other]:
        return other
    return None


# ---------------------------------------------------------------------------
# Sent messages and their outcomes
# ---------------------------------------------------------------------------


async def _record(
    db: AsyncSession,
    *,
    admin_id: uuid.UUID | None,
    purpose: str,
    recipient: str,
    sent: mailer.Sent | None,
    provider: str,
    failure: str | None = None,
) -> None:
    db.add(
        EmailMessage(
            admin_id=admin_id,
            purpose=purpose,
            recipient=recipient,
            provider=sent.provider if sent else provider,
            provider_message_id=sent.message_id if sent else None,
            status="sent" if sent else "failed",
            detail=failure[:300] if failure else None,
        )
    )
    await db.flush()


async def _send_email(
    db: AsyncSession,
    settings: Settings,
    *,
    admin_id: uuid.UUID | None,
    purpose: str,
    message: mailer.Message,
) -> mailer.Sent:
    """Send and record. Raises :class:`mailer.EmailError` after recording the failure."""
    try:
        sent = await mailer.send(settings, message)
    except mailer.EmailError as exc:
        await _record(
            db,
            admin_id=admin_id,
            purpose=purpose,
            recipient=message.to,
            sent=None,
            provider=settings.email_provider,
            failure=str(exc),
        )
        raise
    await _record(
        db,
        admin_id=admin_id,
        purpose=purpose,
        recipient=message.to,
        sent=sent,
        provider=sent.provider,
    )
    return sent


# ---------------------------------------------------------------------------
# Email verification (decision 3)
# ---------------------------------------------------------------------------


async def issue_email_token(db: AsyncSession, *, admin: Admin, ttl: dt.timedelta) -> str:
    """A single-use token proving the mailbox, bound to the address as it is now. One per
    admin: issuing replaces the last (auth_challenges invariant 1)."""
    issued = await challenges.issue(
        db,
        kind=ChallengeKind.EMAIL_VERIFY,
        admin_id=admin.id,
        ttl=ttl,
        payload={"email": admin.email},
    )
    return issued.token


async def begin_email_verification(
    db: AsyncSession, settings: Settings, *, admin: Admin, trace_id: str | None
) -> None:
    if not settings.email_enabled:
        msg = "Email is not configured on this server, so a link cannot be sent."
        raise DependencyUnavailable(msg)
    token = await issue_email_token(db, admin=admin, ttl=EMAIL_VERIFY_TTL)
    url = f"{settings.dashboard_base_url}/verify-email?token={token}"
    message = mailer.verification_message(
        to=admin.email,
        name=admin.display_name,
        url=url,
        hours=int(EMAIL_VERIFY_TTL.total_seconds() // 3600),
    )
    try:
        await _send_email(db, settings, admin_id=admin.id, purpose="verify", message=message)
    except mailer.EmailError as exc:
        log.warning("email_verification_send_failed", permanent=exc.permanent)
        if exc.permanent:
            msg = (
                "The email provider refused this message. Check that the address is right; "
                "if it is, the server's email settings need attention."
            )
            raise ValidationFailed(
                msg, errors=[FieldError(field="email", code="UNDELIVERABLE", message=msg)]
            ) from exc
        msg = "Could not reach the email provider. The link has not been sent; try again."
        raise DependencyUnavailable(msg) from exc
    await audit.record(
        db,
        action=audit.Action.EMAIL_VERIFICATION_SENT,
        actor_admin_id=admin.id,
        target_type="admin",
        target_id=str(admin.id),
        trace_id=trace_id,
    )


async def _mark_verified(db: AsyncSession, admin_id: uuid.UUID) -> None:
    await db.execute(
        update(Admin)
        .where(Admin.id == admin_id)
        .values(email_verified_at=_now(), email_bounced_at=None, email_bounce_reason=None)
    )


async def confirm_email(db: AsyncSession, *, token: str, trace_id: str | None) -> None:
    """Spend the token and mark the address verified -- if it is still the account's."""
    claim = await challenges.consume(db, kind=ChallengeKind.EMAIL_VERIFY, token=token)
    if claim is None:
        raise NotFound("This verification link is invalid, used or expired.")
    admin = (await db.execute(select(Admin).where(Admin.id == claim.admin_id))).scalar_one()
    if str(claim.payload.get("email", "")).lower() != admin.email.lower():
        raise NotFound("This verification link is invalid, used or expired.")
    await _mark_verified(db, admin.id)
    await audit.record(
        db,
        action=audit.Action.EMAIL_VERIFIED,
        actor_admin_id=admin.id,
        target_type="admin",
        target_id=str(admin.id),
        trace_id=trace_id,
    )


async def confirm_invited_email(db: AsyncSession, *, admin: Admin, token: str | None) -> bool:
    """At enrolment: the invitation came by email, so finishing from it proves the address.
    Quietly does nothing for a missing, spent or foreign token -- enrolment must not fail
    because a second proof was absent."""
    if not token:
        return False
    claim = await challenges.consume(db, kind=ChallengeKind.EMAIL_VERIFY, token=token)
    if (
        claim is None
        or claim.admin_id != admin.id
        or str(claim.payload.get("email", "")).lower() != admin.email.lower()
    ):
        return False
    await _mark_verified(db, admin.id)
    return True


# ---------------------------------------------------------------------------
# Invitations (registration is an owner's invitation, F8.AC15)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class InvitationOutcome:
    sent: bool
    error: str | None


async def send_invitation(
    db: AsyncSession,
    settings: Settings,
    *,
    admin: Admin,
    enrollment_url: str,
    inviter: Admin,
    hours: int,
    trace_id: str | None,
) -> InvitationOutcome:
    """Email the enrolment link, with an address token beside it. Never raises: the
    account and its link exist either way, and the owner can still copy the link."""
    if not settings.email_enabled:
        return InvitationOutcome(sent=False, error="Email is not configured on this server.")
    token = await issue_email_token(db, admin=admin, ttl=dt.timedelta(hours=hours))
    message = mailer.invitation_message(
        to=admin.email,
        name=admin.display_name,
        inviter=inviter.display_name,
        url=f"{enrollment_url}&ev={token}",
        hours=hours,
    )
    outcome = InvitationOutcome(sent=True, error=None)
    try:
        await _send_email(db, settings, admin_id=admin.id, purpose="invite", message=message)
    except mailer.EmailError as exc:
        outcome = InvitationOutcome(sent=False, error=str(exc))
    await audit.record(
        db,
        action=audit.Action.INVITATION_EMAILED,
        actor_admin_id=inviter.id,
        target_type="admin",
        target_id=str(admin.id),
        trace_id=trace_id,
        detail={"sent": outcome.sent},
    )
    return outcome


# ---------------------------------------------------------------------------
# Deliveries after the response (decision 6)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ResetDelivery:
    admin_id: uuid.UUID
    channel: Channel
    name: str
    email: str
    chat_id: int | None
    url: str
    minutes: int

    def __repr__(self) -> str:
        return f"ResetDelivery(admin_id={self.admin_id}, channel={self.channel})"


async def deliver_reset(
    delivery: ResetDelivery, trace_id: str | None, settings: Settings | None = None
) -> None:
    """Background task: send the reset link, then audit the outcome. Never raises."""
    settings = settings or get_settings()
    try:
        # One session, and every send failure caught inside it, so the record of a failed
        # email and the audit row commit whatever the provider said.
        async with session_scope() as db:
            delivered = False
            try:
                if delivery.channel == "telegram" and delivery.chat_id is not None:
                    await telegram.send_message(
                        bot_token=settings.require("telegram_bot_token", "Password reset"),
                        chat_id=delivery.chat_id,
                        text=telegram.password_reset_message(
                            display_name=html.escape(delivery.name),
                            url=delivery.url,
                            minutes_valid=delivery.minutes,
                        ),
                    )
                    delivered = True
                elif delivery.channel == "email":
                    await _send_email(
                        db,
                        settings,
                        admin_id=delivery.admin_id,
                        purpose="reset",
                        message=mailer.reset_message(
                            to=delivery.email,
                            name=delivery.name,
                            url=delivery.url,
                            minutes=delivery.minutes,
                        ),
                    )
                    delivered = True
            except (telegram.TelegramError, mailer.EmailError, RuntimeError) as exc:
                log.error("password_reset_delivery_failed", error_type=type(exc).__name__)
            await audit.record(
                db,
                action=audit.Action.PASSWORD_RESET_DELIVERED,
                actor_admin_id=delivery.admin_id,
                target_type="admin",
                target_id=str(delivery.admin_id),
                trace_id=trace_id,
                detail={"channel": delivery.channel, "delivered": delivered},
            )
    except Exception as exc:  # noqa: BLE001 - a background task: logged, never raised
        log.error("password_reset_delivery_crashed", error_type=type(exc).__name__)


@dataclass(frozen=True, slots=True)
class SigninAlert:
    admin_id: uuid.UUID
    channel: Channel
    name: str
    email: str
    chat_id: int | None
    timezone: str
    network: str | None
    user_agent: str | None
    via: str

    def __repr__(self) -> str:
        return f"SigninAlert(admin_id={self.admin_id}, channel={self.channel})"


def signin_alert_for(
    admin: Admin, settings: Settings, *, network: str | None, user_agent: str | None, via: str
) -> SigninAlert | None:
    """The alert to send after a sign-in, or ``None`` when the admin has none on."""
    if not admin.signin_alerts:
        return None
    channel = resolve(admin, settings)
    if channel is None:
        return None
    return SigninAlert(
        admin_id=admin.id,
        channel=channel,
        name=admin.display_name,
        email=admin.email,
        chat_id=admin.telegram_chat_id,
        timezone=admin.timezone,
        network=network,
        user_agent=user_agent,
        via=via,
    )


def _describe(alert: SigninAlert) -> tuple[str, str, str]:
    try:
        zone = zoneinfo.ZoneInfo(alert.timezone)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        zone = zoneinfo.ZoneInfo("UTC")
    when = dt.datetime.now(zone).strftime("on %d %b %Y at %H:%M %Z")
    where = f"the network {alert.network}" if alert.network else "an unknown network"
    agent = parse_agent(alert.user_agent)
    browser = " ".join(p for p in (agent.ua_family, agent.ua_version) if p) or "a browser"
    system = " ".join(p for p in (agent.os_family, agent.os_version) if p)
    how = f"{browser} on {system}" if system else browser
    return when, where, f"{how} ({alert.via})"


async def deliver_signin_alert(
    alert: SigninAlert, trace_id: str | None, settings: Settings | None = None
) -> None:
    """Background task: tell the account holder about a sign-in. Never raises."""
    settings = settings or get_settings()
    when, where, how = _describe(alert)
    try:
        async with session_scope() as db:
            sent = False
            try:
                await _send_alert(db, settings, alert, when=when, where=where, how=how)
                sent = True
            except (telegram.TelegramError, mailer.EmailError, RuntimeError) as exc:
                log.warning("signin_alert_not_sent", error_type=type(exc).__name__)
            await audit.record(
                db,
                action=audit.Action.SIGNIN_ALERT_SENT,
                actor_admin_id=alert.admin_id,
                target_type="admin",
                target_id=str(alert.admin_id),
                trace_id=trace_id,
                detail={"channel": alert.channel, "sent": sent},
            )
    except Exception as exc:  # noqa: BLE001 - a background task: logged, never raised
        log.error("signin_alert_failed", error_type=type(exc).__name__)


async def _send_alert(
    db: AsyncSession, settings: Settings, alert: SigninAlert, *, when: str, where: str, how: str
) -> None:
    if alert.channel == "telegram" and alert.chat_id is not None:
        await telegram.send_message(
            bot_token=settings.require("telegram_bot_token", "Sign-in alerts"),
            chat_id=alert.chat_id,
            text=(
                "<b>Tracelet — new sign-in</b>\n\n"
                f"Hello {html.escape(alert.name)},\n\n"
                f"Your account was signed in to {html.escape(when)}, from "
                f"{html.escape(where)}, using {html.escape(how)}.\n\n"
                "<i>If this was not you, reset your password and sign out every "
                "other session under Settings, Sessions.</i>"
            ),
        )
    elif alert.channel == "email":
        await _send_email(
            db,
            settings,
            admin_id=alert.admin_id,
            purpose="signin_alert",
            message=mailer.signin_alert_message(
                to=alert.email, name=alert.name, when=when, where=where, how=how
            ),
        )


# ---------------------------------------------------------------------------
# Delivery outcomes (decision 4): the scheduler's job
# ---------------------------------------------------------------------------

CHECK_WINDOW: Final = dt.timedelta(hours=48)
CHECK_EVERY: Final = dt.timedelta(minutes=10)
KEEP_FOR: Final = dt.timedelta(days=30)
CHECK_BATCH: Final = 20
UNDELIVERABLE: Final = frozenset({"bounced", "invalid", "blocked"})


async def run_delivery_check_once(settings: Settings | None = None) -> int:
    """Ask the provider what happened to recent messages; mark an address that bounced.

    Only messages younger than 48 hours whose outcome is not final, each at most every
    10 minutes, 20 a run. Deletes rows older than 30 days. Returns how many it updated.
    """
    settings = settings or get_settings()
    async with session_scope() as db:
        await db.execute(delete(EmailMessage).where(EmailMessage.sent_at < _now() - KEEP_FOR))
        if settings.email_provider != "brevo" or not settings.email_enabled:
            return 0
        rows = (
            (
                await db.execute(
                    select(EmailMessage)
                    .where(
                        EmailMessage.status.in_(("sent", "deferred")),
                        EmailMessage.provider == "brevo",
                        EmailMessage.provider_message_id.is_not(None),
                        EmailMessage.sent_at > _now() - CHECK_WINDOW,
                        or_(
                            EmailMessage.checked_at.is_(None),
                            EmailMessage.checked_at < _now() - CHECK_EVERY,
                        ),
                    )
                    .order_by(EmailMessage.sent_at)
                    .limit(CHECK_BATCH)
                )
            )
            .scalars()
            .all()
        )
        pending = [(row.id, row.provider_message_id, row.admin_id, row.recipient) for row in rows]

    updated = 0
    for row_id, message_id, admin_id, recipient in pending:
        if message_id is None:
            continue
        found = await mailer.outcome(settings, message_id)
        async with session_scope() as db:
            values: dict[str, object] = {"checked_at": _now()}
            if found is not None:
                values["status"] = found.status
                values["detail"] = found.reason
            await db.execute(update(EmailMessage).where(EmailMessage.id == row_id).values(**values))
            if found is not None:
                updated += 1
            if found is not None and found.status in UNDELIVERABLE and admin_id is not None:
                result = await db.execute(
                    update(Admin)
                    .where(Admin.id == admin_id, Admin.email == recipient)
                    .values(
                        email_bounced_at=_now(),
                        email_bounce_reason=f"{found.status}: {found.reason or 'no reason given'}"[
                            :300
                        ],
                        email_verified_at=None,
                    )
                    .returning(Admin.id)
                )
                if result.first() is not None:
                    await audit.record(
                        db,
                        action=audit.Action.EMAIL_BOUNCED,
                        target_type="admin",
                        target_id=str(admin_id),
                        detail={"status": found.status},
                    )
    return updated
