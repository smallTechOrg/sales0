"""SALES0_MODE=hosted: settings, URL building, and the boot-time refusals (no open mode / no Zer0 sign-in, no SQLite, no missing secret)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from sales0.config import Settings, StartupError, check_startup

KEY = SecretStr("not-a-real-key")
GOOD: dict[str, Any] = {
    "mode": "hosted",
    "anthropic_api_key": KEY,
    "database_url": "postgresql://u:p@db.internal:5432/sales0",
    "secret_key": "k" * 32,
    "public_base_url": "https://sales0.example.com",
    "worker_token": "w" * 40,
    "host": "0.0.0.0",
    "zer0_issuer": "https://zer0.test/",
    "zer0_client_id": "sales0",
    "zer0_client_secret": "s" * 32,
    "zer0_tenant": "smalltech",
}


def make(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **{**GOOD, **overrides})


def test_a_complete_hosted_configuration_boots() -> None:
    check_startup(make())


@pytest.mark.parametrize(
    ("override", "needle"),
    [
        ({"database_url": "sqlite:///x.db"}, "PostgreSQL"),
        ({"secret_key": None}, "SALES0_SECRET_KEY"),
        ({"public_base_url": "http://example.test"}, "https"),
        ({"public_base_url": None}, "https"),
        ({"worker_token": None}, "SALES0_WORKER_TOKEN"),
        ({"zer0_issuer": None}, "SALES0_ZER0_ISSUER"),
        ({"zer0_tenant": None}, "SALES0_ZER0_TENANT"),
        ({"zer0_client_id": None}, "SALES0_ZER0_CLIENT_ID"),
        ({"zer0_client_secret": None}, "SALES0_ZER0_CLIENT_SECRET"),
        ({"zer0_client_secret": "  "}, "SALES0_ZER0_CLIENT_SECRET"),
        ({"linkedin_mode": "fixture"}, "fixture"),
    ],
)
def test_hosted_mode_refuses_to_boot_half_configured(override: dict[str, Any], needle: str) -> None:
    with pytest.raises(StartupError, match=needle):
        check_startup(make(**override))


def test_hosted_mode_has_no_background_threads_by_construction() -> None:
    s = make(scheduler_enabled=True, reply_poll_minutes=10, sheet_sync_minutes=30)
    assert (s.scheduler_enabled, s.reply_poll_minutes, s.sheet_sync_minutes) == (False, 0, 0)
    local = Settings(_env_file=None, anthropic_api_key=KEY, scheduler_enabled=True, reply_poll_minutes=10)
    assert local.scheduler_enabled and local.reply_poll_minutes == 10 and not local.is_hosted


def test_the_worker_token_must_be_long() -> None:
    with pytest.raises(ValidationError, match="at least 32"):
        make(worker_token="short")
    assert make(worker_token="  ").worker_token is None


def test_bare_postgres_schemes_use_the_psycopg_driver() -> None:
    assert make(database_url="postgres://u:p@h/db").resolved_database_url == "postgresql+psycopg://u:p@h/db"
    assert make(database_url="postgresql://u:p@h/db").resolved_database_url == "postgresql+psycopg://u:p@h/db"
    assert make(database_url="postgresql+psycopg://u:p@h/db").resolved_database_url == "postgresql+psycopg://u:p@h/db"
    assert not make().is_sqlite


def test_db_parts_build_the_url_and_escape_the_password() -> None:
    s = make(db_host="10.1.2.3", db_password=SecretStr("p@ss/w:rd#1"), database_url="sqlite:///ignored.db")
    url = s.resolved_database_url
    assert url.startswith("postgresql+psycopg://sales0_app:") and "@10.1.2.3:5432/sales0" in url
    assert "p@ss/w:rd#1" not in url  # percent-escaped, never raw
    assert "sslmode=prefer" in url
    from sqlalchemy.engine import make_url

    assert make_url(url).password == "p@ss/w:rd#1"
    assert "p@ss" not in repr(s)  # SecretStr


def test_local_defaults_are_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SALES0_DATABASE_URL", raising=False)
    s = Settings(_env_file=None, anthropic_api_key=KEY)
    assert s.mode == "local" and s.worker_token is None and not s.auto_migrate
    assert s.resolved_database_url.startswith("sqlite:///") and s.is_sqlite


# ---------------------------------------------------------------------- Zer0 identity settings
ZER0 = {"zer0_issuer": "https://zer0.test/", "zer0_client_id": "sales0", "zer0_client_secret": "s" * 32, "zer0_tenant": "smalltech"}
NO_ZER0 = dict.fromkeys(ZER0)


def test_zer0_sign_in_is_the_only_login_for_hosted_mode() -> None:
    s = make()
    assert s.zer0_login_enabled and s.zer0_identity_enabled
    check_startup(s)
    with pytest.raises(StartupError, match="only login"):
        check_startup(make(**NO_ZER0, app_password="old-bootstrap-password"))  # the old variable is just ignored


def test_zer0_switches_need_every_part() -> None:
    none = make(**NO_ZER0)
    assert not none.zer0_identity_enabled and not none.zer0_login_enabled
    partial = make(zer0_issuer="https://zer0.test", zer0_tenant="smalltech", zer0_client_id="  ", zer0_client_secret="")
    assert partial.zer0_identity_enabled and not partial.zer0_login_enabled
    assert partial.zer0_client_id is None and partial.zer0_client_secret is None


def test_removed_switches_are_ignored() -> None:
    s = make(require_identity=False, legacy_login=True, app_password="x" * 12)
    for name in ("require_identity", "legacy_login", "app_password", "password_login_enabled"):
        assert not hasattr(s, name)
    check_startup(s)


def test_local_open_mode_only_on_loopback() -> None:
    local = Settings(_env_file=None, anthropic_api_key=KEY, host="127.0.0.1")
    check_startup(local)
    with pytest.raises(StartupError, match="public host"):
        check_startup(Settings(_env_file=None, anthropic_api_key=KEY, host="0.0.0.0"))
    check_startup(Settings(_env_file=None, anthropic_api_key=KEY, host="0.0.0.0", **ZER0))


def test_zer0_client_secret_is_a_secret() -> None:
    s = make(**ZER0)
    assert "s" * 32 not in repr(s) and s.zer0_client_secret.get_secret_value() == "s" * 32
