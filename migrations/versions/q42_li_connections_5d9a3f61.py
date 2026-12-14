"""q42 (SMA-208 / 222): "Connected on LinkedIn" per team member - a person can be connected to several teammates.
Connections ticked before this (one per person, with no team member) are kept as connections with no team member.

Revision ID: q42_li_connections_5d9a3f61
Revises: q41_deck_kind_7c1e4a92
Create Date: 2026-12-14
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "q42_li_connections_5d9a3f61"
down_revision: str | Sequence[str] | None = "q41_deck_kind_7c1e4a92"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    table = op.create_table(
        "contact_li_connections",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("contact_id", sa.Integer(), sa.ForeignKey("contacts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("member_id", sa.Integer(), sa.ForeignKey("team_members.id", ondelete="CASCADE"), nullable=True),
        sa.Column("connected_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("contact_id", "member_id", name="uq_contact_li_connections"),
    )
    op.create_index("ix_contact_li_connections_contact_id", "contact_li_connections", ["contact_id"])
    op.create_index("ix_contact_li_connections_member_id", "contact_li_connections", ["member_id"])
    bind = op.get_bind()
    contacts = sa.table("contacts", sa.column("id", sa.Integer()), sa.column("linkedin_connected", sa.Boolean()),
                        sa.column("linkedin_connected_at", sa.DateTime(timezone=True)))
    now = datetime.now(UTC)
    rows = [{"contact_id": cid, "member_id": None, "connected_at": at or now}
            for cid, at in bind.execute(sa.select(contacts.c.id, contacts.c.linkedin_connected_at).where(contacts.c.linkedin_connected.is_(True)))]
    if rows:
        op.bulk_insert(table, rows)


def downgrade() -> None:
    op.drop_index("ix_contact_li_connections_member_id", table_name="contact_li_connections")
    op.drop_index("ix_contact_li_connections_contact_id", table_name="contact_li_connections")
    op.drop_table("contact_li_connections")
