"""q39 (SMA-203): a follow-up log entry can name several mediums (``mediums``, comma-separated, e.g. "linkedin,email"),
what "Other" was (``other_medium``) and the follow-up it finished (``done_follow_up_id``). Existing entries get their
one medium (``how``) as ``mediums``.

Revision ID: q39_fu_log_media_3c7e1b85
Revises: q38_drop_pw_leftovers_7e3a9c52
Create Date: 2026-12-11
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "q39_fu_log_media_3c7e1b85"
down_revision: str | Sequence[str] | None = "q38_drop_pw_leftovers_7e3a9c52"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # batch: SQLite cannot add a column with a foreign key in place (nothing references follow_up_notes)
    with op.batch_alter_table("follow_up_notes") as batch:
        batch.add_column(sa.Column("mediums", sa.String(120)))
        batch.add_column(sa.Column("other_medium", sa.String(100)))
        batch.add_column(sa.Column("done_follow_up_id", sa.Integer()))
        batch.create_foreign_key("fk_follow_up_notes_done_fu", "follow_ups", ["done_follow_up_id"], ["id"], ondelete="SET NULL")
    op.execute("UPDATE follow_up_notes SET mediums = how WHERE mediums IS NULL")


def downgrade() -> None:
    with op.batch_alter_table("follow_up_notes") as batch:
        batch.drop_constraint("fk_follow_up_notes_done_fu", type_="foreignkey")
        batch.drop_column("done_follow_up_id")
        batch.drop_column("other_medium")
        batch.drop_column("mediums")
