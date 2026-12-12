"""q40 (SMA-214): emails read from the team's Gmail for the metrics (``mail_touches``: one row per message about a
company we deal with, no body), and the "Connected on LinkedIn" checkbox on a person, with a suggestion a person
confirms when a logged LinkedIn message shows they are connected.

Revision ID: q40_mail_li_connect_8b2d4e17
Revises: q39_fu_log_media_3c7e1b85
Create Date: 2026-12-12
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "q40_mail_li_connect_8b2d4e17"
down_revision: str | Sequence[str] | None = "q39_fu_log_media_3c7e1b85"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "mail_touches",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("member_id", sa.Integer(), sa.ForeignKey("team_members.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("gmail_message_id", sa.String(120), nullable=False, unique=True),
        sa.Column("gmail_thread_id", sa.String(120)),
        sa.Column("direction", sa.String(8), nullable=False),
        sa.Column("address", sa.String(254), nullable=False),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), index=True),
        sa.Column("contact_id", sa.Integer(), sa.ForeignKey("contacts.id", ondelete="SET NULL")),
        sa.Column("prospect_id", sa.Integer(), sa.ForeignKey("prospects.id", ondelete="SET NULL")),
        sa.Column("subject", sa.String(200), nullable=False, server_default=""),
        sa.Column("happened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(10), nullable=False, server_default="pending"),
        sa.Column("reason", sa.String(200), nullable=False, server_default=""),
        sa.Column("decided_by", sa.String(80)),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_mail_touches_status", "mail_touches", ["status"])
    # plain ALTER TABLE ADD COLUMN (no table rebuild: on SQLite a rebuild would fire ON DELETE SET NULL on the rows that point
    # at a contact)
    op.add_column("contacts", sa.Column("linkedin_connected", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("contacts", sa.Column("linkedin_connected_at", sa.DateTime(timezone=True)))
    op.add_column("contacts", sa.Column("linkedin_suggested_on", sa.Date()))
    op.add_column("contacts", sa.Column("linkedin_suggested_why", sa.String(200)))
    op.add_column("contacts", sa.Column("linkedin_suggest_dismissed", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("contacts") as batch:
        for col in ("linkedin_suggest_dismissed", "linkedin_suggested_why", "linkedin_suggested_on", "linkedin_connected_at",
                    "linkedin_connected"):
            batch.drop_column(col)
    op.drop_index("ix_mail_touches_status", table_name="mail_touches")
    op.drop_table("mail_touches")
