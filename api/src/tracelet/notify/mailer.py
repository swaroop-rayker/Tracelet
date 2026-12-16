"""Email delivery (ADR-0035): Brevo's transactional API, or a file sink in development.

The second account channel beside Telegram. It carries what an account holder chose to
receive by email -- a verification link, an invitation, a password-reset link, a sign-in
alert -- and nothing about visitors, ever.

**Plain messages.** Text and a minimal HTML twin, no images, no remote content, no
tracking: a security message is not a newsletter, and a link token must not pass through
anybody's redirector (the runbook switches Brevo's own open and click tracking off).

**The API key never appears in a log or an error.** It travels in a header, never a URL;
errors are rebuilt from Brevo's JSON ``code`` and ``message``, never from the request.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import email.message
import email.policy
import email.utils
import html
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import httpx
import structlog

from tracelet.config import Settings

log = structlog.get_logger(__name__)

BREVO_SEND: Final = "https://api.brevo.com/v3/smtp/email"
BREVO_EVENTS: Final = "https://api.brevo.com/v3/smtp/statistics/events"

# An admin may be watching a spinner (verification, invitation). A slow provider should
# surface as a failure they can retry, not a hang.
TIMEOUT: Final = httpx.Timeout(connect=5.0, read=10.0, write=10.0, pool=5.0)
MAX_ATTEMPTS: Final = 3
BACKOFF_BASE: Final = 0.5

# Tests set an httpx.MockTransport here: the suite never reaches the provider.
transport: httpx.AsyncBaseTransport | None = None


class EmailError(RuntimeError):
    """Delivery failed. ``permanent``: the provider refused the request itself (a bad
    address, an unverified sender, a revoked key) and a retry will not help."""

    def __init__(self, message: str, *, permanent: bool = False) -> None:
        super().__init__(message)
        self.permanent = permanent


@dataclass(frozen=True, slots=True)
class Message:
    to: str
    subject: str
    text: str
    # Paragraphs of the HTML twin, escaped here; a link is rendered as a link.
    paragraphs: tuple[str, ...] = ()
    link: str | None = None
    link_label: str | None = None
    to_name: str | None = None
    tags: tuple[str, ...] = field(default=())

    def __repr__(self) -> str:
        # The body carries a token; never render it.
        return f"Message(subject={self.subject!r}, tags={self.tags!r})"

    def html(self) -> str:
        parts = [f"<p>{html.escape(p)}</p>" for p in self.paragraphs]
        if self.link:
            label = html.escape(self.link_label or self.link)
            parts.append(f'<p><a href="{html.escape(self.link, quote=True)}">{label}</a></p>')
            parts.append(
                "<p>If the button does not work, copy this address into your browser:<br>"
                f"<code>{html.escape(self.link)}</code></p>"
            )
        body = "\n".join(parts)
        return (
            '<!doctype html><html><body style="font-family:system-ui,sans-serif;'
            'font-size:15px;line-height:1.5;color:#1b1f27">'
            f"{body}</body></html>"
        )


@dataclass(frozen=True, slots=True)
class Sent:
    provider: str
    message_id: str | None


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


def _sender(settings: Settings) -> dict[str, str]:
    if not settings.email_from:
        raise EmailError("TRACELET_EMAIL_FROM is not set.", permanent=True)
    return {"name": settings.email_from_name, "email": settings.email_from}


def _brevo_error(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return f"HTTP {response.status_code}"
    if isinstance(body, dict):
        code = str(body.get("code", "")).strip()
        message = str(body.get("message", "")).strip()
        return f"HTTP {response.status_code} {code}: {message}"[:300]
    return f"HTTP {response.status_code}"


async def _send_brevo(settings: Settings, message: Message) -> Sent:
    key = settings.brevo_api_key.get_secret_value() if settings.brevo_api_key else ""
    if not key:
        raise EmailError("TRACELET_BREVO_API_KEY is not set.", permanent=True)
    recipient: dict[str, str] = {"email": message.to}
    if message.to_name:
        recipient["name"] = message.to_name
    payload: dict[str, Any] = {
        "sender": _sender(settings),
        "to": [recipient],
        "subject": message.subject,
        "textContent": message.text,
        "htmlContent": message.html(),
        "tags": ["tracelet", *message.tags],
    }
    headers = {"api-key": key, "accept": "application/json", "content-type": "application/json"}
    last = "unknown"
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT, transport=transport) as client:
                response = await client.post(BREVO_SEND, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            last = type(exc).__name__
        else:
            if response.status_code in (200, 201, 202):
                body = response.json() if response.content else {}
                message_id = body.get("messageId") if isinstance(body, dict) else None
                return Sent(provider="brevo", message_id=str(message_id) if message_id else None)
            last = _brevo_error(response)
            if response.status_code < 500 and response.status_code != 429:
                # A bad address, an unverified sender, a revoked key, a plan limit.
                raise EmailError(last, permanent=True)
        if attempt < MAX_ATTEMPTS:
            await asyncio.sleep(BACKOFF_BASE * 2 ** (attempt - 1) + secrets.randbelow(250) / 1000)
    raise EmailError(f"Could not reach the email provider ({last}).")


def _send_file(settings: Settings, message: Message) -> Sent:
    """DEVELOPMENT ONLY (settings refuse it in production): write the message to
    ``TRACELET_DEV_MAIL_DIR`` as a ``.eml`` a developer can open."""
    out = email.message.EmailMessage(policy=email.policy.SMTP)
    out["From"] = f"{settings.email_from_name} <{settings.email_from or 'tracelet@localhost'}>"
    out["To"] = message.to
    out["Subject"] = message.subject
    out["Date"] = email.utils.format_datetime(dt.datetime.now(dt.UTC))
    # 8bit, not quoted-printable: a developer copies the link straight out of the file.
    out.set_content(message.text, cte="8bit")
    out.add_alternative(message.html(), subtype="html", cte="8bit")
    directory = Path(settings.dev_mail_dir)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%S%f")
    message_id = f"file-{stamp}-{secrets.token_hex(4)}"
    (directory / f"{message_id}.eml").write_bytes(out.as_bytes())
    return Sent(provider="file", message_id=message_id)


async def send(settings: Settings, message: Message) -> Sent:
    """Send one message, or raise :class:`EmailError`. Never logs the body or the key."""
    if settings.email_provider == "file":
        if settings.is_production:  # refused by Settings too; never trust one layer
            raise EmailError("The file sink is development only.", permanent=True)
        return await asyncio.to_thread(_send_file, settings, message)
    if not settings.email_enabled:
        raise EmailError("Email is not configured on this server.", permanent=True)
    return await _send_brevo(settings, message)


# ---------------------------------------------------------------------------
# Delivery outcomes (ADR-0035, decision 4)
# ---------------------------------------------------------------------------

# Brevo's event names, normalised to the statuses `email_messages` records. A soft
# bounce is temporary; an "error" is Brevo's own failure to process the message.
_OUTCOMES: Final[dict[str, str]] = {
    "delivered": "delivered",
    "hardbounce": "bounced",
    "hardbounces": "bounced",
    "bounce": "bounced",
    "bounces": "bounced",
    "softbounce": "deferred",
    "softbounces": "deferred",
    "deferred": "deferred",
    "blocked": "blocked",
    "invalid": "invalid",
    "invalidemail": "invalid",
    "error": "failed",
}
# Later in this list wins: a message deferred and then delivered is delivered; delivered
# and then bounced (an asynchronous bounce) is bounced.
_RANK: Final = ("sent", "deferred", "delivered", "failed", "blocked", "invalid", "bounced")
FINAL: Final = frozenset({"delivered", "failed", "blocked", "invalid", "bounced"})


@dataclass(frozen=True, slots=True)
class Outcome:
    status: str
    reason: str | None


def _normalise(event: str) -> str | None:
    return _OUTCOMES.get(re.sub(r"[^a-z]", "", event.lower()))


async def outcome(settings: Settings, message_id: str) -> Outcome | None:
    """What Brevo says happened to one message, or ``None`` if it cannot say yet."""
    key = settings.brevo_api_key.get_secret_value() if settings.brevo_api_key else ""
    if settings.email_provider != "brevo" or not key:
        return None
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, transport=transport) as client:
            response = await client.get(
                BREVO_EVENTS,
                params={"messageId": message_id, "days": 3, "limit": 50},
                headers={"api-key": key, "accept": "application/json"},
            )
    except httpx.HTTPError as exc:
        log.info("email_outcome_unreachable", error_type=type(exc).__name__)
        return None
    if response.status_code != 200:
        log.info("email_outcome_refused", status=response.status_code)
        return None
    try:
        events = response.json().get("events") or []
    except (ValueError, AttributeError):
        return None
    best: Outcome | None = None
    for event in events:
        if not isinstance(event, dict):
            continue
        status = _normalise(str(event.get("event", "")))
        if status is None:
            continue
        if best is None or _RANK.index(status) > _RANK.index(best.status):
            reason = event.get("reason")
            best = Outcome(status=status, reason=str(reason)[:300] if reason else None)
    return best


# ---------------------------------------------------------------------------
# The messages
# ---------------------------------------------------------------------------


def verification_message(*, to: str, name: str, url: str, hours: int) -> Message:
    return Message(
        to=to,
        to_name=name,
        subject="Confirm your email address for Tracelet",
        text=(
            f"Hello {name},\n\n"
            "Confirm that this address belongs to your Tracelet account:\n\n"
            f"{url}\n\n"
            f"The link works once, for {hours} hours. If you did not ask for this, ignore "
            "this message: nothing changes until the link is used.\n"
        ),
        paragraphs=(
            f"Hello {name},",
            "Confirm that this address belongs to your Tracelet account.",
            f"The link works once, for {hours} hours. If you did not ask for this, ignore "
            "this message: nothing changes until the link is used.",
        ),
        link=url,
        link_label="Confirm my email address",
        tags=("verify",),
    )


def invitation_message(*, to: str, name: str, inviter: str, url: str, hours: int) -> Message:
    return Message(
        to=to,
        to_name=name,
        subject="You have been invited to Tracelet",
        text=(
            f"Hello {name},\n\n"
            f"{inviter} has invited you to the Tracelet dashboard. Set your password and "
            "two-factor authentication here:\n\n"
            f"{url}\n\n"
            f"The link works once, for {hours} hours. Finishing from this email also confirms "
            "this address. If you were not expecting this, ignore it.\n"
        ),
        paragraphs=(
            f"Hello {name},",
            f"{inviter} has invited you to the Tracelet dashboard. Set your password and "
            "two-factor authentication to begin.",
            f"The link works once, for {hours} hours. Finishing from this email also confirms "
            "this address. If you were not expecting this, ignore it.",
        ),
        link=url,
        link_label="Set up my account",
        tags=("invite",),
    )


def reset_message(*, to: str, name: str, url: str, minutes: int) -> Message:
    return Message(
        to=to,
        to_name=name,
        subject="Reset your Tracelet password",
        text=(
            f"Hello {name},\n\n"
            "Someone asked to reset the password of your Tracelet account. If it was you:\n\n"
            f"{url}\n\n"
            f"The link works once, for {minutes} minutes, and signing in still needs your "
            "authenticator code. If it was not you, ignore this message; your password has "
            "not changed.\n"
        ),
        paragraphs=(
            f"Hello {name},",
            "Someone asked to reset the password of your Tracelet account. If it was you, "
            "use the link below.",
            f"The link works once, for {minutes} minutes, and signing in still needs your "
            "authenticator code. If it was not you, ignore this message; your password has "
            "not changed.",
        ),
        link=url,
        link_label="Choose a new password",
        tags=("reset",),
    )


def signin_alert_message(*, to: str, name: str, when: str, where: str, how: str) -> Message:
    return Message(
        to=to,
        to_name=name,
        subject="New sign-in to Tracelet",
        text=(
            f"Hello {name},\n\n"
            f"Your Tracelet account was signed in to {when}, from {where}, using {how}.\n\n"
            "If this was you, there is nothing to do. If it was not, reset your password and "
            "sign out every other session under Settings, Sessions.\n"
        ),
        paragraphs=(
            f"Hello {name},",
            f"Your Tracelet account was signed in to {when}, from {where}, using {how}.",
            "If this was you, there is nothing to do. If it was not, reset your password and "
            "sign out every other session under Settings, Sessions.",
        ),
        tags=("signin",),
    )
