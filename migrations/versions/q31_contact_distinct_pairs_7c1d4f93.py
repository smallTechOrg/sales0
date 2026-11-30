"""q31 (SMA-58): ``contact_distinct_pairs`` - two contacts a person said are not the same person (never suggested for
merging again).

Revision ID: q31_contact_distinct_pairs_7c1d4f93
Revises: q30_no_ai_high_5b2e8c47
Create Date: 2026-11-30
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "q31_contact_distinct_pairs_7c1d4f93"
down_revision: str | Sequence[str] | None = "q30_no_ai_high_5b2e8c47"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "contact_distinct_pairs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("contact_a_id", sa.Integer(), sa.ForeignKey("contacts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("contact_b_id", sa.Integer(), sa.ForeignKey("contacts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(80), nullable=False, server_default="team"),
        sa.UniqueConstraint("contact_a_id", "contact_b_id", name="uq_contact_distinct_pairs"),
    )
    op.create_index("ix_contact_distinct_pairs_contact_a_id", "contact_distinct_pairs", ["contact_a_id"])
    op.create_index("ix_contact_distinct_pairs_contact_b_id", "contact_distinct_pairs", ["contact_b_id"])


def downgrade() -> None:
    op.drop_table("contact_distinct_pairs")
