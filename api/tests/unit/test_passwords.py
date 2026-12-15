"""Peppered password hashes and the extended strength rules (ADR-0036).

The pepper makes a stolen backup useless for guessing; a rotation verifies with the
previous pepper and upgrades at the next sign-in; a hash made with a pepper this server no
longer has fails closed. The strength rules refuse the obvious passwords that used to pass.
"""

from __future__ import annotations

import hashlib

import httpx
import pytest
from pydantic import SecretStr

from tracelet.auth import passwords
from tracelet.auth.service import validate_new_password, validate_password
from tracelet.config import Settings
from tracelet.errors import ValidationFailed

PASSWORD = "Brisk-Lantern-Harbour-42"


def _settings(**values: object) -> Settings:
    return Settings(**values)  # type: ignore[arg-type]  # test helper forwards typed kwargs


# --- the pepper -------------------------------------------------------------------


def test_without_a_pepper_hashes_are_plain_argon2id_as_before() -> None:
    settings = _settings()
    phc, params = passwords.make_hash(PASSWORD, settings)
    assert phc.startswith("$argon2id$")
    assert "pepper_id" not in params
    assert passwords.verify(phc, params, PASSWORD, settings)
    assert not passwords.verify(phc, params, PASSWORD + "x", settings)


def test_a_peppered_hash_needs_the_pepper() -> None:
    peppered = _settings(password_pepper=SecretStr("p" * 64))
    phc, params = passwords.make_hash(PASSWORD, peppered)
    assert params["pepper_id"] == hashlib.sha256(b"p" * 64).hexdigest()[:8]
    assert passwords.verify(phc, params, PASSWORD, peppered)
    # A stolen hash alone verifies nothing: without the pepper even the right password fails.
    assert not passwords.verify(phc, {}, PASSWORD, _settings())
    assert not passwords.verify(phc, params, PASSWORD, _settings())


def test_an_old_hash_is_upgraded_when_a_pepper_is_added() -> None:
    plain_phc, plain_params = passwords.make_hash(PASSWORD, _settings())
    peppered = _settings(password_pepper=SecretStr("p" * 64))
    assert passwords.verify(plain_phc, plain_params, PASSWORD, peppered)
    assert passwords.needs_upgrade(plain_phc, plain_params, peppered)


def test_a_rotation_verifies_with_the_previous_pepper_then_upgrades() -> None:
    old = _settings(password_pepper=SecretStr("o" * 64))
    phc, params = passwords.make_hash(PASSWORD, old)
    rotated = _settings(
        password_pepper=SecretStr("n" * 64), password_pepper_previous=SecretStr("o" * 64)
    )
    assert passwords.verify(phc, params, PASSWORD, rotated)
    assert passwords.needs_upgrade(phc, params, rotated)
    new_phc, new_params = passwords.make_hash(PASSWORD, rotated)
    assert not passwords.needs_upgrade(new_phc, new_params, rotated)


def test_a_hash_from_an_unknown_pepper_fails_closed() -> None:
    phc, params = passwords.make_hash(PASSWORD, _settings(password_pepper=SecretStr("a" * 64)))
    assert not passwords.verify(
        phc, params, PASSWORD, _settings(password_pepper=SecretStr("b" * 64))
    )


def test_the_pepper_is_never_rendered() -> None:
    current, _ = passwords.peppers(_settings(password_pepper=SecretStr("secret-pepper-value")))
    assert current is not None
    assert "secret-pepper-value" not in repr(current)


# --- strength ---------------------------------------------------------------------


def _codes(password: str, **kwargs: object) -> set[str]:
    try:
        validate_password(
            password,
            email="owner@example.test",
            site_address="tracelet.duckdns.org",
            **kwargs,  # type: ignore[arg-type]  # extra_hosts only
        )
    except ValidationFailed as caught:
        return {error.code for error in caught.errors}
    return set()


@pytest.mark.parametrize(
    "password", ["234567890123", "qwertyuiop12", "zyxwvutsrqpo", "asdfghjkl;'z"]
)
def test_runs_of_neighbouring_keys_are_too_predictable(password: str) -> None:
    assert "TOO_PREDICTABLE" in _codes(password)


@pytest.mark.parametrize(
    "password", ["Password2024!", "P@ssw0rd-2026", "Welcome@12345", "MyMonkey1234"]
)
def test_a_common_word_dressed_up_is_too_common(password: str) -> None:
    assert "TOO_COMMON" in _codes(password)


def test_a_long_passphrase_with_a_common_word_inside_is_fine() -> None:
    assert _codes("summer-of-quiet-lanterns-9") == set()


def test_twelve_random_digits_are_too_weak() -> None:
    assert _codes("284619375028") == {"TOO_WEAK"}


def test_every_host_this_deployment_answers_to_is_a_site_name() -> None:
    hosts = ("go.soliton.in", "tracelet.soliton.in")
    assert "CONTAINS_SITE_NAME" in _codes("Soliton-Harbour-Lantern-7", extra_hosts=hosts)
    assert "CONTAINS_SITE_NAME" not in _codes("Soliton-Harbour-Lantern-7")


def test_the_score_rises_with_length_and_variety() -> None:
    assert passwords.score("aaaaaaaaaaaa") == 0
    assert passwords.score("kxqmbvtrwplz") == 2
    assert passwords.score(PASSWORD) == 4


# --- the breach check (k-anonymity) -------------------------------------------------


def _range(password: str, *, count: int) -> httpx.MockTransport:
    digest = hashlib.sha1(password.encode()).hexdigest().upper()  # noqa: S324 - the protocol's hash

    def handler(request: httpx.Request) -> httpx.Response:
        # Only the five-character prefix ever leaves the server.
        assert request.url.path == f"/range/{digest[:5]}"
        assert password not in str(request.url)
        assert request.headers["add-padding"] == "true"
        body = f"0000000000000000000000000000000000A:0\n{digest[5:]}:{count}\n"
        return httpx.Response(200, text=body)

    return httpx.MockTransport(handler)


async def test_a_breached_password_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(passwords, "transport", _range(PASSWORD, count=3))
    settings = _settings(breached_password_check=True)
    with pytest.raises(ValidationFailed) as caught:
        await validate_new_password(PASSWORD, email="owner@example.test", settings=settings)
    assert [error.code for error in caught.value.errors] == ["BREACHED"]


async def test_a_padding_row_is_not_a_breach(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(passwords, "transport", _range(PASSWORD, count=0))
    assert await passwords.breached(PASSWORD, _settings(breached_password_check=True)) is False


async def test_an_unreachable_service_never_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unreachable", request=request)

    monkeypatch.setattr(passwords, "transport", httpx.MockTransport(down))
    settings = _settings(breached_password_check=True)
    assert await passwords.breached(PASSWORD, settings) is None
    await validate_new_password(PASSWORD, email="owner@example.test", settings=settings)


async def test_the_check_is_off_unless_production_or_asked() -> None:
    assert await passwords.breached(PASSWORD, _settings()) is None
