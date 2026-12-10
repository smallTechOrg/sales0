"""q38: drop the last password-login leftovers, the unused ``password_tokens`` table and
``team_members.must_reset``. Sign-in is Zer0-only (docs/zer0-identity.md); nothing has read or written either since q34.

Revision ID: q38_drop_password_leftovers_7e3a9c52
Revises: q37_drop_passwords_2d6b8f41
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "q38_drop_password_leftovers_7e3a9c52"
down_revision: str | Sequence[str] | None = "q37_drop_passwords_2d6b8f41"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_table("password_tokens")  # its index goes with it
    # Plain DROP COLUMN (SQLite >= 3.35; no index on it): no rebuild of a table many foreign keys reference.
    op.drop_column("team_members", "must_reset")


def downgrade() -> None:
    # Both come back empty (they were unused).
    op.add_column(
        "team_members", sa.Column("must_reset", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    op.create_table(
        "password_tokens",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("member_id", sa.Integer(), sa.ForeignKey("team_members.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by_member_id", sa.Integer(), sa.ForeignKey("team_members.id", ondelete="SET NULL")),
        sa.UniqueConstraint("token_hash", name="uq_password_tokens_token_hash"),
    )
    op.create_index("ix_password_tokens_member_id", "password_tokens", ["member_id"])
