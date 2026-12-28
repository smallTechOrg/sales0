"""q48 (SMA-281): split "Dormant (no response)" into "No response" and "Dormant".

* ``leads.close_reason`` (nullable): a lead closed as No response says which one a person picked.
* Existing closures: a prospect closed as ``dormant`` / ``no_response``, and a company closed as ``dormant``, become
  ``no_response`` when the company never replied (no prospect with a response, no lead), else ``dormant``. This is the
  same rule ``company_projection.derive`` applies to older free-text close reasons, so the two agree.

Downgrade folds ``no_response`` back into ``dormant`` and drops the column (native ``DROP COLUMN``).

Revision ID: q48_no_response_2d6b8e41
Revises: q47_kw_trial_5e3a9c18
Create Date: 2026-12-28
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "q48_no_response_2d6b8e41"
down_revision: str | Sequence[str] | None = "q47_kw_trial_5e3a9c18"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# a company that replied: a prospect with a response, or any lead (on the company or one of its prospects)
_REPLIED = """(
    EXISTS (SELECT 1 FROM prospects rp WHERE rp.company_id = {cid} AND rp.responded_at IS NOT NULL)
    OR EXISTS (SELECT 1 FROM leads rl WHERE rl.company_id = {cid}
               OR rl.prospect_id IN (SELECT lp.id FROM prospects lp WHERE lp.company_id = {cid}))
)"""


def upgrade() -> None:
    op.add_column("leads", sa.Column("close_reason", sa.String(20), nullable=True))
    replied_p = _REPLIED.format(cid="prospects.company_id")
    op.execute(f"UPDATE prospects SET closed_reason = CASE WHEN {replied_p} THEN 'dormant' ELSE 'no_response' END "
               "WHERE status = 'closed' AND closed_reason IN ('dormant', 'no_response') AND company_id IS NOT NULL")
    replied_c = _REPLIED.format(cid="companies.id")
    op.execute(f"UPDATE companies SET off_ramp = 'no_response' WHERE off_ramp = 'dormant' AND NOT {replied_c}")


def downgrade() -> None:
    op.execute("UPDATE companies SET off_ramp = 'dormant' WHERE off_ramp = 'no_response'")
    # Native DROP COLUMN (PostgreSQL; SQLite >= 3.35: the column is neither indexed nor constrained).
    op.execute("ALTER TABLE leads DROP COLUMN close_reason")
