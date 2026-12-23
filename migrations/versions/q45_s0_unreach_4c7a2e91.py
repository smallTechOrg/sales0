"""q45 (SMA-187 Phase 4 fix): ``scraper0_run_state.unreachable_polls``.

The hosted step driver counts the consecutive polls of the job in flight that scraper0 did not answer (network error,
timeout, or an HTTP answer without a scraper0 error code, after the client's retries). The third ends the run
"scraper0 at <host> did not answer" instead of keeping the job until its wall limit. One in-place column on a leaf
table (``int NOT NULL default 0``): every existing state row reads 0. Downgrade drops it (native ``DROP COLUMN``).

Revision ID: q45_s0_unreach_4c7a2e91
Revises: q44_scraper0_6b1e9d27
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "q45_s0_unreach_4c7a2e91"
down_revision: str | Sequence[str] | None = "q44_scraper0_6b1e9d27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "scraper0_run_state", sa.Column("unreachable_polls", sa.Integer(), nullable=False, server_default="0")
    )


def downgrade() -> None:
    # Native DROP COLUMN (PostgreSQL; SQLite >= 3.35: the column is neither indexed nor constrained).
    op.execute("ALTER TABLE scraper0_run_state DROP COLUMN unreachable_polls")
