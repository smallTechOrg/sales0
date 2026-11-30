"""Migration q32 (SMA-96): every reminder becomes a follow-up (a company reminder on the company's primary prospect),
with its date, note, owner as assignee and done state; the log entries point at the new follow-up; reminders is gone."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from alembic import command
from sqlalchemy import inspect, text

from sales0.db.engine import build_engine
from sales0.db.migrate_check import alembic_config
from tests.integration.db.test_migration_q17_company_model import NOW, _company, _prospect

PARENT = "q31_contact_distinct_pairs_7c1d4f93"
REV = "q32_assigned_followups_9e4b2a61"


def _seed(url: str) -> None:
    engine = build_engine(url)
    try:
        with engine.begin() as c:
            c.execute(text("INSERT INTO team_members (id, name, email, role, active, created_at, must_reset) "
                           "VALUES (7, 'Bhavya', 'b@team.example', 'member', TRUE, :d, FALSE)"), {"d": NOW})
            _company(c, 1, "Co1")
            _company(c, 2, "Co2")
            _prospect(c, 1, "Co1", 1)
            _prospect(c, 2, "Co2", 2, stage="contacted")
            _prospect(c, 3, "Co2 old", 2, status="closed", reason="no_response")
            ins = ("INSERT INTO reminders (id, subject_type, subject_id, company_id, prospect_id, due_on, note, source, created_by, "
                   "owner_member_id, done_at, created_at, updated_at) VALUES (:i, :st, :si, :c, :p, :d, :n, 'manual', 'team', :o, :done, :t, :t)")
            c.execute(text(ins), {"i": 1, "st": "prospect", "si": 1, "c": 1, "p": 1, "d": date(2026, 12, 3), "n": "Call Priya",
                                  "o": 7, "done": None, "t": NOW})
            c.execute(text(ins), {"i": 2, "st": "company", "si": 2, "c": 2, "p": None, "d": date(2026, 12, 4), "n": "Send the deck",
                                  "o": None, "done": None, "t": NOW})
            c.execute(text(ins), {"i": 3, "st": "prospect", "si": 1, "c": 1, "p": 1, "d": date(2026, 11, 1), "n": "Old",
                                  "o": None, "done": NOW, "t": NOW})
            c.execute(text("INSERT INTO follow_up_notes (id, prospect_id, company_id, raw_text, how, notes, happened_on, reminder_id, "
                           "structured_by, actor, created_at) VALUES (1, 1, 1, 'x', 'call', 'x', :d, 1, 'ai', 'team', :t)"),
                      {"d": date(2026, 11, 30), "t": NOW})
    finally:
        engine.dispose()


def test_reminders_become_follow_ups(db_url: str, tmp_path: Path) -> None:
    sqlite = db_url.startswith("sqlite")
    url = f"sqlite:///{tmp_path / 'q32.db'}" if sqlite else db_url
    cfg = alembic_config(url)
    if sqlite:
        command.upgrade(cfg, PARENT)
    else:
        command.downgrade(cfg, PARENT)
    _seed(url)
    command.upgrade(cfg, REV)
    engine = build_engine(url)
    try:
        with engine.connect() as c:
            rows = c.execute(text("SELECT id, prospect_id, kind, due_on, note, assignee_member_id, done_at FROM follow_ups ORDER BY due_on")).all()
            by_note = {r.note: r for r in rows}
            assert set(by_note) == {"Call Priya", "Send the deck", "Old"}
            assert (by_note["Call Priya"].prospect_id, by_note["Call Priya"].kind, by_note["Call Priya"].assignee_member_id) == (1, "custom", 7)
            assert by_note["Send the deck"].prospect_id == 2  # the company's open prospect, not the closed one
            assert by_note["Old"].done_at is not None
            assert c.execute(text("SELECT follow_up_id FROM follow_up_notes WHERE id = 1")).scalar() == by_note["Call Priya"].id
            assert str(c.execute(text("SELECT next_follow_up_on FROM prospects WHERE id = 2")).scalar())[:10] == "2026-12-04"
        assert "reminders" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()
    command.downgrade(cfg, PARENT)  # the downgrade runs (the reminders table comes back empty)
    command.upgrade(cfg, "head")
