"""SMA-187 Phase 4: the run gates of a scraper0 account (services.runs).

* a scraper0 account needs no connected sales0 browser locally (its readiness is the pre-flight on its runner), so the
  ``not_connected`` / ``needs_attention`` gates apply only to browser accounts; every other gate is unchanged;
* scraper0's own pause (``linkedin_accounts.scraper0_cooldown_until``) is a third cool-down candidate;
* a queued run of a scraper0 account says "Queued — reading through scraper0".

Real SQLite file migrated to head; the job runner's submit is recorded, never run; no scraper0, no network.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sales0.config import reset_settings
from sales0.db.engine import session_scope
from sales0.db.models import ScrapeRun, TeamMember
from sales0.errors import DomainError
from sales0.jobs.runner import get_runner
from sales0.services import keywords, linkedin_accounts, runs

T0 = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)  # 13:30 Asia/Kolkata
SENTINEL = "s0k_sentinel_never_logged_0123456789"


@pytest.fixture(autouse=True)
def _env(_isolated_runtime: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SALES0_SCRAPER0_BASE_URL", "http://127.0.0.1:5999")
    monkeypatch.setenv("SALES0_SCRAPER0_API_KEY", SENTINEL)
    monkeypatch.setenv("SALES0_SAFETY_COOLDOWN_MIN", "60")
    monkeypatch.setenv("SALES0_SAFETY_COOLDOWN_CHECKPOINT_MIN", "15")
    reset_settings()


@pytest.fixture
def submitted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(get_runner(), "submit", lambda name, fn: calls.append(name))
    return calls


def _hosted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SALES0_MODE", "hosted")
    reset_settings()


def _default_account(*, status: str, read_backend: str = "browser", keyword: bool = True) -> int:
    with session_scope() as db:
        if keyword:
            keywords.add_keyword(db, "ai workshop")
        db.add(TeamMember(id=7, name="Priya", email="priya@team.example", role="admin", active=True, created_at=T0))
        row = linkedin_accounts.resolve_account(db, None)
        row.owner_member_id = 7
        row.status = status
        row.last_error = "Checkpoint page at /checkpoint/x" if status == "needs_attention" else None
        aid = row.id
    if read_backend == "scraper0":
        with session_scope() as db:
            linkedin_accounts.set_read_backend(db, aid, "scraper0", None)
    return aid


def _eligibility(account_id: int | None = None, at: datetime = T0) -> runs.Eligibility:
    with session_scope() as db:
        return runs.run_eligibility(db, now=at, account_id=account_id)


# ------------------------------------------------------------------ browser gates
@pytest.mark.parametrize("status", ["not_connected", "needs_attention"])
def test_a_scraper0_account_skips_the_local_browser_gates(db_url: str, status: str) -> None:
    aid = _default_account(status=status, read_backend="scraper0")
    e = _eligibility(aid)
    assert (e.can_run, e.reason_code, e.reason) == (True, None, None)


@pytest.mark.parametrize(("status", "code"), [("not_connected", "not_connected"), ("needs_attention", "needs_attention")])
def test_a_browser_account_keeps_the_browser_gates(db_url: str, status: str, code: str) -> None:
    aid = _default_account(status=status)
    e = _eligibility(aid)
    assert (e.can_run, e.reason_code) == (False, code)


def test_every_other_gate_still_applies_to_a_scraper0_account(db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    aid = _default_account(status="not_connected", read_backend="scraper0", keyword=False)
    assert _eligibility(aid).reason_code == "no_keywords"
    with session_scope() as db:
        keywords.add_keyword(db, "ai workshop")
    monkeypatch.setattr(get_runner(), "busy", lambda: "check")
    assert _eligibility(aid).reason_code is not None  # the JobRunner is busy locally
    monkeypatch.setattr(get_runner(), "busy", lambda: None)
    with session_scope() as db:
        linkedin_accounts.get_account(db, aid).disabled = True
        other = linkedin_accounts.add_account(db, "Other", backend="folder").id
    assert _eligibility(aid).reason_code == "account_disabled"
    with session_scope() as db:
        linkedin_accounts.get_account(db, aid).disabled = False
        db.add(ScrapeRun(trigger="manual", mode="live", status="running", started_at=T0, linkedin_account_id=other))
    assert _eligibility(aid).reason_code == "run_in_progress"


# ------------------------------------------------------------------ scraper0's pause
def test_scraper0_pause_refuses_runs_until_it_ends(db_url: str) -> None:
    aid = _default_account(status="connected", read_backend="scraper0")
    until = T0 + timedelta(minutes=40)
    with session_scope() as db:
        linkedin_accounts.note_scraper0_cooldown(db, aid, until, "captcha")
    e = _eligibility(aid, T0)
    assert (e.can_run, e.reason_code) == (False, "safety_cooldown")
    assert "14:10" in (e.reason or "")  # 08:40 UTC = 14:10 Asia/Kolkata
    with session_scope() as db:
        assert runs.safety_cooldown_until(db, T0, aid) == until
        assert runs.safety_cooldown_until(db, until, aid) is None  # ends exactly then
    assert _eligibility(aid, until + timedelta(seconds=1)).can_run is True


def test_the_later_of_sales0_and_scraper0_cool_downs_applies(db_url: str) -> None:
    aid = _default_account(status="connected", read_backend="scraper0")
    with session_scope() as db:
        db.add(ScrapeRun(trigger="manual", mode="live", status="aborted", abort_reason="captcha",
                         started_at=T0 - timedelta(minutes=2), finished_at=T0, linkedin_account_id=aid))
        # scraper0's pause ends earlier than sales0's own 60-minute captcha cool-down: sales0's applies
        linkedin_accounts.note_scraper0_cooldown(db, aid, T0 + timedelta(minutes=10), "captcha")
    with session_scope() as db:
        assert runs.safety_cooldown_until(db, T0 + timedelta(minutes=1), aid) == T0 + timedelta(minutes=60)
        # and a later scraper0 pause wins over sales0's own
        linkedin_accounts.note_scraper0_cooldown(db, aid, T0 + timedelta(hours=3), "checkpoint")
    with session_scope() as db:
        assert runs.safety_cooldown_until(db, T0 + timedelta(minutes=1), aid) == T0 + timedelta(hours=3)


def test_a_past_pause_does_not_block(db_url: str) -> None:
    aid = _default_account(status="connected", read_backend="scraper0")
    with session_scope() as db:
        linkedin_accounts.note_scraper0_cooldown(db, aid, T0 - timedelta(minutes=1), "rate_limited")
    assert _eligibility(aid, T0).can_run is True


def test_pause_of_one_account_never_blocks_another(db_url: str) -> None:
    aid = _default_account(status="connected", read_backend="scraper0")
    with session_scope() as db:
        other = linkedin_accounts.add_account(db, "Other", backend="folder").id
        linkedin_accounts.get_account(db, other).status = "connected"
        linkedin_accounts.note_scraper0_cooldown(db, aid, T0 + timedelta(hours=1), "captcha")
    assert _eligibility(aid).reason_code == "safety_cooldown"
    assert _eligibility(other).can_run is True


# ------------------------------------------------------------------ queue text
def test_local_start_run_of_a_scraper0_account_queues_through_scraper0(db_url: str, submitted: list[str]) -> None:
    aid = _default_account(status="not_connected", read_backend="scraper0")
    with session_scope() as db:
        view = runs.start_run(db, linkedin_account_id=aid)
    assert submitted == ["run"]  # local: the JobRunner starts it as today
    with session_scope() as db:
        run = db.get(ScrapeRun, view.id)
        assert (run.status, run.current_step, run.linkedin_account_id) == ("queued", runs.QUEUED_SCRAPER0, aid)
        assert run.current_step == "Queued — reading through scraper0"


def test_local_start_run_of_a_browser_account_is_unchanged(db_url: str, submitted: list[str]) -> None:
    _default_account(status="connected")
    with session_scope() as db:
        view = runs.start_run(db)
    with session_scope() as db:
        assert db.get(ScrapeRun, view.id).current_step == "Queued — starting the browser"


def test_hosted_start_run_queues_without_submitting(db_url: str, submitted: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    aid = _default_account(status="not_connected", read_backend="scraper0")
    _hosted(monkeypatch)
    with session_scope() as db:
        view = runs.start_run(db, linkedin_account_id=aid)
    assert submitted == []
    with session_scope() as db:
        assert db.get(ScrapeRun, view.id).current_step == "Queued — reading through scraper0"
        linkedin_accounts.set_read_backend(db, aid, "browser", None)
        assert runs.queued_step(db, aid, hosted=True) == "Queued — waiting for the laptop worker (`sales0 worker`)"


def test_start_run_refused_during_scraper0_pause_creates_no_run(db_url: str, submitted: list[str]) -> None:
    aid = _default_account(status="connected", read_backend="scraper0")
    with session_scope() as db:
        linkedin_accounts.note_scraper0_cooldown(db, aid, datetime.now(UTC) + timedelta(hours=1), "captcha")
    with session_scope() as db:
        with pytest.raises(DomainError) as err:
            runs.start_run(db, linkedin_account_id=aid)
        assert err.value.code == "safety_cooldown"
    with session_scope() as db:
        assert db.query(ScrapeRun).count() == 0
    assert submitted == []
