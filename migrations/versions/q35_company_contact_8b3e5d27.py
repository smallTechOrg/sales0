"""q35 (SMA-124): a company's own email and phone (``companies.email`` / ``companies.phone``), kept apart from its
people's. Moving the existing company-only "people" onto the company is done by the app at startup (it needs the
activity checks of ``services.crm.company_contacts``).

Revision ID: q35_company_contact_8b3e5d27
Revises: q34_zer0_identity_6a2c9e14
Create Date: 2026-12-05
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "q35_company_contact_8b3e5d27"
down_revision: str | Sequence[str] | None = "q34_zer0_identity_6a2c9e14"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # plain ADD COLUMN: no table rebuild of the FK-referenced ``companies``
    op.add_column("companies", sa.Column("email", sa.String(254)))
    op.add_column("companies", sa.Column("phone", sa.String(50)))


def downgrade() -> None:
    with op.batch_alter_table("companies") as batch:
        batch.drop_column("phone")
        batch.drop_column("email")
