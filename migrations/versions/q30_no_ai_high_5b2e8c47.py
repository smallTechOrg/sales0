"""q30 (SMA-98): High priority is set by a person, never by automated triage.

From now on the triage guard caps the AI's priority at Medium. This migration downgrades the Highs the AI already gave:
an enquiry at High becomes Medium (its ``ai_priority`` too) unless a person set it - a priority change in
``status_history`` (the Inbox / company page edit), or a row that came from the team's Google Sheet or a CSV import.
Accepted enquiries are included. Prospects whose priority is derived from their enquiries are then re-derived; a
priority a person set on the company page (``priority_source = 'manual'``) is left alone.

The downgrade is not reversible (the AI's original High is not kept), so ``downgrade`` does nothing.

Revision ID: q30_no_ai_high_5b2e8c47
Revises: q29_contact_location_3e7a9b21
Create Date: 2026-11-30
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "q30_no_ai_high_5b2e8c47"
down_revision: str | Sequence[str] | None = "q29_contact_location_3e7a9b21"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RANK = {"high": 3, "medium": 2, "low": 1}


def upgrade() -> None:
    conn = op.get_bind()
    human_set = sa.text(
        "SELECT 1 FROM status_history h WHERE h.entity_type = 'enquiry' AND h.entity_id = enquiries.id AND h.field = 'priority'"
    )
    ids = [r[0] for r in conn.execute(sa.text(
        "SELECT id FROM enquiries WHERE priority = 'high' AND origin NOT IN ('sheet', 'import') "
        f"AND NOT EXISTS ({human_set.text})"
    ))]  # fmt: skip
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        conn.execute(
            sa.text("UPDATE enquiries SET priority = 'medium', ai_priority = CASE WHEN ai_priority = 'high' THEN 'medium' "
                    "ELSE ai_priority END WHERE id IN :ids").bindparams(sa.bindparam("ids", expanding=True)),
            {"ids": chunk},
        )  # fmt: skip
    # Re-derive the prospects whose (derived) priority came from those enquiries: the highest of their not-discarded
    # enquiries; none left -> keep what the team last saw (the same rule as services.crm.priority.refresh).
    prospects = conn.execute(sa.text("SELECT id, priority FROM prospects WHERE priority_source = 'derived' AND priority = 'high'"))
    for pid, current in list(prospects):
        values = [r[0] for r in conn.execute(sa.text(
            "SELECT priority FROM enquiries WHERE prospect_id = :p AND review_status != 'discarded' AND priority IS NOT NULL"
        ), {"p": pid})]  # fmt: skip
        best = max(values, key=lambda v: RANK.get(v, 0)) if values else None
        if best and best != current:
            conn.execute(sa.text("UPDATE prospects SET priority = :v WHERE id = :p"), {"v": best, "p": pid})


def downgrade() -> None:
    """Nothing to undo: the AI's original High is not kept."""
