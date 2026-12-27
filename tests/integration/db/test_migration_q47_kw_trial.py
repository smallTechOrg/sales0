"""Migration q47_kw_trial_5e3a9c18 (SMA-270): ``keywords.trial``, added in place over a POPULATED q46 database:
existing keywords survive and read false, downgrade drops only the column, one head, no drift. Runs on PostgreSQL too
(``SALES0_TEST_POSTGRES_URL``) through the shared ``db_url`` fixture."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text

from sales0.db.engine import build_engine
from sales0.db.migrate_check import alembic_config
from tests.integration.db._drift import drift

PARENT = "q46_member_log_8b2d4f17"
REV = "q47_kw_trial_5e3a9c18"
NOW = "2026-12-27 08:00:00"


def _url(db_url: str, tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'q47.db'}" if db_url.startswith("sqlite") else db_url


def _to_parent(cfg, url: str) -> None:  # type: ignore[no-untyped-def]
    if url.endswith("q47.db"):
        command.upgrade(cfg, PARENT)
    else:  # the shared PostgreSQL test database sits at head
        command.downgrade(cfg, PARENT)


def _seed(url: str) -> None:
    engine = build_engine(url)
    try:
        with engine.begin() as c:
            c.execute(text("INSERT INTO keywords (id, text, text_key, active, created_at) "
                           "VALUES (9471, 'Need AI trainer', 'need ai trainer', true, :d)"), {"d": NOW})
    finally:
        engine.dispose()


def _clean(url: str) -> None:
    if not url.endswith("q47.db"):  # leave the shared database clean
        engine = build_engine(url)
        with engine.begin() as c:
            c.execute(text("DELETE FROM keywords WHERE id = 9471"))
        engine.dispose()


def _rows(engine) -> list[tuple]:  # type: ignore[no-untyped-def]
    with engine.connect() as c:
        return [tuple(r) for r in c.execute(text("SELECT id, text, active FROM keywords WHERE id = 9471"))]


def test_upgrade_adds_trial_in_place_and_existing_keywords_are_not_on_trial(db_url: str, tmp_path: Path) -> None:
    url = _url(db_url, tmp_path)
    cfg = alembic_config(url)
    _to_parent(cfg, url)
    _seed(url)
    engine = build_engine(url)
    try:
        before = _rows(engine)
        command.upgrade(cfg, REV)
        assert _rows(engine) == before and len(before) == 1
        with engine.connect() as c:
            assert not c.execute(text("SELECT trial FROM keywords WHERE id = 9471")).scalar()
        command.upgrade(cfg, "head")
        assert drift(engine) == []
    finally:
        engine.dispose()
        _clean(url)


def test_downgrade_drops_only_trial_and_upgrades_again(db_url: str, tmp_path: Path) -> None:
    url = _url(db_url, tmp_path)
    cfg = alembic_config(url)
    _to_parent(cfg, url)
    _seed(url)
    engine = build_engine(url)
    try:
        before = _rows(engine)
        command.upgrade(cfg, REV)
        with engine.begin() as c:
            c.execute(text("UPDATE keywords SET trial = true WHERE id = 9471"))
        command.downgrade(cfg, PARENT)
        assert "trial" not in {col["name"] for col in inspect(engine).get_columns("keywords")}
        assert _rows(engine) == before
        command.upgrade(cfg, "head")
        assert _rows(engine) == before
        assert drift(engine) == []
    finally:
        engine.dispose()
        _clean(url)


def test_q47_is_the_single_head_after_q46() -> None:
    script = ScriptDirectory.from_config(alembic_config("sqlite://"))
    assert len(script.get_heads()) == 1
    assert script.get_revision(REV).down_revision == PARENT
    assert REV in {rev.revision for rev in script.iterate_revisions(script.get_heads()[0], PARENT)}
