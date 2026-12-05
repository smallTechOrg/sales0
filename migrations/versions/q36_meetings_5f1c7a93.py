"""q36 (SMA-100): ``meetings`` and ``meeting_people`` - meetings held with a company, who was there, notes and the
pasted transcript.

Revision ID: q36_meetings_5f1c7a93
Revises: q35_company_contact_8b3e5d27
Create Date: 2026-12-05
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "q36_meetings_5f1c7a93"
down_revision: str | Sequence[str] | None = "q35_company_contact_8b3e5d27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "meetings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("held_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False, server_default="video"),
        sa.Column("notes", sa.Text()),
        sa.Column("transcript", sa.Text()),
        sa.Column("actor", sa.String(80), nullable=False, server_default="team"),
        sa.Column("actor_member_id", sa.Integer(), sa.ForeignKey("team_members.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_meetings_company_held", "meetings", ["company_id", "held_at"])
    op.create_index("ix_meetings_held", "meetings", ["held_at"])
    op.create_table(
        "meeting_people",
        sa.Column("meeting_id", sa.Integer(), sa.ForeignKey("meetings.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("contact_id", sa.Integer(), sa.ForeignKey("contacts.id", ondelete="CASCADE"), primary_key=True),
    )
    op.create_index("ix_meeting_people_contact_id", "meeting_people", ["contact_id"])


def downgrade() -> None:
    op.drop_table("meeting_people")
    op.drop_table("meetings")
