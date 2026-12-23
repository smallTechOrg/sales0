"""Migration q45_s0_unreach_4c7a2e91 (SMA-187 Phase 4 fix): ``scraper0_run_state.unreachable_polls``, added in place
over a POPULATED q44 database: existing state rows survive and read 0, downgrade drops only the column, one head, no
drift. Runs on PostgreSQL too (``SALES0_TEST_POSTGRES_URL``) through the shared ``db_url`` fixture."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text

from sales0.db.engine import build_engine
from sales0.db.migrate_check import alembic_config
from tests.integration.db._drift import drift

PARENT = "q44_scraper0_6b1e9d27"
REV = "q45_s0_unreach_4c7a2e91"
NOW = "2026-12-23 08:00:00"


def _url(db_url: str, tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'q45.db'}" if db_url.startswith("sqlite") else db_url


def _to_parent(cfg, url: str) -> None:  # type: ignore[no-untyped-def]
    if url.endswith("q45.db"):
        command.upgrade(cfg, PARENT)
    else:  # the shared PostgreSQL test database sits at head
        command.downgrade(cfg, PARENT)


def _seed(url: str) -> None:
    engine = build_engine(url)
    try:
        with engine.begin() as c:
            c.execute(text("INSERT INTO scrape_runs (id, trigger, mode, status, started_at, worker_name) "
                           "VALUES (1, 'manual', 'live', 'running', :d, 'scraper0')"), {"d": NOW})
            c.execute(text("INSERT INTO scraper0_run_state (run_id, kind, phase, job_id, consecutive_errors, created_at, "
                           "updated_at) VALUES (1, 'discovery', 'poll', 'job_abc', 1, :d, :d)"), {"d": NOW})
    finally:
        engine.dispose()


def _rows(engine) -> list[tuple]:  # type: ignore[no-untyped-def]
    with engine.connect() as c:
        return [tuple(r) for r in c.execute(text(
            "SELECT run_id, kind, phase, job_id, consecutive_errors FROM scraper0_run_state ORDER BY run_id"))]


def test_upgrade_adds_the_counter_in_place_and_every_state_row_reads_zero(db_url: str, tmp_path: Path) -> None:
    url = _url(db_url, tmp_path)
    cfg = alembic_config(url)
    _to_parent(cfg, url)
    _seed(url)
    engine = build_engine(url)
    try:
        before = _rows(engine)
        command.upgrade(cfg, REV)
        assert _rows(engine) == before == [(1, "discovery", "poll", "job_abc", 1)]
        with engine.connect() as c:
            assert c.execute(text("SELECT unreachable_polls FROM scraper0_run_state WHERE run_id = 1")).scalar() == 0
        with engine.begin() as c:  # a row written without the column (older code) defaults to 0
            c.execute(text("INSERT INTO scrape_runs (id, trigger, mode, status, started_at) "
                           "VALUES (2, 'manual', 'live', 'queued', :d)"), {"d": NOW})
            c.execute(text("INSERT INTO scraper0_run_state (run_id, kind, created_at, updated_at) "
                           "VALUES (2, 'watch', :d, :d)"), {"d": NOW})
            assert c.execute(text("SELECT unreachable_polls FROM scraper0_run_state WHERE run_id = 2")).scalar() == 0
        command.upgrade(cfg, "head")
        assert drift(engine) == []
    finally:
        engine.dispose()


def test_downgrade_drops_only_the_counter_and_upgrades_again(db_url: str, tmp_path: Path) -> None:
    url = _url(db_url, tmp_path)
    cfg = alembic_config(url)
    _to_parent(cfg, url)
    _seed(url)
    engine = build_engine(url)
    try:
        before = _rows(engine)
        command.upgrade(cfg, REV)
        with engine.begin() as c:
            c.execute(text("UPDATE scraper0_run_state SET unreachable_polls = 2 WHERE run_id = 1"))
        command.downgrade(cfg, PARENT)
        assert "unreachable_polls" not in {col["name"] for col in inspect(engine).get_columns("scraper0_run_state")}
        assert _rows(engine) == before
        command.upgrade(cfg, "head")
        assert _rows(engine) == before
        assert drift(engine) == []
    finally:
        engine.dispose()


def test_q45_is_the_single_head_after_q44() -> None:
    script = ScriptDirectory.from_config(alembic_config("sqlite://"))
    assert len(script.get_heads()) == 1
    assert script.get_revision(REV).down_revision == PARENT
    assert REV in {rev.revision for rev in script.iterate_revisions(script.get_heads()[0], PARENT)}
