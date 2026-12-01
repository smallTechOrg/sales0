"""q34 (Zer0 identity): ``team_members.zer0_tenant`` / ``zer0_sub`` (the Zer0 user a member is, unique per tenant)
and ``member_sessions.zer0_role`` (the role Zer0 granted at sign-in; NULL = a password session).

Revision ID: q34_zer0_identity_6a2c9e14
Revises: q33_analytics_events_4d8f1a62
Create Date: 2026-12-01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "q34_zer0_identity_6a2c9e14"
down_revision: str | Sequence[str] | None = "q33_analytics_events_4d8f1a62"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Plain ADD COLUMN + a unique index: no table rebuild (team_members is referenced by many foreign keys).
    op.add_column("team_members", sa.Column("zer0_tenant", sa.String(40), nullable=True))
    op.add_column("team_members", sa.Column("zer0_sub", sa.String(128), nullable=True))
    op.create_index("ix_team_members_zer0", "team_members", ["zer0_tenant", "zer0_sub"], unique=True)
    op.add_column("member_sessions", sa.Column("zer0_role", sa.String(10), nullable=True))


def downgrade() -> None:
    op.drop_column("member_sessions", "zer0_role")
    op.drop_index("ix_team_members_zer0", table_name="team_members")
    op.drop_column("team_members", "zer0_sub")  # plain DROP COLUMN (SQLite >= 3.35): no rebuild of a referenced table
    op.drop_column("team_members", "zer0_tenant")
