"""SMA-100: meetings held with a company - when, what, who was there, our notes and the pasted transcript. Logging a
meeting never moves the company on a board; Metrics counts these (and only these) as meetings held."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from sales0.db.base import Base
from sales0.db.models._types import UTCDateTime, now_utc

MEETING_KINDS: tuple[str, ...] = ("video", "in_person", "call")
MEETING_KIND_LABELS: dict[str, str] = {"video": "Video call", "in_person": "In person", "call": "Phone call"}


class Meeting(Base):
    __tablename__ = "meetings"
    __table_args__ = (Index("ix_meetings_company_held", "company_id", "held_at"), Index("ix_meetings_held", "held_at"))

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    held_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    kind: Mapped[str] = mapped_column(String(10), nullable=False, default="video", server_default="video")
    notes: Mapped[str | None] = mapped_column(Text)
    transcript: Mapped[str | None] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(String(80), nullable=False, default="team", server_default="team")
    actor_member_id: Mapped[int | None] = mapped_column(ForeignKey("team_members.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=now_utc)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=now_utc, onupdate=now_utc)


class MeetingPerson(Base):
    __tablename__ = "meeting_people"

    meeting_id: Mapped[int] = mapped_column(ForeignKey("meetings.id", ondelete="CASCADE"), primary_key=True)
    contact_id: Mapped[int] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"), primary_key=True, index=True)


__all__ = ["MEETING_KINDS", "MEETING_KIND_LABELS", "Meeting", "MeetingPerson"]
