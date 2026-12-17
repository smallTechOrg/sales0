"""q43 (SMA-235): drop the per-member Gmail connections. Gmail now comes from Zer0, which lends each member's mailbox
per call; the stored (encrypted) refresh tokens are deleted with the table. Sai approved the deletion (pilot users).

Downgrade recreates the empty table: the tokens are gone for good.

Revision ID: q43_drop_gmail_connections_3e8f1a5c
Revises: q42_li_connections_5d9a3f61
Create Date: 2026-12-18
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "q43_drop_gmail_connections_3e8f1a5c"
down_revision: str | Sequence[str] | None = "q42_li_connections_5d9a3f61"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_table("gmail_connections")


def downgrade() -> None:
    op.create_table(
        "gmail_connections",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "member_id", sa.Integer(), sa.ForeignKey("team_members.id", ondelete="CASCADE"), nullable=False, unique=True
        ),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("scopes", sa.JSON(), nullable=True),
        sa.Column("token_encrypted", sa.Text(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="connected"),
        sa.Column("connected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_error", sa.String(300), nullable=True),
        sa.CheckConstraint("status IN ('connected', 'needs_reauth', 'scope_insufficient', 'disconnected')",
                           name="ck_gmail_connections_status"),
    )
