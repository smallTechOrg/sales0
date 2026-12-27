"""q47 (SMA-270): ``keywords.trial``.

Keywords added from the AI keyword ideas run as a trial on their first 50 posts; then the team keeps or pauses them.
One in-place boolean column (``NOT NULL default false``): every existing keyword reads as not on trial. Downgrade drops
it (native ``DROP COLUMN``).

Revision ID: q47_kw_trial_5e3a9c18
Revises: q46_member_log_8b2d4f17
Create Date: 2026-12-27
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "q47_kw_trial_5e3a9c18"
down_revision: str | Sequence[str] | None = "q46_member_log_8b2d4f17"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("keywords", sa.Column("trial", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    # Native DROP COLUMN (PostgreSQL; SQLite >= 3.35: the column is neither indexed nor constrained).
    op.execute("ALTER TABLE keywords DROP COLUMN trial")
