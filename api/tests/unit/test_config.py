"""Configuration validation.

Two things are guarded here, both of which cost a broken boot when they regress:

1. **Blank environment variables behave as unset.** ``.env.example`` ships every
   milestone-gated key present but blank, and says leaving them blank is correct.
   Without the ``mode="before"`` validator that is a boot failure for every
   optional typed field, arriving one milestone at a time (docs/ERRORS.md E5).

2. **The connection budget.** The pool is per process, so an innocent-looking
   worker-count change can silently starve ``pg_dump`` of a connection
   (docs/ERRORS.md E2).
"""

from __future__ import annotations

import pytest
from pydantic import SecretStr, ValidationError

from tracelet.config import Settings

# Keys .env.example ships blank until the milestone that needs them.
BLANK_IN_ENV_EXAMPLE = [
    "TRACELET_TELEGRAM_OWNER_CHAT_ID",  # int | None  -- the one that broke the boot
    "TRACELET_TELEGRAM_BOT_TOKEN",  # SecretStr | None
    "TRACELET_SESSION_SECRET",  # SecretStr | None
    "TRACELET_PEPPER_STABLE",
    "TRACELET_PEPPER_ROTATING",
    "TRACELET_PEPPER_FP",
]


@pytest.mark.parametrize("key", BLANK_IN_ENV_EXAMPLE)
def test_blank_env_var_is_treated_as_unset(key: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(key, "")
    settings = Settings()  # must not raise
    assert settings.telegram_owner_chat_id is None or isinstance(
        settings.telegram_owner_chat_id, int
    )


def test_whitespace_only_env_var_is_also_treated_as_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trailing space after `=` in a hand-edited .env is easy to introduce."""
    monkeypatch.setenv("TRACELET_TELEGRAM_OWNER_CHAT_ID", "   ")
    assert Settings().telegram_owner_chat_id is None


def test_a_real_value_still_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    """The blank-stripping must not swallow legitimate values."""
    monkeypatch.setenv("TRACELET_TELEGRAM_OWNER_CHAT_ID", "123456789")
    assert Settings().telegram_owner_chat_id == 123456789


def test_connection_budget_rejects_an_oversubscribed_pool() -> None:
    """E2: pool x workers must leave the maintenance reserve intact.

    10 x 4 = 40 against 24 - 4 = 20 available. A backup would fail at peak traffic,
    so this refuses to start instead.
    """
    with pytest.raises(ValidationError, match="Connection budget exceeded"):
        Settings(db_pool_max=10, web_concurrency=4)


def test_connection_budget_accepts_the_documented_defaults() -> None:
    """The defaults must actually be valid -- E2 was exactly this failing."""
    settings = Settings()
    peak = settings.db_pool_max * settings.web_concurrency
    available = settings.db_max_connections - settings.db_reserved_connections
    assert peak <= available, f"{peak} > {available}"


def test_pool_min_cannot_exceed_pool_max() -> None:
    with pytest.raises(ValidationError, match="must be >="):
        Settings(db_pool_min=10, db_pool_max=5)


def test_ip_ttl_cannot_outlive_visit_retention() -> None:
    """Two retention clocks, and the IP one has to be the shorter (ADR-0007).

    An IP TTL longer than the visit retention is meaningless: the row carrying the
    ciphertext is already gone.
    """
    with pytest.raises(ValidationError, match="cannot exceed"):
        Settings(retention_ip_days=200, retention_visit_days=180)


def test_require_names_the_variable_and_the_feature() -> None:
    """A milestone-gated secret must fail with an actionable message.

    Checked at the point of use rather than at boot, so an unconfigured feature
    does not prevent the process from starting.
    """
    settings = Settings()
    with pytest.raises(RuntimeError, match="TRACELET_TELEGRAM_BOT_TOKEN"):
        settings.require("telegram_bot_token", "Telegram notifications")


def test_secrets_are_not_exposed_by_repr() -> None:
    """A settings object reaching a log must not print its secrets."""
    settings = Settings(session_secret=SecretStr("super-secret-value"))
    dumped = repr(settings)
    assert "super-secret-value" not in dumped
    assert "**********" in dumped


@pytest.mark.parametrize(
    "site_address",
    ["localhost", "localhost:8443", "127.0.0.1", "tracelet.example.com", "sub.domain.example"],
)
def test_public_base_url_is_always_https(site_address: str) -> None:
    """docs/ERRORS.md E8 — there is no deployment where an http link is correct.

    Caddy terminates TLS on every path, including localhost through its internal
    CA. An http enrollment link is not merely untidy: the session cookie carries
    ``Secure``, so the browser refuses to store it and enrolment completes while
    silently failing to sign the admin in.
    """
    url = Settings(site_address=site_address).public_base_url
    assert url == f"https://{site_address}"
    assert not url.startswith("http://")


# --- the development tunnel (ADR-0025) -------------------------------------------


def test_the_tunnel_trust_is_refused_outside_development() -> None:
    with pytest.raises(ValidationError, match="development-only"):
        Settings(env="production", dev_trusted_tunnel="172.31.254.0/29")


@pytest.mark.parametrize("value", ["0.0.0.0/0", "8.8.8.0/24", "10.0.0.0/8", "not-a-network"])
def test_the_tunnel_network_must_be_small_and_private(value: str) -> None:
    with pytest.raises(ValidationError, match="TRACELET_DEV_TRUSTED_TUNNEL"):
        Settings(dev_trusted_tunnel=value)


def test_the_tunnel_network_parses_in_development(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRACELET_DEV_TRUSTED_TUNNEL", raising=False)
    settings = Settings(dev_trusted_tunnel="172.31.254.0/29")
    assert str(settings.trusted_tunnel) == "172.31.254.0/29"
    assert Settings().trusted_tunnel is None


# --- production refuses development defaults (M9, ADR-0026) ----------------------

_PRODUCTION_SECRETS = {
    "session_secret": SecretStr("s" * 64),
    "pepper_stable": SecretStr("a" * 64),
    "pepper_rotating": SecretStr("b" * 64),
    "pepper_fp": SecretStr("c" * 64),
    "database_url": SecretStr("postgresql+asyncpg://tracelet_app:x1@db:5432/tracelet"),
    "migrate_database_url": SecretStr("postgresql+psycopg://tracelet_migrate:x2@db:5432/tracelet"),
    "maint_database_url": SecretStr("postgresql+asyncpg://tracelet_maint:x3@db:5432/tracelet"),
    "site_address": "tracelet.duckdns.org",
}


def test_production_starts_with_every_secret_set() -> None:
    settings = Settings(env="production", **_PRODUCTION_SECRETS)  # type: ignore[arg-type]  # kwargs typed by the dict, not per field
    assert settings.is_production


def test_the_server_needs_no_migrate_credentials() -> None:
    """ERRORS E104: the running api is not given the migrate role; Alembic, in `cli`, reads
    TRACELET_MIGRATE_DATABASE_URL itself. Production must start without it."""
    values = {k: v for k, v in _PRODUCTION_SECRETS.items() if k != "migrate_database_url"}
    settings = Settings(env="production", **values)  # type: ignore[arg-type]  # as above
    assert settings.migrate_database_url is None


@pytest.mark.parametrize(
    ("field", "value", "named"),
    [
        ("pepper_stable", None, "TRACELET_PEPPER_STABLE is not set"),
        ("session_secret", SecretStr(""), "TRACELET_SESSION_SECRET is not set"),
        (
            "database_url",
            SecretStr("postgresql+asyncpg://tracelet_app:change-me-app@db:5432/tracelet"),
            "TRACELET_DATABASE_URL still has a change-me password",
        ),
        ("site_address", "localhost", "TRACELET_SITE_ADDRESS is a local address"),
    ],
)
def test_production_refuses_a_development_default(field: str, value: object, named: str) -> None:
    values: dict[str, object] = {**_PRODUCTION_SECRETS, field: value}
    with pytest.raises(ValidationError, match=named):
        Settings(env="production", **values)  # type: ignore[arg-type]  # as above


def test_development_still_boots_on_the_defaults() -> None:
    settings = Settings(
        env="development",
        database_url=SecretStr("postgresql+asyncpg://tracelet_app:change-me-app@db:5432/x"),
        session_secret=None,
    )
    assert not settings.is_production
