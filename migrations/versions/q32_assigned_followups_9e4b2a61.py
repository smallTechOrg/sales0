"""q32 (SMA-96): follow-ups replace reminders; a follow-up can be assigned, and reviewed before it is done.

* ``follow_ups`` gains: ``assignee_member_id`` (who does it), ``contact_id`` (who it is with), ``created_by_member_id``,
  and the review: ``review_status`` (requested / approved / changes), ``reviewer_member_id``, ``review_request`` (what
  to review: a message to approve, information to gather, a go-ahead), ``review_note`` (the reviewer's answer),
  ``reviewed_at``.
* Every reminder becomes a follow-up (kind ``custom``) on its prospect (or, for a company reminder, the company's
  primary prospect - the same ordering as ``services.crm.primary``), with its date, note, owner as assignee, and
  done / cancelled state. A reminder with neither is kept as a note on nothing - there are none in practice; it is
  logged and skipped.
* ``follow_up_notes.reminder_id`` becomes ``follow_up_id`` (the follow-up the log entry asked for), and the
  ``reminders`` table is dropped. ``follow_up_notes`` is a leaf table, so its SQLite rebuild fires no ON DELETE.

Revision ID: q32_assigned_followups_9e4b2a61
Revises: q31_contact_distinct_pairs_7c1d4f93
Create Date: 2026-11-30
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "q32_assigned_followups_9e4b2a61"
down_revision: str | Sequence[str] | None = "q31_contact_distinct_pairs_7c1d4f93"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

log = logging.getLogger("alembic.q32")
STAGE_RANK = {"new": 0, "contacted": 1, "follow_up": 2, "final_follow_up": 3}


def _primary_prospect(conn, company_id: int) -> int | None:  # type: ignore[no-untyped-def]
    rows = conn.execute(sa.text("SELECT id, status, stage, closed_at, updated_at FROM prospects WHERE company_id = :c"),
                        {"c": company_id}).all()  # fmt: skip
    if not rows:
        return None
    live = [r for r in rows if r.status == "open"]
    if live:
        return max(live, key=lambda r: (STAGE_RANK.get(r.stage, 0), -r.id)).id
    conv = [r for r in rows if r.status == "converted"]
    if conv:
        return max(conv, key=lambda r: r.id).id
    return max(rows, key=lambda r: (str(r.closed_at or r.updated_at), r.id)).id


def upgrade() -> None:
    with op.batch_alter_table("follow_ups") as batch:
        batch.add_column(sa.Column("assignee_member_id", sa.Integer(), sa.ForeignKey("team_members.id", ondelete="SET NULL",
                                                                                     name="fk_follow_ups_assignee_member_id_team_members"), nullable=True))  # fmt: skip
        batch.add_column(sa.Column("contact_id", sa.Integer(), sa.ForeignKey("contacts.id", ondelete="SET NULL",
                                                                             name="fk_follow_ups_contact_id_contacts"), nullable=True))  # fmt: skip
        batch.add_column(sa.Column("created_by_member_id", sa.Integer(), sa.ForeignKey("team_members.id", ondelete="SET NULL",
                                                                                       name="fk_follow_ups_created_by_member_id_team_members"), nullable=True))  # fmt: skip
        batch.add_column(sa.Column("review_status", sa.String(10), nullable=True))
        batch.add_column(sa.Column("reviewer_member_id", sa.Integer(), sa.ForeignKey("team_members.id", ondelete="SET NULL",
                                                                                     name="fk_follow_ups_reviewer_member_id_team_members"), nullable=True))  # fmt: skip
        batch.add_column(sa.Column("review_request", sa.String(1000), nullable=True))
        batch.add_column(sa.Column("review_note", sa.String(1000), nullable=True))
        batch.add_column(sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True))
        batch.create_check_constraint("ck_follow_ups_review_status", "review_status IS NULL OR review_status IN ('requested', 'approved', 'changes')")
    op.create_index("ix_follow_ups_assignee_member_id", "follow_ups", ["assignee_member_id"])
    op.create_index("ix_follow_ups_reviewer_member_id", "follow_ups", ["reviewer_member_id"])

    conn = op.get_bind()
    mapped: dict[int, int] = {}
    reminders = conn.execute(sa.text(
        "SELECT id, prospect_id, company_id, due_on, note, owner_member_id, done_at, cancelled_at, created_at, updated_at "
        "FROM reminders ORDER BY id"
    )).all()  # fmt: skip
    touched: set[int] = set()
    for r in reminders:
        pid = r.prospect_id or (_primary_prospect(conn, r.company_id) if r.company_id else None)
        if pid is None:
            log.warning("q32: reminder %s has no prospect or company - not moved", r.id)
            continue
        new_id = conn.execute(sa.text(
            "INSERT INTO follow_ups (prospect_id, kind, due_on, note, auto, done_at, done_actor, planned_channel, cancelled_at, "
            "cancel_reason, created_at, updated_at, assignee_member_id) VALUES (:p, 'custom', :d, :n, FALSE, :done, :da, 'email', "
            ":cx, :cr, :c, :u, :a) RETURNING id"
        ), {"p": pid, "d": r.due_on, "n": (r.note or None), "done": r.done_at, "da": "team" if r.done_at else None,
            "cx": r.cancelled_at, "cr": "cancelled" if r.cancelled_at else None, "c": r.created_at, "u": r.updated_at,
            "a": r.owner_member_id}).scalar_one()  # fmt: skip
        mapped[r.id] = new_id
        touched.add(pid)
    for pid in touched:  # the board's "next follow-up" date includes them now
        conn.execute(sa.text(
            "UPDATE prospects SET next_follow_up_on = (SELECT MIN(due_on) FROM follow_ups WHERE prospect_id = :p "
            "AND done_at IS NULL AND cancelled_at IS NULL) WHERE id = :p"
        ), {"p": pid})  # fmt: skip

    with op.batch_alter_table("follow_up_notes") as batch:
        batch.add_column(sa.Column("follow_up_id", sa.Integer(), sa.ForeignKey("follow_ups.id", ondelete="SET NULL",
                                                                               name="fk_follow_up_notes_follow_up_id_follow_ups"), nullable=True))  # fmt: skip
    for old, new in mapped.items():
        conn.execute(sa.text("UPDATE follow_up_notes SET follow_up_id = :n WHERE reminder_id = :o"), {"n": new, "o": old})
    with op.batch_alter_table("follow_up_notes") as batch:
        batch.drop_column("reminder_id")
    op.drop_table("reminders")


def downgrade() -> None:
    op.create_table(
        "reminders",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("subject_type", sa.String(20), nullable=False),
        sa.Column("subject_id", sa.Integer(), nullable=False),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=True),
        sa.Column("prospect_id", sa.Integer(), sa.ForeignKey("prospects.id", ondelete="CASCADE"), nullable=True),
        sa.Column("due_on", sa.Date(), nullable=False),
        sa.Column("note", sa.String(300), nullable=False, server_default=""),
        sa.Column("source", sa.String(20), nullable=False, server_default="manual"),
        sa.Column("created_by", sa.String(80), nullable=False, server_default="system"),
        sa.Column("owner_member_id", sa.Integer(), sa.ForeignKey("team_members.id", ondelete="SET NULL"), nullable=True),
        sa.Column("done_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("done_by", sa.String(80), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_reminders_open_due", "reminders", ["done_at", "cancelled_at", "due_on"])
    op.create_index("ix_reminders_subject", "reminders", ["subject_type", "subject_id"])
    op.create_index("ix_reminders_company_id", "reminders", ["company_id"])
    op.create_index("ix_reminders_prospect_id", "reminders", ["prospect_id"])
    with op.batch_alter_table("follow_up_notes") as batch:
        batch.add_column(sa.Column("reminder_id", sa.Integer(), sa.ForeignKey("reminders.id", ondelete="SET NULL"), nullable=True))
        batch.drop_column("follow_up_id")
    op.drop_index("ix_follow_ups_reviewer_member_id", "follow_ups")
    op.drop_index("ix_follow_ups_assignee_member_id", "follow_ups")
    with op.batch_alter_table("follow_ups") as batch:
        batch.drop_constraint("ck_follow_ups_review_status", type_="check")
        for col in ("reviewed_at", "review_note", "review_request", "reviewer_member_id", "review_status",
                    "created_by_member_id", "contact_id", "assignee_member_id"):
            batch.drop_column(col)
