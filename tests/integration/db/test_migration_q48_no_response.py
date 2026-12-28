"""Migration q48_no_response_2d6b8e41 (SMA-281): ``leads.close_reason`` added in place, and existing Dormant closures
that never had a reply become No response (those that replied stay Dormant). Downgrade folds No response back into
Dormant and drops the column. One head, no drift. Runs on PostgreSQL too through the shared ``db_url`` fixture."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text

from sales0.db.engine import build_engine
from sales0.db.migrate_check import alembic_config
from tests.integration.db._drift import drift

PARENT = "q47_kw_trial_5e3a9c18"
REV = "q48_no_response_2d6b8e41"
NOW = "2026-12-28 08:00:00"
QUIET, REPLIED = 9481, 9482  # company ids


def _url(db_url: str, tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'q48.db'}" if db_url.startswith("sqlite") else db_url


def _to_parent(cfg, url: str) -> None:  # type: ignore[no-untyped-def]
    if url.endswith("q48.db"):
        command.upgrade(cfg, PARENT)
    else:  # the shared PostgreSQL test database sits at head
        command.downgrade(cfg, PARENT)


def _seed(url: str) -> None:
    engine = build_engine(url)
    try:
        with engine.begin() as c:
            for cid, name, responded in ((QUIET, "Quiet Co", None), (REPLIED, "Replied Co", NOW)):
                c.execute(text("INSERT INTO companies (id, name, name_key, stage, sub_status, off_ramp, created_at, updated_at) "
                               "VALUES (:id, :n, :k, 'prospect', 'final_follow_up', 'dormant', :d, :d)"),
                          {"id": cid, "n": name, "k": name.lower(), "d": NOW})
                c.execute(text("INSERT INTO prospects (id, name, company_id, status, closed_reason, closed_at, responded_at, "
                               "created_at, updated_at) VALUES (:id, :n, :cid, 'closed', 'dormant', :d, :r, :d, :d)"),
                          {"id": cid, "n": name, "cid": cid, "d": NOW, "r": responded})
    finally:
        engine.dispose()


def _clean(url: str) -> None:
    if not url.endswith("q48.db"):  # leave the shared database clean
        engine = build_engine(url)
        with engine.begin() as c:
            c.execute(text("DELETE FROM prospects WHERE id IN (9481, 9482)"))
            c.execute(text("DELETE FROM companies WHERE id IN (9481, 9482)"))
        engine.dispose()


def _state(engine) -> dict[int, tuple]:  # type: ignore[no-untyped-def]
    with engine.connect() as c:
        return {cid: (off, reason) for cid, off, reason in c.execute(text(
            "SELECT c.id, c.off_ramp, p.closed_reason FROM companies c JOIN prospects p ON p.company_id = c.id "
            "WHERE c.id IN (9481, 9482)"))}


def test_upgrade_splits_existing_dormant_by_whether_they_ever_replied(db_url: str, tmp_path: Path) -> None:
    url = _url(db_url, tmp_path)
    cfg = alembic_config(url)
    _to_parent(cfg, url)
    _seed(url)
    engine = build_engine(url)
    try:
        command.upgrade(cfg, REV)
        assert _state(engine) == {QUIET: ("no_response", "no_response"), REPLIED: ("dormant", "dormant")}
        assert "close_reason" in {col["name"] for col in inspect(engine).get_columns("leads")}
        command.upgrade(cfg, "head")
        assert drift(engine) == []
    finally:
        engine.dispose()
        _clean(url)


def test_downgrade_folds_no_response_back_and_upgrades_again(db_url: str, tmp_path: Path) -> None:
    url = _url(db_url, tmp_path)
    cfg = alembic_config(url)
    _to_parent(cfg, url)
    _seed(url)
    engine = build_engine(url)
    try:
        command.upgrade(cfg, REV)
        command.downgrade(cfg, PARENT)
        assert "close_reason" not in {col["name"] for col in inspect(engine).get_columns("leads")}
        assert _state(engine)[QUIET][0] == "dormant"
        command.upgrade(cfg, "head")
        assert _state(engine) == {QUIET: ("no_response", "no_response"), REPLIED: ("dormant", "dormant")}
        assert drift(engine) == []
    finally:
        engine.dispose()
        _clean(url)


def test_q48_is_the_single_head_after_q47() -> None:
    script = ScriptDirectory.from_config(alembic_config("sqlite://"))
    assert len(script.get_heads()) == 1
    assert script.get_revision(REV).down_revision == PARENT
    assert REV in {rev.revision for rev in script.iterate_revisions(script.get_heads()[0], PARENT)}
