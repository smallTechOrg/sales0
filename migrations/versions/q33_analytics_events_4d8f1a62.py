"""q33 (SMA-69): ``stage_events``, ``activity_events`` and ``note_readings`` - the structured activity record behind
Metrics and the Digest. Derived tables: the app fills them from the timeline, the enquiry history and the notes (at
startup and in the background), so this migration only creates them.

Revision ID: q33_analytics_events_4d8f1a62
Revises: q32_assigned_followups_9e4b2a61
Create Date: 2026-11-30
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "q33_analytics_events_4d8f1a62"
down_revision: str | Sequence[str] | None = "q32_assigned_followups_9e4b2a61"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "stage_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("entity", sa.String(10), nullable=False),
        sa.Column("entity_id", sa.Integer(), nullable=False),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="SET NULL")),
        sa.Column("prospect_id", sa.Integer(), sa.ForeignKey("prospects.id", ondelete="SET NULL")),
        sa.Column("enquiry_id", sa.Integer(), sa.ForeignKey("enquiries.id", ondelete="SET NULL")),
        sa.Column("from_stage", sa.String(20)),
        sa.Column("to_stage", sa.String(20), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("trigger", sa.String(8), nullable=False, server_default="person"),
        sa.Column("actor", sa.String(80), nullable=False, server_default="system"),
        sa.Column("actor_member_id", sa.Integer(), sa.ForeignKey("team_members.id", ondelete="SET NULL")),
        sa.Column("manual_override", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("channel", sa.String(20)),
        sa.Column("reason_category", sa.String(20)),
        sa.Column("reason_text", sa.String(500)),
        sa.Column("origin", sa.String(10), nullable=False),
        sa.Column("origin_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("origin", "origin_id", name="uq_stage_events_origin"),
    )
    op.create_index("ix_stage_events_company_occurred", "stage_events", ["company_id", "occurred_at"])
    op.create_index("ix_stage_events_entity_occurred", "stage_events", ["entity", "occurred_at"])
    op.create_index("ix_stage_events_to_occurred", "stage_events", ["to_stage", "occurred_at"])
    op.create_table(
        "activity_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("source_id", sa.Integer(), nullable=False),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="SET NULL")),
        sa.Column("prospect_id", sa.Integer(), sa.ForeignKey("prospects.id", ondelete="SET NULL")),
        sa.Column("contact_id", sa.Integer(), sa.ForeignKey("contacts.id", ondelete="SET NULL")),
        sa.Column("contact_name", sa.String(200)),
        sa.Column("channel", sa.String(10), nullable=False, server_default="other"),
        sa.Column("direction", sa.String(8), nullable=False, server_default="outbound"),
        sa.Column("event_type", sa.String(24), nullable=False),
        sa.Column("happened_on", sa.Date(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False, server_default="0.5"),
        sa.Column("read_by", sa.String(6), nullable=False, server_default="rules"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_activity_events_company_happened", "activity_events", ["company_id", "happened_on"])
    op.create_index("ix_activity_events_type_happened", "activity_events", ["event_type", "happened_on"])
    op.create_index("ix_activity_events_source", "activity_events", ["source", "source_id"])
    op.create_table(
        "note_readings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("source_id", sa.Integer(), nullable=False),
        sa.Column("text_hash", sa.String(16), nullable=False),
        sa.Column("read_by", sa.String(6), nullable=False),
        sa.Column("events", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.Text()),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("source", "source_id", name="uq_note_readings_source"),
    )


def downgrade() -> None:
    op.drop_table("note_readings")
    op.drop_table("activity_events")
    op.drop_table("stage_events")
