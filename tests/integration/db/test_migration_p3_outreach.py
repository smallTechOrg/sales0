"""Migration p3_outreach_a7c41e9d on a real SQLite file: upgrade, tables, downgrade."""

from __future__ import annotations

from alembic import command
from sqlalchemy import inspect

from sales0.db.engine import build_engine
from sales0.db.migrate_check import alembic_config, current_revision, head_revision

REVISION = "p3_outreach_a7c41e9d"
P3_TABLES = {
    "team_members",
    "gmail_connections",
    "message_templates",
    "decks",
    "outreach_messages",
    "outreach_events",
    "company_briefs",
}
# gmail_connections came in p3 and was dropped in q43 (SMA-235: Gmail comes from Zer0).
AT_HEAD = P3_TABLES - {"gmail_connections"}


def _tables(url: str) -> set[str]:
    engine = build_engine(url)
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_upgrade_creates_every_outreach_table_and_is_head(db_url: str) -> None:
    engine = build_engine(db_url)
    try:
        assert current_revision(engine) == head_revision()  # later phases chain after outreach
        insp = inspect(engine)
        cols = {c["name"] for c in insp.get_columns("outreach_messages")}
        assert {"state", "content_sha256", "send_outcome_unknown", "gmail_thread_id", "brief_json"} <= cols
        # The CRM links got their foreign keys in p6_crm_5b2e7d14 (Phase 2).
        fk_cols = {c for fk in insp.get_foreign_keys("outreach_messages") for c in fk["constrained_columns"]}
        assert {"member_id", "approved_by_member_id"} <= fk_cols <= {
            "member_id", "approved_by_member_id", "follow_up_of_id", "prospect_id", "enquiry_id", "company_id",
        }
    finally:
        engine.dispose()
    assert AT_HEAD <= _tables(db_url) and "gmail_connections" not in _tables(db_url)


def test_downgrade_removes_only_the_outreach_tables(db_url: str) -> None:
    cfg = alembic_config(db_url)
    command.downgrade(cfg, "0003_sheet_sync_state")
    remaining = _tables(db_url)
    assert remaining & P3_TABLES == set()
    assert {"enquiries", "keywords"} <= remaining
    command.upgrade(cfg, "head")
    assert AT_HEAD <= _tables(db_url)
