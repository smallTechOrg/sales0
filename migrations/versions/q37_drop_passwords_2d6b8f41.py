"""q37 (SMA-176): drop the unused ``team_members.password_hash`` / ``password_set_at``. Sign-in is Zer0-only
(docs/zer0-identity.md); nothing has read or written these columns since q34.

Revision ID: q37_drop_passwords_2d6b8f41
Revises: q36_meetings_5f1c7a93
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "q37_drop_passwords_2d6b8f41"
down_revision: str | Sequence[str] | None = "q36_meetings_5f1c7a93"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Plain DROP COLUMN (SQLite >= 3.35, no index on either column): no rebuild of a table many foreign keys reference.
    op.drop_column("team_members", "password_set_at")
    op.drop_column("team_members", "password_hash")


def downgrade() -> None:
    # The columns come back empty: the hashes are gone for good (and were unused).
    op.add_column("team_members", sa.Column("password_hash", sa.String(255), nullable=True))
    op.add_column("team_members", sa.Column("password_set_at", sa.DateTime(timezone=True), nullable=True))
