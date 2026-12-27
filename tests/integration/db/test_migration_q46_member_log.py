"""Migration q46_member_log_8b2d4f17 (SMA-265): ``member_log`` is created over a POPULATED q45 database and filled in
from the timeline (follow-ups a person marked done, follow-ups added for or given to someone); downgrade drops it; one
head, no drift. Runs on PostgreSQL too (``SALES0_TEST_POSTGRES_URL``) through the shared ``db_url`` fixture."""

from __future__ import annotations

import json
from pathlib import Path

from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text

from sales0.db.engine import build_engine
from sales0.db.migrate_check import alembic_config
from tests.integration.db._drift import drift

PARENT = "q45_s0_unreach_4c7a2e91"
REV = "q46_member_log_8b2d4f17"
T = "2026-12-20 10:00:00"


def _url(db_url: str, tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'q46.db'}" if db_url.startswith("sqlite") else db_url


def _to_parent(cfg, url: str) -> None:  # type: ignore[no-untyped-def]
    if url.endswith("q46.db"):
        command.upgrade(cfg, PARENT)
    else:
        command.downgrade(cfg, PARENT)


def _seed(url: str) -> None:
    engine = build_engine(url)
    ev = ("INSERT INTO timeline_events (subject_type, subject_id, prospect_id, kind, body, data, actor, actor_member_id, "
          "occurred_at, created_at) VALUES ('prospect', 901, 901, :k, 'x', :d, :a, :m, :t, :t)")
    try:
        with engine.begin() as c:
            for mid, name in ((901, "Ann"), (902, "Bob")):
                c.execute(text("INSERT INTO team_members (id, name, email, role, active, created_at) VALUES (:i, :n, :e, 'member', true, :t)"),
                          {"i": mid, "n": name, "e": f"{name.lower()}@q46.test", "t": T})
            c.execute(text("INSERT INTO companies (id, name, name_key, stage_source, created_at, updated_at) "
                           "VALUES (901, 'Q46 Co', 'q46 co', 'app', :t, :t)"), {"t": T})
            c.execute(text("INSERT INTO prospects (id, name, company_id, source, status, stage, created_at, updated_at) "
                           "VALUES (901, 'Q46 Co', 901, 'manual', 'open', 'contacted', :t, :t)"), {"t": T})
            rows = [
                ("follow_up_added", {"follow_up_id": 1, "assignee_member_id": 902}, "Ann", 901),  # added for Bob: counts
                ("follow_up_added", {"follow_up_id": 2, "assignee_member_id": 901}, "Ann", 901),  # her own: not
                ("note", {"follow_up_id": 1, "system": True, "assignee_member_id": 901}, "Bob", 902),  # Bob -> Ann
                ("follow_up_done", {"follow_up_id": 1}, "Ann", 901),  # done by a person: counts
                ("follow_up_done", {"follow_up_id": 2, "auto": True}, "Ann", 901),  # automatic: not
                ("follow_up_done", {"follow_up_id": 3}, "system", None),  # nobody signed in: not
            ]
            for k, d, a, m in rows:
                c.execute(text(ev), {"k": k, "d": json.dumps(d), "a": a, "m": m, "t": T})
    finally:
        engine.dispose()


def test_upgrade_recovers_from_the_timeline_and_downgrade_drops_it(db_url: str, tmp_path: Path) -> None:
    url = _url(db_url, tmp_path)
    cfg = alembic_config(url)
    _to_parent(cfg, url)
    _seed(url)
    engine = build_engine(url)
    try:
        command.upgrade(cfg, REV)
        with engine.connect() as c:
            got = [tuple(r) for r in c.execute(text(
                "SELECT kind, follow_up_id, from_member_id, to_member_id, actor_member_id, company_id, company_name, recovered "
                "FROM member_log WHERE company_id = 901 ORDER BY id"))]
        assert got == [
            ("assigned", 1, None, 902, 901, 901, "Q46 Co", True),
            ("assigned", 1, 902, 901, 902, 901, "Q46 Co", True),
            ("follow_up_done", 1, None, None, 901, 901, "Q46 Co", True),
        ]
        command.downgrade(cfg, PARENT)
        assert "member_log" not in inspect(engine).get_table_names()
        command.upgrade(cfg, "head")
        assert drift(engine) == []
    finally:
        engine.dispose()
        if not url.endswith("q46.db"):  # leave the shared database clean
            e2 = build_engine(url)
            with e2.begin() as c:
                c.execute(text("DELETE FROM member_log WHERE company_id = 901"))
                c.execute(text("DELETE FROM timeline_events WHERE prospect_id = 901"))
                c.execute(text("DELETE FROM prospects WHERE id = 901"))
                c.execute(text("DELETE FROM companies WHERE id = 901"))
                c.execute(text("DELETE FROM team_members WHERE id IN (901, 902)"))
            e2.dispose()


def test_q46_is_the_single_head_after_q45() -> None:
    script = ScriptDirectory.from_config(alembic_config("sqlite://"))
    assert len(script.get_heads()) == 1
    assert script.get_revision(REV).down_revision == PARENT
    assert REV in {rev.revision for rev in script.iterate_revisions(script.get_heads()[0], PARENT)}
