"""Migration q44_scraper0_6b1e9d27 (SMA-187 Phase 4): seven in-place columns on linkedin_accounts / worker_tasks and the
leaf table scraper0_run_state, upgraded over a POPULATED q43 database: every row and FK value survives, every account
reads ``browser``, the new table's CHECKs and cascade hold, downgrade / upgrade round trip, one head, no drift.

Synthetic rows only. Runs on PostgreSQL too (``SALES0_TEST_POSTGRES_URL``) through the shared ``db_url`` fixture."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from sales0.db.engine import build_engine
from sales0.db.migrate_check import alembic_config
from tests.integration.db._drift import assert_inline_fks_cascade, drift

PARENT = "q43_drop_gmail_3e8f1a5c"
REV = "q44_scraper0_6b1e9d27"
NOW = "2026-12-20 08:00:00"
ACCOUNT_COLUMNS = {"read_backend", "scraper0_run_as", "scraper0_cooldown_until", "scraper0_cooldown_kind"}
TASK_COLUMNS = {"read_backend", "scraper0_job_id", "scraper0_next_poll_at"}
ENCRYPTED = "gAAAAABsynthetic-encrypted-storage-state=="

COUNTED = ("linkedin_accounts", "team_members", "scrape_runs", "scrape_run_keywords", "seen_posts", "enquiries",
           "worker_tasks", "prospects", "keywords")


def _seed(url: str) -> None:
    engine = build_engine(url)
    try:
        with engine.begin() as c:
            c.execute(text("INSERT INTO team_members (id, name, email, role, active, created_at) "
                           "VALUES (7, 'Priya', 'priya@team.example', 'admin', TRUE, :d)"), {"d": NOW})
            c.execute(text("UPDATE linkedin_accounts SET status = 'connected', owner_member_id = 7 WHERE id = 1"))
            c.execute(text("INSERT INTO linkedin_accounts (id, label, owner_member_id, status, disabled, backend, session_state, "
                           "cooldown_until, safety_state, created_at, updated_at) VALUES (2, 'Cookie one', 7, 'needs_attention', "
                           "FALSE, 'db', :s, :d, 'captcha', :d, :d)"), {"s": ENCRYPTED, "d": NOW})
            c.execute(text("INSERT INTO linkedin_accounts (id, label, status, disabled, backend, profile_dirname, created_at, "
                           "updated_at) VALUES (3, 'Old', 'not_connected', TRUE, 'folder', 'linkedin-account-3', :d, :d)"),
                      {"d": NOW})
            c.execute(text("INSERT INTO keywords (id, text, text_key, active, created_at) "
                           "VALUES (1, 'ai workshop', 'ai workshop', TRUE, :d)"), {"d": NOW})
            for rid, aid, status in ((1, 1, "succeeded"), (2, 2, "aborted"), (3, None, "failed")):
                c.execute(text("INSERT INTO scrape_runs (id, trigger, mode, status, started_at, finished_at, posts_seen, "
                               "linkedin_account_id, page_loads, worker_name) VALUES (:i, 'manual', 'live', :st, :d, :d, 4, :a, 3, :w)"),
                          {"i": rid, "st": status, "d": NOW, "a": aid, "w": "laptop" if rid == 2 else None})
                c.execute(text("INSERT INTO scrape_run_keywords (id, run_id, keyword_id, keyword_text, status) "
                               "VALUES (:i, :i, 1, 'ai workshop', 'done')"), {"i": rid})
            c.execute(text("INSERT INTO seen_posts (id, fingerprint, content_hash, keyword_text, first_seen_at, last_seen_at, "
                           "first_run_id) VALUES (1, :f, :h, 'ai workshop', :d, :d, 1)"), {"f": "f" * 64, "h": "h" * 64, "d": NOW})
            c.execute(text("INSERT INTO enquiries (id, content_hash, raw_text, date_added, seen_post_id) "
                           "VALUES (1, :h, 'Acme wants a GenAI workshop', :d, 1)"), {"h": "h" * 64, "d": NOW})
            c.execute(text("INSERT INTO prospects (id, name, created_at, updated_at) VALUES (1, 'Acme', :d, :d)"), {"d": NOW})
            for tid, status, aid in ((1, "queued", 1), (2, "done", 2), (3, "claimed", None)):
                c.execute(text("INSERT INTO worker_tasks (id, kind, status, prospect_id, target_url, linkedin_account_id, "
                               "page_loads, created_at) VALUES (:i, 'company_page', :st, 1, "
                               "'https://www.linkedin.com/company/acme-example/', :a, :p, :d)"),
                          {"i": tid, "st": status, "a": aid, "p": tid - 1, "d": NOW})
    finally:
        engine.dispose()


def _counts(engine) -> dict[str, int]:  # type: ignore[no-untyped-def]
    with engine.connect() as c:
        return {t: c.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar_one() for t in COUNTED}


def _snapshot(engine) -> dict[str, list]:  # type: ignore[no-untyped-def]
    with engine.connect() as c:
        return {
            "accounts": [tuple(r) for r in c.execute(text(
                "SELECT id, label, owner_member_id, status, disabled, backend, profile_dirname, session_state, safety_state "
                "FROM linkedin_accounts ORDER BY id"))],
            "runs": [tuple(r) for r in c.execute(text(
                "SELECT id, status, linkedin_account_id, page_loads, worker_name, posts_seen FROM scrape_runs ORDER BY id"))],
            "rows": [tuple(r) for r in c.execute(text("SELECT id, run_id, keyword_id FROM scrape_run_keywords ORDER BY id"))],
            "enquiries": [tuple(r) for r in c.execute(text("SELECT id, seen_post_id FROM enquiries ORDER BY id"))],
            "seen": [tuple(r) for r in c.execute(text("SELECT id, first_run_id FROM seen_posts ORDER BY id"))],
            "tasks": [tuple(r) for r in c.execute(text(
                "SELECT id, status, prospect_id, linkedin_account_id, page_loads, target_url FROM worker_tasks ORDER BY id"))],
        }


def _url(db_url: str, tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'q44.db'}" if db_url.startswith("sqlite") else db_url


def _to_parent(cfg, url: str) -> None:  # type: ignore[no-untyped-def]
    if url.endswith("q44.db"):
        command.upgrade(cfg, PARENT)
    else:
        command.downgrade(cfg, PARENT)


def test_upgrade_keeps_every_row_and_every_account_reads_with_the_browser(db_url: str, tmp_path: Path) -> None:
    url = _url(db_url, tmp_path)
    cfg = alembic_config(url)
    _to_parent(cfg, url)
    _seed(url)
    engine = build_engine(url)
    try:
        before_counts, before = _counts(engine), _snapshot(engine)
        assert before_counts["linkedin_accounts"] == 3 and before_counts["worker_tasks"] == 3
        command.upgrade(cfg, REV)
        assert _counts(engine) == before_counts
        assert _snapshot(engine) == before
        insp = inspect(engine)
        assert ACCOUNT_COLUMNS <= {col["name"] for col in insp.get_columns("linkedin_accounts")}
        assert TASK_COLUMNS <= {col["name"] for col in insp.get_columns("worker_tasks")}
        with engine.connect() as c:
            assert c.execute(text("SELECT DISTINCT read_backend FROM linkedin_accounts")).scalars().all() == ["browser"]
            assert c.execute(text("SELECT COUNT(*) FROM linkedin_accounts WHERE scraper0_run_as IS NOT NULL "
                                  "OR scraper0_cooldown_until IS NOT NULL OR scraper0_cooldown_kind IS NOT NULL")).scalar() == 0
            assert c.execute(text("SELECT COUNT(*) FROM worker_tasks WHERE read_backend IS NOT NULL "
                                  "OR scraper0_job_id IS NOT NULL OR scraper0_next_poll_at IS NOT NULL")).scalar() == 0
            assert c.execute(text("SELECT session_state FROM linkedin_accounts WHERE id = 2")).scalar() == ENCRYPTED
            assert c.execute(text("SELECT COUNT(*) FROM scraper0_run_state")).scalar() == 0
        # a NEW account written without the column (as older code does) defaults to browser
        with engine.begin() as c:
            c.execute(text("INSERT INTO linkedin_accounts (id, label, status, disabled, backend, created_at, updated_at) "
                           "VALUES (4, 'New', 'not_connected', FALSE, 'folder', :d, :d)"), {"d": NOW})
            assert c.execute(text("SELECT read_backend FROM linkedin_accounts WHERE id = 4")).scalar() == "browser"
        command.upgrade(cfg, "head")  # later revisions (q45) complete the models' schema
        assert drift(engine) == []
        assert_inline_fks_cascade(engine)
    finally:
        engine.dispose()


def test_run_state_checks_defaults_and_cascade(db_url: str, tmp_path: Path) -> None:
    url = _url(db_url, tmp_path)
    cfg = alembic_config(url)
    _to_parent(cfg, url)
    _seed(url)
    command.upgrade(cfg, REV)
    engine = build_engine(url)
    try:
        with engine.begin() as c:
            if engine.dialect.name == "sqlite":
                c.execute(text("PRAGMA foreign_keys = ON"))
            c.execute(text("INSERT INTO scraper0_run_state (run_id, kind, created_at, updated_at) VALUES (1, 'discovery', :d, :d)"),
                      {"d": NOW})
            row = c.execute(text("SELECT phase, pass_index, budget_hit, cancel_sent, busy_retried, interval_waits, "
                                 "consecutive_errors, page_loads, lease_until FROM scraper0_run_state WHERE run_id = 1")).one()
            assert (row[0], row[1], bool(row[2]), bool(row[3]), bool(row[4]), row[5], row[6], row[7], row[8]) == (
                "preflight", 0, False, False, False, 0, 0, 0, None)
        for bad in ({"kind": "browser", "phase": "submit"}, {"kind": "watch", "phase": "sleeping"}):
            with pytest.raises(IntegrityError), engine.begin() as c:
                c.execute(text("INSERT INTO scraper0_run_state (run_id, kind, phase, created_at, updated_at) "
                               "VALUES (2, :k, :p, :d, :d)"), {"k": bad["kind"], "p": bad["phase"], "d": NOW})
        with pytest.raises(IntegrityError), engine.begin() as c:  # one row per run
            c.execute(text("INSERT INTO scraper0_run_state (run_id, kind, created_at, updated_at) VALUES (1, 'watch', :d, :d)"),
                      {"d": NOW})
        with engine.begin() as c:  # the run's deletion cascades its state row
            if engine.dialect.name == "sqlite":
                c.execute(text("PRAGMA foreign_keys = ON"))
            c.execute(text("DELETE FROM scrape_run_keywords WHERE run_id = 1"))
            c.execute(text("UPDATE seen_posts SET first_run_id = NULL WHERE first_run_id = 1"))
            c.execute(text("DELETE FROM scrape_runs WHERE id = 1"))
            assert c.execute(text("SELECT COUNT(*) FROM scraper0_run_state")).scalar() == 0
        assert "ix_scraper0_run_state_phase" in {ix["name"] for ix in inspect(engine).get_indexes("scraper0_run_state")}
    finally:
        engine.dispose()


def test_downgrade_drops_only_what_q44_added_and_upgrades_again(db_url: str, tmp_path: Path) -> None:
    url = _url(db_url, tmp_path)
    cfg = alembic_config(url)
    _to_parent(cfg, url)
    _seed(url)
    engine = build_engine(url)
    try:
        before_counts, before = _counts(engine), _snapshot(engine)
        command.upgrade(cfg, REV)
        with engine.begin() as c:
            c.execute(text("UPDATE linkedin_accounts SET read_backend = 'scraper0', scraper0_run_as = 'p@x.example' WHERE id = 1"))
            c.execute(text("INSERT INTO scraper0_run_state (run_id, kind, created_at, updated_at) VALUES (3, 'watch', :d, :d)"),
                      {"d": NOW})
        command.downgrade(cfg, PARENT)
        insp = inspect(engine)
        assert "scraper0_run_state" not in insp.get_table_names()
        assert not ACCOUNT_COLUMNS & {col["name"] for col in insp.get_columns("linkedin_accounts")}
        assert not TASK_COLUMNS & {col["name"] for col in insp.get_columns("worker_tasks")}
        assert _counts(engine) == before_counts
        assert _snapshot(engine) == before
        command.upgrade(cfg, "head")
        with engine.connect() as c:
            assert c.execute(text("SELECT DISTINCT read_backend FROM linkedin_accounts")).scalars().all() == ["browser"]
        assert _snapshot(engine) == before
        assert drift(engine) == []
        assert_inline_fks_cascade(engine)
    finally:
        engine.dispose()


def test_q44_follows_q43_on_a_single_line_of_revisions() -> None:
    script = ScriptDirectory.from_config(alembic_config("sqlite://"))
    assert len(script.get_heads()) == 1
    assert script.get_revision(REV).down_revision == PARENT
    assert REV in {rev.revision for rev in script.iterate_revisions(script.get_heads()[0], PARENT)}
