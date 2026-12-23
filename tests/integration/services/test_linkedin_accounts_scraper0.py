"""SMA-187 Phase 4: the per-account read backend (browser | scraper0), the scraper0 email and scraper0's own pause.

Real SQLite file migrated to head (q44); no scraper0, no browser, no network.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from structlog.testing import capture_logs

from sales0.config import reset_settings
from sales0.db.engine import session_scope
from sales0.db.models import LinkedInAccount, StatusHistory, TeamMember
from sales0.errors import DomainError
from sales0.services import linkedin_accounts
from sales0.services import session as session_service

T0 = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)
SENTINEL = "s0k_sentinel_never_logged_0123456789"


@pytest.fixture
def scraper0_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SALES0_SCRAPER0_BASE_URL", "http://127.0.0.1:5999")
    monkeypatch.setenv("SALES0_SCRAPER0_API_KEY", SENTINEL)
    reset_settings()


@pytest.fixture
def scraper0_off(monkeypatch: pytest.MonkeyPatch) -> None:
    # Empty (not unset): a developer's .env must not switch scraper0 on under the suite.
    monkeypatch.setenv("SALES0_SCRAPER0_BASE_URL", "")
    monkeypatch.setenv("SALES0_SCRAPER0_API_KEY", "")
    reset_settings()


def _member(email: str = "Priya@Team.Example", *, active: bool = True, mid: int = 7) -> int:
    with session_scope() as db:
        db.add(TeamMember(id=mid, name="Priya", email=email.lower(), role="admin", active=active, created_at=T0))
    return mid


def _account(owner: int | None = None, *, label: str = "Priya's LinkedIn", status: str = "connected") -> int:
    with session_scope() as db:
        view = linkedin_accounts.add_account(db, label, backend="folder", owner_member_id=owner)
        linkedin_accounts.get_account(db, view.id).status = status
        return view.id


# ------------------------------------------------------------------ defaults
def test_every_account_reads_with_the_browser_by_default(db_url: str) -> None:
    aid = _account()
    with session_scope() as db:
        views = linkedin_accounts.list_accounts(db)
        assert {v.read_backend for v in views} == {"browser"}
        assert all(v.scraper0_run_as is None and v.scraper0_cooldown_until is None for v in views)
        assert linkedin_accounts.read_backend_of(db, None) == "browser"
        assert linkedin_accounts.read_backend_of(db, aid) == "browser"
        assert linkedin_accounts.scraper0_account_ids(db) == set()


# ------------------------------------------------------------------ switching
def test_switch_to_scraper0_with_the_owner_email_and_back_erases_nothing(db_url: str, scraper0_on: None) -> None:
    owner = _member()
    aid = _account(owner)
    with session_scope() as db:
        row = linkedin_accounts.get_account(db, aid)
        before = (row.profile_dirname, row.session_state, row.backend, row.status)
        view = linkedin_accounts.set_read_backend(db, aid, "scraper0", None, now=T0)
        assert (view.read_backend, view.scraper0_run_as, view.scraper0_email) == ("scraper0", None, "priya@team.example")
        assert linkedin_accounts.read_backend_of(db, aid) == "scraper0"
        assert linkedin_accounts.scraper0_run_as(db, aid) == "priya@team.example"
        assert linkedin_accounts.scraper0_account_ids(db) == {aid}
    with session_scope() as db:  # survives a new session (stored, not cached)
        assert linkedin_accounts.account_view(db, aid).read_backend == "scraper0"
        view = linkedin_accounts.set_read_backend(db, aid, "browser", None, now=T0 + timedelta(minutes=1))
        assert view.read_backend == "browser"
        row = linkedin_accounts.get_account(db, aid)
        assert (row.profile_dirname, row.session_state, row.backend, row.status) == before
        assert linkedin_accounts.scraper0_account_ids(db) == set()
        history = db.scalars(
            select(StatusHistory).where(
                StatusHistory.entity_type == "linkedin_session",
                StatusHistory.entity_id == aid,
                StatusHistory.field == "read_backend",
            ).order_by(StatusHistory.id)
        ).all()
        assert [(h.from_value, h.to_value) for h in history] == [("browser", "scraper0"), ("scraper0", "browser")]


def test_an_explicit_email_is_trimmed_lower_cased_and_overrides_the_owner(db_url: str, scraper0_on: None) -> None:
    owner = _member()
    aid = _account(owner)
    with session_scope() as db:
        view = linkedin_accounts.set_read_backend(db, aid, " SCRAPER0 ", "  Priya.Runner@Example.COM ")
        assert (view.read_backend, view.scraper0_run_as, view.scraper0_email) == (
            "scraper0", "priya.runner@example.com", "priya.runner@example.com"
        )
        assert linkedin_accounts.scraper0_run_as(db, aid) == "priya.runner@example.com"
        # switching back keeps the stored email for next time; a blank email on scraper0 clears it (owner again)
        linkedin_accounts.set_read_backend(db, aid, "browser", "")
        assert linkedin_accounts.get_account(db, aid).scraper0_run_as == "priya.runner@example.com"
        view = linkedin_accounts.set_read_backend(db, aid, "scraper0", "")
        assert (view.scraper0_run_as, view.scraper0_email) == (None, "priya@team.example")


def test_an_account_with_no_owner_needs_an_email(db_url: str, scraper0_on: None) -> None:
    aid = _account(None)
    with session_scope() as db:
        assert linkedin_accounts.scraper0_run_as(db, aid) is None
        with pytest.raises(DomainError) as err:
            linkedin_accounts.set_read_backend(db, aid, "scraper0", None)
        assert err.value.code == "scraper0_email_missing"
        assert linkedin_accounts.read_backend_of(db, aid) == "browser"
        view = linkedin_accounts.set_read_backend(db, aid, "scraper0", "solo@example.com")
        assert view.scraper0_email == "solo@example.com"


def test_an_owner_who_left_the_team_gives_no_email(db_url: str, scraper0_on: None) -> None:
    owner = _member(active=False)
    aid = _account(owner)
    with session_scope() as db:
        assert linkedin_accounts.scraper0_run_as(db, aid) is None
        assert linkedin_accounts.account_view(db, aid).scraper0_email is None
        with pytest.raises(DomainError) as err:
            linkedin_accounts.set_read_backend(db, aid, "scraper0", None)
        assert err.value.code == "scraper0_email_missing"


@pytest.mark.parametrize("bad", ["not-an-email", "a@b", "two@@example.com", "sp ace@example.com", "x" * 250 + "@ex.com"])
def test_a_malformed_email_is_refused(db_url: str, scraper0_on: None, bad: str) -> None:
    aid = _account(_member())
    with session_scope() as db:
        with pytest.raises(DomainError) as err:
            linkedin_accounts.set_read_backend(db, aid, "scraper0", bad)
        assert err.value.code == "field_invalid"
        assert linkedin_accounts.read_backend_of(db, aid) == "browser"


@pytest.mark.parametrize("bad", ["", "laptop", "db", "folder", "scraper1"])
def test_an_unknown_backend_is_refused(db_url: str, scraper0_on: None, bad: str) -> None:
    aid = _account(_member())
    with session_scope() as db:
        with pytest.raises(DomainError) as err:
            linkedin_accounts.set_read_backend(db, aid, bad, None)
        assert err.value.code == "read_backend_invalid"


def test_scraper0_cannot_be_chosen_while_it_is_not_configured(db_url: str, scraper0_off: None) -> None:
    aid = _account(_member())
    with session_scope() as db:
        with pytest.raises(DomainError) as err:
            linkedin_accounts.set_read_backend(db, aid, "scraper0", None)
        assert err.value.code == "scraper0_not_configured"
        assert "SALES0_SCRAPER0_BASE_URL" in err.value.message and SENTINEL not in err.value.message
        assert linkedin_accounts.read_backend_of(db, aid) == "browser"
        # switching back to the browser is always allowed
        linkedin_accounts.get_account(db, aid).read_backend = "scraper0"
        assert linkedin_accounts.set_read_backend(db, aid, "browser", None).read_backend == "browser"


def test_unknown_stored_backend_reads_as_browser(db_url: str) -> None:
    aid = _account()
    with session_scope() as db:
        linkedin_accounts.get_account(db, aid).read_backend = "weird"
    with session_scope() as db:
        assert linkedin_accounts.read_backend_of(db, aid) == "browser"
        assert linkedin_accounts.account_view(db, aid).read_backend == "browser"


def test_the_email_is_never_logged(db_url: str, scraper0_on: None) -> None:
    aid = _account(_member())
    with capture_logs() as logs, session_scope() as db:
        linkedin_accounts.set_read_backend(db, aid, "scraper0", "secret.person@example.com")
    mine = [e for e in logs if e.get("event") == "linkedin_read_backend_set"]
    assert mine == [{"event": "linkedin_read_backend_set", "linkedin_account_id": aid, "read_backend": "scraper0",
                     "log_level": "info"}]
    assert "secret.person@example.com" not in repr(logs) and SENTINEL not in repr(logs)


# ------------------------------------------------------------------ scraper0's pause
def test_the_pause_is_kept_only_ever_later_and_clear_resets_it(db_url: str) -> None:
    aid = _account()
    later, earlier = T0 + timedelta(minutes=30), T0 + timedelta(minutes=10)
    with session_scope() as db:
        linkedin_accounts.note_scraper0_cooldown(db, aid, later, "captcha")
        linkedin_accounts.note_scraper0_cooldown(db, aid, earlier, "rate_limited")  # earlier: ignored
        linkedin_accounts.note_scraper0_cooldown(db, aid, None, "logout")  # nothing reported: ignored
    with session_scope() as db:
        view = linkedin_accounts.account_view(db, aid)
        assert (view.scraper0_cooldown_until, view.scraper0_cooldown_kind) == (later, "captcha")
        even_later = T0 + timedelta(hours=2)
        linkedin_accounts.note_scraper0_cooldown(db, aid, even_later.replace(tzinfo=None), "checkpoint")  # naive = UTC
        view = linkedin_accounts.account_view(db, aid)
        assert (view.scraper0_cooldown_until, view.scraper0_cooldown_kind) == (even_later, "checkpoint")
        linkedin_accounts.note_scraper0_cooldown(db, aid, None, None, clear=True)
    with session_scope() as db:
        row = db.get(LinkedInAccount, aid)
        assert (row.scraper0_cooldown_until, row.scraper0_cooldown_kind) == (None, None)
        # clear never touches sales0's own cool-down columns
        assert row.cooldown_until is None and row.last_stop_at is None


def test_pause_of_an_unknown_account_is_not_found(db_url: str) -> None:
    with session_scope() as db:
        with pytest.raises(DomainError) as err:
            linkedin_accounts.note_scraper0_cooldown(db, 9999, T0, "captcha")
        assert err.value.http_status == 404


# ------------------------------------------------------------------ backend-aware messages (services/session.py)
def test_messages_name_the_runner_login_for_a_scraper0_account(db_url: str, scraper0_on: None) -> None:
    aid = _account(_member())
    browser = _account(None, label="Browser one")
    with session_scope() as db:
        linkedin_accounts.set_read_backend(db, aid, "scraper0", None)
    with session_scope() as db:
        text = session_service.not_logged_in_message(db, aid)
        assert "press Sign in in the scraper0 runner app" in text and "priya@team.example's machine" in text
        assert "Connect LinkedIn" not in text
        assert session_service.not_logged_in_message(db, browser) == session_service.NOT_LOGGED_IN_MESSAGE
        assert session_service.not_logged_in_message() == session_service.NOT_LOGGED_IN_MESSAGE  # old callers
        msg = session_service.mark_needs_attention(db, "checkpoint", "https://www.linkedin.com/checkpoint/x", account_id=aid)
        assert "Sign in in the scraper0 runner app" in msg and "priya@team.example's machine" in msg
        assert "Connect LinkedIn" not in msg
        row = linkedin_accounts.get_account(db, aid)
        assert (row.status, row.safety_state, row.last_error) == ("needs_attention", "checkpoint", msg)
        browser_msg = session_service.mark_needs_attention(db, "captcha", "https://www.linkedin.com/checkpoint/y", account_id=browser)
        assert "Connect LinkedIn" in browser_msg


@pytest.mark.parametrize("kind", ["logout", "checkpoint", "captcha", "rate_limited", "error_streak"])
def test_safety_message_per_kind(db_url: str, kind: str) -> None:
    browser = session_service.safety_message(kind, "https://www.linkedin.com/checkpoint/challenge")
    scraper0 = session_service.safety_message(
        kind, "https://www.linkedin.com/checkpoint/challenge", read_backend="scraper0", email="a@example.com"
    )
    assert "/checkpoint/challenge" in scraper0
    assert "Connect LinkedIn" not in scraper0 and "sales0 Chrome window" not in scraper0
    if kind in ("logout", "checkpoint", "captcha"):
        assert "Connect LinkedIn" in browser
        assert "a@example.com's machine" in scraper0
    if kind == "rate_limited":
        assert "Check scraper0" in scraper0


def test_browser_actions_are_refused_for_a_scraper0_account(db_url: str, scraper0_on: None) -> None:
    aid = _account(_member())
    with session_scope() as db:
        linkedin_accounts.set_read_backend(db, aid, "scraper0", None)
    with session_scope() as db:
        for start in (session_service.start_connect, session_service.start_check):
            with pytest.raises(DomainError) as err:
                start(db, aid)
            assert err.value.code == "account_reads_through_scraper0"


def test_cli_target_lookup_tells_an_unknown_account_from_a_missing_email(db_url: str, scraper0_on: None) -> None:
    from sales0 import cli

    nobody = _account(None, label="Nobody")
    assert cli._scraper0_target_from_db(999999) is cli.SCRAPER0_NO_ACCOUNT
    assert cli._scraper0_target_from_db(nobody) is None  # exists, no scraper0 email
