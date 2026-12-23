"""SMA-265: the PERMANENT record of who did what, behind Metrics' per-person activity.

One row per assignment (a company's owner, or a follow-up given to someone) and per follow-up a person marked done.
Rows are only ever added: nothing (stage changes, closing, reopening, board moves, company merges, deletes) edits or
removes them, so every id is a plain integer (no foreign key that could cascade or null it) and the company's name is
kept as it was. ``recovered`` marks rows filled in from older data when the table was created.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, Index, Integer, String, false
from sqlalchemy.orm import Mapped, mapped_column

from sales0.db.base import Base
from sales0.db.models._types import UTCDateTime, now_utc

MEMBER_LOG_KINDS: tuple[str, ...] = ("assigned", "follow_up_done")
ASSIGN_SUBJECTS: tuple[str, ...] = ("company", "follow_up")


class MemberLog(Base):
    __tablename__ = "member_log"
    __table_args__ = (Index("ix_member_log_kind_occurred_at", "kind", "occurred_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # assigned | follow_up_done
    subject: Mapped[str] = mapped_column(String(12), nullable=False)  # company | follow_up
    company_id: Mapped[int | None] = mapped_column(Integer)
    company_name: Mapped[str | None] = mapped_column(String(200))
    follow_up_id: Mapped[int | None] = mapped_column(Integer)
    from_member_id: Mapped[int | None] = mapped_column(Integer)  # assigned: who had it before (None = nobody)
    to_member_id: Mapped[int | None] = mapped_column(Integer)  # assigned: who has it now
    actor_member_id: Mapped[int | None] = mapped_column(Integer)  # who did it (the signed-in account)
    actor_label: Mapped[str | None] = mapped_column(String(80))
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    recovered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=now_utc)
