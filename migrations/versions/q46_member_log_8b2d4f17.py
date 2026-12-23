"""q46 (SMA-265): ``member_log`` - the permanent record of assignments and follow-ups done, per person.

Rows are only ever added (plain integer ids, no foreign keys, the company name kept as it was), so stage changes,
closing, reopening, board moves and company merges never erase or rewrite them. What older data still shows is filled
in (``recovered``): follow-ups a person marked done, and follow-ups added for / given to someone, from the timeline.
Company owners set before this were overwritten in place and are not recoverable, so older periods are partial.

Revision ID: q46_member_log_8b2d4f17
Revises: q45_s0_unreach_4c7a2e91
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "q46_member_log_8b2d4f17"
down_revision: str | Sequence[str] | None = "q45_s0_unreach_4c7a2e91"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    table = op.create_table(
        "member_log",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("subject", sa.String(12), nullable=False),
        sa.Column("company_id", sa.Integer(), nullable=True),
        sa.Column("company_name", sa.String(200), nullable=True),
        sa.Column("follow_up_id", sa.Integer(), nullable=True),
        sa.Column("from_member_id", sa.Integer(), nullable=True),
        sa.Column("to_member_id", sa.Integer(), nullable=True),
        sa.Column("actor_member_id", sa.Integer(), nullable=True),
        sa.Column("actor_label", sa.String(80), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("recovered", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_member_log_kind_occurred_at", "member_log", ["kind", "occurred_at"])
    rows = _recover(op.get_bind())
    if rows:
        op.bulk_insert(table, rows)


def _recover(bind: sa.Connection) -> list[dict]:
    ev = sa.table("timeline_events", sa.column("id", sa.Integer()), sa.column("kind", sa.String()), sa.column("data", sa.JSON()),
                  sa.column("actor", sa.String()), sa.column("actor_member_id", sa.Integer()), sa.column("occurred_at", sa.DateTime(timezone=True)),
                  sa.column("company_id", sa.Integer()), sa.column("prospect_id", sa.Integer()))  # fmt: skip
    pr = sa.table("prospects", sa.column("id", sa.Integer()), sa.column("company_id", sa.Integer()))
    co = sa.table("companies", sa.column("id", sa.Integer()), sa.column("name", sa.String()))
    names = dict(bind.execute(sa.select(co.c.id, co.c.name)).all())
    company_of = dict(bind.execute(sa.select(pr.c.id, pr.c.company_id)).all())
    now = datetime.now(UTC)
    out: list[dict] = []
    done_seen: set[int] = set()
    assignee: dict[int, int | None] = {}
    q = (sa.select(ev.c.kind, ev.c.data, ev.c.actor, ev.c.actor_member_id, ev.c.occurred_at, ev.c.company_id, ev.c.prospect_id)
         .where(ev.c.kind.in_(("follow_up_done", "follow_up_added", "note"))).order_by(ev.c.occurred_at, ev.c.id))  # fmt: skip
    for kind, data, actor, actor_id, at, cid, pid in bind.execute(q):
        d = data if isinstance(data, dict) else {}
        fid = d.get("follow_up_id")
        if not isinstance(fid, int):
            continue
        cid = cid or company_of.get(pid)
        base = {"company_id": cid, "company_name": (names.get(cid) or "")[:200] or None, "follow_up_id": fid,
                "actor_member_id": actor_id, "actor_label": (actor or "")[:80] or None, "occurred_at": at,
                "recovered": True, "created_at": now, "subject": "follow_up"}  # fmt: skip
        if kind == "follow_up_done":
            if actor_id is None or d.get("auto") or fid in done_seen:
                continue  # only what a person marked done, once
            done_seen.add(fid)
            out.append({**base, "kind": "follow_up_done", "from_member_id": None, "to_member_id": None})
        elif "assignee_member_id" in d:  # "Follow-up added (assigned to ...)" or "Follow-up assigned to ..."
            to = d.get("assignee_member_id")
            prev = assignee.get(fid)
            assignee[fid] = to
            if not isinstance(to, int) or to == prev or (kind == "follow_up_added" and to == actor_id):
                continue  # nobody, the same person again, or someone adding their own follow-up
            out.append({**base, "kind": "assigned", "from_member_id": prev, "to_member_id": to})
    return out


def downgrade() -> None:
    op.drop_index("ix_member_log_kind_occurred_at", table_name="member_log")
    op.drop_table("member_log")
