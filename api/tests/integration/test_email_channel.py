"""The email channel against the real database (ADR-0035).

Messages go to the development file sink (``TRACELET_EMAIL_PROVIDER=file``) in a
temporary directory, so every link a test follows is the one a person would have
received. Nothing reaches a real provider.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import delete, select, update

from tests.conftest import BASE_URL
from tests.integration import helpers
from tests.integration.helpers import SignedIn, TotpClock
from tracelet.auth import channels
from tracelet.auth.models import Admin, EmailMessage
from tracelet.config import Settings
from tracelet.db.engine import session_scope
from tracelet.main import create_app
from tracelet.notify import mailer

pytestmark = pytest.mark.integration

AUTH = "/api/v1/auth"
ADMINS = "/api/v1/admins"


@dataclass(frozen=True, slots=True)
class Mail:
    settings: Settings
    box: Path
    app: object

    def client(self, signed_in: SignedIn | None = None) -> AsyncClient:
        """A client on the email-enabled app; with a signed-in admin's session cookie."""
        return AsyncClient(
            transport=ASGITransport(app=self.app),  # type: ignore[arg-type]  # see tests/conftest.py
            base_url=BASE_URL,
            cookies=signed_in.client.cookies if signed_in else None,
        )

    def messages(self) -> list[str]:
        return [path.read_text(encoding="utf-8") for path in sorted(self.box.glob("*.eml"))]

    def last(self) -> str:
        found = self.messages()
        assert found, "no message was sent"
        return found[-1]


@pytest.fixture
async def mail(db_app: object, integration_settings: Settings, tmp_path: Path) -> Mail:
    del db_app  # requested for its engine, which this app shares
    settings = integration_settings.model_copy(
        update={"email_provider": "file", "dev_mail_dir": tmp_path, "email_dns_check": False}
    )
    return Mail(settings=settings, box=tmp_path, app=create_app(settings))


def _link(text: str, path: str) -> str:
    match = re.search(rf"https://localhost/{path}\?token=([A-Za-z0-9_-]+)", text)
    assert match, f"no {path} link in the message"
    return match.group(1)


async def _rows(admin_id: uuid.UUID) -> list[EmailMessage]:
    async with session_scope() as db:
        return list(
            (
                await db.execute(
                    select(EmailMessage)
                    .where(EmailMessage.admin_id == admin_id)
                    .order_by(EmailMessage.id)
                )
            ).scalars()
        )


async def _verify(mail: Mail, owner: SignedIn) -> None:
    async with mail.client(owner) as client:
        started = await client.post(f"{AUTH}/email/verify/start", headers=owner.headers())
        assert started.status_code == 202, started.text
        token = _link(mail.last(), "verify-email")
        confirmed = await client.post(f"{AUTH}/email/verify/confirm", json={"token": token})
        assert confirmed.status_code == 204, confirmed.text


# ---------------------------------------------------------------------------
# Registration: an owner's invitation (F8.AC15), now by email too
# ---------------------------------------------------------------------------


async def test_an_emailed_invitation_verifies_the_address_on_enrolment(
    owner: SignedIn, mail: Mail
) -> None:
    address = helpers.new_email("invite")
    async with mail.client(owner) as client:
        created = await client.post(
            ADMINS,
            json={"email": address, "display_name": "Invitee", "send_email": True},
            headers=owner.headers(),
        )
    assert created.status_code == 201, created.text
    body = created.json()
    assert (body["email_sent"], body["email_error"], body["email_domain"]) == (
        True,
        None,
        "skipped",
    )
    admin_id = uuid.UUID(body["admin"]["id"])
    message = mail.last()
    assert f"To: {address}" in message
    match = re.search(r"/enroll\?token=([A-Za-z0-9_-]+)&ev=([A-Za-z0-9_-]+)", message)
    assert match, "the emailed link carries the address token"
    assert match.group(1) == helpers.token_from(body["enrollment_url"])

    async with mail.client() as invitee:
        enrolled = await invitee.post(
            f"{AUTH}/enroll",
            json={
                "token": match.group(1),
                "password": helpers.STRONG_PASSWORD,
                "email_token": match.group(2),
            },
        )
    assert enrolled.status_code == 200, enrolled.text
    assert (await helpers.reload_admin(admin_id)).email_verified_at is not None
    rows = await _rows(admin_id)
    assert [(r.purpose, r.status, r.provider) for r in rows] == [("invite", "sent", "file")]


async def test_a_copied_setup_link_does_not_verify_the_address(owner: SignedIn, mail: Mail) -> None:
    async with mail.client(owner) as client:
        created = await client.post(
            ADMINS,
            json={"email": helpers.new_email("copied"), "display_name": "Copied"},
            headers=owner.headers(),
        )
    assert created.status_code == 201
    assert created.json()["email_sent"] is False
    assert mail.messages() == []
    async with mail.client() as invitee:
        enrolled = await invitee.post(
            f"{AUTH}/enroll",
            json={
                "token": helpers.token_from(created.json()["enrollment_url"]),
                "password": helpers.STRONG_PASSWORD,
            },
        )
    assert enrolled.status_code == 200
    admin = await helpers.reload_admin(uuid.UUID(created.json()["admin"]["id"]))
    assert admin.email_verified_at is None


@pytest.mark.parametrize(
    ("address", "code"),
    [("someone@mailinator.com", "DISPOSABLE_DOMAIN"), ("someone@gmial.com", "LIKELY_TYPO")],
)
async def test_a_questionable_address_never_becomes_an_account(
    owner: SignedIn, mail: Mail, address: str, code: str
) -> None:
    async with mail.client(owner) as client:
        refused = await client.post(
            ADMINS, json={"email": address, "display_name": "Nope"}, headers=owner.headers()
        )
    assert refused.status_code == 422
    assert refused.json()["errors"][0]["code"] == code
    async with session_scope() as db:
        assert (await db.execute(select(Admin).where(Admin.email == address))).first() is None


async def test_the_owner_may_confirm_a_questioned_domain(owner: SignedIn, mail: Mail) -> None:
    address = f"t-{uuid.uuid4().hex[:8]}@gmial.com"
    try:
        async with mail.client(owner) as client:
            created = await client.post(
                ADMINS,
                json={"email": address, "display_name": "Typo", "confirm_domain": True},
                headers=owner.headers(),
            )
        assert created.status_code == 201, created.text
    finally:
        async with session_scope() as db:
            await db.execute(delete(Admin).where(Admin.email == address))


# ---------------------------------------------------------------------------
# Verification from Settings
# ---------------------------------------------------------------------------


async def test_an_address_is_verified_by_the_link_sent_to_it(owner: SignedIn, mail: Mail) -> None:
    await _verify(mail, owner)
    async with mail.client(owner) as client:
        me = (await client.get(f"{AUTH}/me")).json()
        assert (me["email_verified"], me["email_available"]) == (True, True)
        reused = await client.post(
            f"{AUTH}/email/verify/confirm", json={"token": _link(mail.last(), "verify-email")}
        )
    assert reused.status_code == 404
    assert "admin.email_verified" in await helpers.audit_actions(owner.id)


async def test_without_email_configured_a_link_cannot_be_sent(
    owner: SignedIn, db_client: AsyncClient
) -> None:
    response = await db_client.post(f"{AUTH}/email/verify/start", headers=owner.headers())
    assert response.status_code == 503
    assert response.json()["code"] == "DEPENDENCY_UNAVAILABLE"


async def test_a_made_up_token_verifies_nothing(mail: Mail) -> None:
    async with mail.client() as client:
        response = await client.post(f"{AUTH}/email/verify/confirm", json={"token": "x" * 43})
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# The account holder's channel: resets and sign-in alerts by email
# ---------------------------------------------------------------------------


async def test_email_can_be_chosen_only_once_verified_and_the_choice_is_audited(
    owner: SignedIn, mail: Mail
) -> None:
    async with mail.client(owner) as client:
        early = await client.patch(
            f"{AUTH}/me/preferences", json={"recovery_channel": "email"}, headers=owner.headers()
        )
        assert early.status_code == 422
        assert early.json()["errors"][0]["code"] == "CHANNEL_NOT_VERIFIED"
    await _verify(mail, owner)
    async with mail.client(owner) as client:
        chosen = await client.patch(
            f"{AUTH}/me/preferences", json={"recovery_channel": "email"}, headers=owner.headers()
        )
    assert chosen.status_code == 200, chosen.text
    assert chosen.json()["recovery_channel"] == "email"
    details = await helpers.audit_details(owner.id, "admin.account_channel_changed")
    assert details[-1] == {"recovery_channel": {"old": "telegram", "new": "email"}}


async def test_a_reset_link_goes_by_email_when_that_is_the_choice(
    owner: SignedIn, mail: Mail
) -> None:
    await _verify(mail, owner)
    async with mail.client(owner) as client:
        await client.patch(
            f"{AUTH}/me/preferences", json={"recovery_channel": "email"}, headers=owner.headers()
        )
        response = await client.post(f"{AUTH}/reset/request", json={"email": owner.email})
    assert response.status_code == 202
    message = mail.last()
    assert "Subject: Reset your Tracelet password" in message
    assert _link(message, "reset")
    requested = await helpers.audit_details(owner.id, "admin.password_reset_requested")
    assert requested[-1] == {"channel": "email", "delivery": "queued"}
    delivered = await helpers.audit_details(owner.id, "admin.password_reset_delivered")
    assert delivered[-1] == {"channel": "email", "delivered": True}


async def test_a_sign_in_alert_arrives_when_asked_for(
    owner: SignedIn, mail: Mail, totp_clock: TotpClock
) -> None:
    await _verify(mail, owner)
    async with mail.client(owner) as client:
        enabled = await client.patch(
            f"{AUTH}/me/preferences",
            json={"recovery_channel": "email", "signin_alerts": True},
            headers=owner.headers(),
        )
        assert enabled.status_code == 200, enabled.text
    async with mail.client() as elsewhere:
        await helpers.sign_in(
            elsewhere,
            email=owner.email,
            password=owner.password,
            secret=owner.secret,
            admin_id=owner.id,
            clock=totp_clock,
        )
    alert = mail.last()
    assert "Subject: New sign-in to Tracelet" in alert
    assert "password and authenticator" in alert
    sent = await helpers.audit_details(owner.id, "admin.signin_alert_sent")
    assert sent[-1] == {"channel": "email", "sent": True}


async def test_alerts_need_a_verified_channel(owner: SignedIn, mail: Mail) -> None:
    async with mail.client(owner) as client:
        refused = await client.patch(
            f"{AUTH}/me/preferences", json={"signin_alerts": True}, headers=owner.headers()
        )
    assert refused.status_code == 422
    assert refused.json()["errors"][0]["code"] == "NO_VERIFIED_CHANNEL"


# ---------------------------------------------------------------------------
# Delivery outcomes (decision 4)
# ---------------------------------------------------------------------------


async def test_a_hard_bounce_unverifies_the_address_and_says_why(
    owner: SignedIn, integration_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with session_scope() as db:
        await db.execute(
            update(Admin).where(Admin.id == owner.id).values(email_verified_at=Admin.created_at)
        )
        db.add(
            EmailMessage(
                admin_id=owner.id,
                purpose="verify",
                recipient=owner.email,
                provider="brevo",
                provider_message_id="<bounce@relay>",
            )
        )

    async def bounced(_settings: Settings, message_id: str) -> mailer.Outcome:
        assert message_id == "<bounce@relay>"
        return mailer.Outcome(status="bounced", reason="550 5.1.1 no such user")

    monkeypatch.setattr(mailer, "outcome", bounced)
    brevo = integration_settings.model_copy(
        update={
            "email_provider": "brevo",
            "brevo_api_key": SecretStr("xkeysib-test"),
            "email_from": "no-reply@soliton.in",
        }
    )
    assert await channels.run_delivery_check_once(brevo) >= 1

    admin = await helpers.reload_admin(owner.id)
    assert admin.email_verified_at is None
    assert admin.email_bounced_at is not None
    assert admin.email_bounce_reason == "bounced: 550 5.1.1 no such user"
    rows = await _rows(owner.id)
    assert rows[-1].status == "bounced"
    assert await helpers.audit_details_for_target(owner.id, "admin.email_bounced")


async def test_the_team_list_shows_each_address_state(owner: SignedIn) -> None:
    listed = (await owner.client.get(ADMINS)).json()
    mine = next(admin for admin in listed if admin["id"] == str(owner.id))
    assert (mine["email_verified"], mine["email_bounced"], mine["recovery_channel"]) == (
        False,
        False,
        "telegram",
    )
