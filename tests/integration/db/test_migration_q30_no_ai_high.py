"""Migration q30 (SMA-98): the AI's Highs become Medium (accepted ones too); a High a person set (a priority change in
the history, a sheet row, an import) stays; derived prospect priorities follow, manual ones stay."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from sqlalchemy import text

from sales0.db.engine import build_engine
from sales0.db.migrate_check import alembic_config
from tests.integration.db.test_migration_q17_company_model import NOW, _company, _enquiry, _prospect

PARENT = "q29_contact_location_3e7a9b21"
REV = "q30_no_ai_high_5b2e8c47"


def _seed(url: str) -> None:
    engine = build_engine(url)
    try:
        with engine.begin() as c:
            for cid in (1, 2, 3):
                _company(c, cid, f"Co{cid}")
            _prospect(c, 1, "Co1", 1)  # derived: only AI Highs -> Medium
            _prospect(c, 2, "Co2", 2)  # derived: one human High -> stays High
            _prospect(c, 3, "Co3", 3)  # manual High on the company page -> stays
            c.execute(text("UPDATE prospects SET priority = 'high'"))
            c.execute(text("UPDATE prospects SET priority_source = 'manual' WHERE id = 3"))
            _enquiry(c, 1, prospect=1, company=1)  # AI High, accepted
            _enquiry(c, 2, prospect=1, company=1, review="pending_review")  # AI High, in review
            _enquiry(c, 3, prospect=2, company=2)  # High set by a person in the Inbox
            _enquiry(c, 4, prospect=2, company=2)  # AI High
            _enquiry(c, 5, prospect=None, company=None, review="pending_review")  # from the team's sheet
            _enquiry(c, 6, prospect=3, company=3)  # AI High under a manual prospect
            _enquiry(c, 7, prospect=None, company=None, review="pending_review")  # AI Low: untouched
            c.execute(text("UPDATE enquiries SET priority = 'high', ai_priority = 'high'"))
            c.execute(text("UPDATE enquiries SET priority = 'low', ai_priority = 'low' WHERE id = 7"))
            c.execute(text("UPDATE enquiries SET origin = 'sheet' WHERE id = 5"))
            c.execute(text("INSERT INTO status_history (entity_type, entity_id, field, from_value, to_value, changed_at) "
                           "VALUES ('enquiry', 3, 'priority', 'medium', 'high', :d)"), {"d": NOW})
    finally:
        engine.dispose()


def test_ai_highs_become_medium_and_human_ones_stay(db_url: str, tmp_path: Path) -> None:
    sqlite = db_url.startswith("sqlite")
    url = f"sqlite:///{tmp_path / 'q30.db'}" if sqlite else db_url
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
            enq = dict(c.execute(text("SELECT id, priority FROM enquiries")).all())
            ai = dict(c.execute(text("SELECT id, ai_priority FROM enquiries")).all())
            pro = dict(c.execute(text("SELECT id, priority FROM prospects")).all())
    finally:
        engine.dispose()
    assert enq == {1: "medium", 2: "medium", 3: "high", 4: "medium", 5: "high", 6: "medium", 7: "low"}
    assert ai[1] == "medium" and ai[3] == "high" and ai[7] == "low"
    assert pro == {1: "medium", 2: "high", 3: "high"}
    command.upgrade(cfg, "head")
