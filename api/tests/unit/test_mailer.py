"""Email delivery (ADR-0035): Brevo's API, the development file sink, and outcomes.

The provider is substituted with an httpx MockTransport: the suite never sends a message.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from tracelet.config import Settings
from tracelet.notify import mailer

BREVO = Settings(
    email_provider="brevo",
    brevo_api_key=SecretStr("xkeysib-test-key"),
    email_from="no-reply@soliton.in",
)


def _message() -> mailer.Message:
    return mailer.reset_message(
        to="owner@soliton.in",
        name='Owner <b>"Name"</b>',
        url="https://tracelet.soliton.in/reset?token=abc&x=<y>",
        minutes=30,
    )


def test_the_html_twin_escapes_everything_it_shows() -> None:
    html = _message().html()
    assert "Owner &lt;b&gt;" in html
    assert "Owner <b>" not in html
    assert "&lt;y&gt;" in html
    assert "<script" not in html
    assert "<img" not in html, "no images, no tracking"


def test_a_message_never_renders_its_body() -> None:
    assert "token=abc" not in repr(_message())


async def test_the_file_sink_writes_an_eml_in_development(tmp_path: Path) -> None:
    settings = Settings(email_provider="file", dev_mail_dir=tmp_path)
    sent = await mailer.send(settings, _message())
    assert sent.provider == "file"
    files = sorted(str(path) for path in tmp_path.iterdir() if path.suffix == ".eml")  # noqa: ASYNC240 - test inspection after the awaited send
    assert len(files) == 1
    text = Path(files[0]).read_text(encoding="utf-8")  # noqa: ASYNC240 - as above
    assert "Subject: Reset your Tracelet password" in text
    assert "https://tracelet.soliton.in/reset?token=abc" in text


async def test_brevo_receives_one_plain_message_and_the_key_only_in_a_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"messageId": "<abc@smtp-relay.mailin.fr>"})

    monkeypatch.setattr(mailer, "transport", httpx.MockTransport(handler))
    sent = await mailer.send(BREVO, _message())
    assert sent.message_id == "<abc@smtp-relay.mailin.fr>"
    request = seen[0]
    assert str(request.url) == mailer.BREVO_SEND
    assert request.headers["api-key"] == "xkeysib-test-key"
    assert "xkeysib" not in str(request.url)
    body = json.loads(request.content)
    assert body["sender"] == {"name": "Tracelet", "email": "no-reply@soliton.in"}
    assert body["to"] == [{"email": "owner@soliton.in", "name": 'Owner <b>"Name"</b>'}]
    assert "reset" in body["tags"]


async def test_a_refusal_is_permanent_and_never_echoes_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"code": "invalid_parameter", "message": "sender is not valid"}
        )

    monkeypatch.setattr(mailer, "transport", httpx.MockTransport(handler))
    with pytest.raises(mailer.EmailError) as caught:
        await mailer.send(BREVO, _message())
    assert caught.value.permanent
    assert "sender is not valid" in str(caught.value)
    assert "xkeysib" not in str(caught.value)


async def test_a_server_error_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(502)
        return httpx.Response(201, json={"messageId": "<retried@relay>"})

    monkeypatch.setattr(mailer, "transport", httpx.MockTransport(handler))
    monkeypatch.setattr(mailer, "BACKOFF_BASE", 0.0)
    assert (await mailer.send(BREVO, _message())).message_id == "<retried@relay>"
    assert calls == 2


async def test_without_configuration_nothing_is_attempted() -> None:
    with pytest.raises(mailer.EmailError, match="not configured"):
        await mailer.send(Settings(), _message())


async def test_the_outcome_is_the_most_telling_event(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["messageId"] == "<m@relay>"
        return httpx.Response(
            200,
            json={
                "events": [
                    {"event": "requests"},
                    {"event": "delivered"},
                    {"event": "hardBounces", "reason": "550 5.1.1 no such user"},
                ]
            },
        )

    monkeypatch.setattr(mailer, "transport", httpx.MockTransport(handler))
    found = await mailer.outcome(BREVO, "<m@relay>")
    assert found == mailer.Outcome(status="bounced", reason="550 5.1.1 no such user")


async def test_no_events_yet_is_no_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        mailer,
        "transport",
        httpx.MockTransport(lambda _request: httpx.Response(200, json={"events": []})),
    )
    assert await mailer.outcome(BREVO, "<m@relay>") is None
