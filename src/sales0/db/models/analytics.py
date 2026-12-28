"""SMA-69: the structured activity record behind Metrics and the Digest. Both tables are DERIVED (rebuilt from the
timeline, the enquiry history and the free-text notes); the original text is never edited.

* ``stage_events`` - one row per stage change of an enquiry, prospect, lead or customer: from / to (today's stage
  names, old lead stages mapped), when, who or what moved it, and for a close the reason category + the typed text.
* ``activity_events`` - what a follow-up, note or form note says happened (channel, direction, event type, contact,
  date), read in the background with a confidence; low-confidence rows stay out of the headline counts.
* ``note_readings`` - one row per note read, so every note is processed exactly once (and re-read when it changes).
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Boolean, Date, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint, false
from sqlalchemy.orm import Mapped, mapped_column

from sales0.db.base import Base
from sales0.db.models._types import UTCDateTime, now_utc

STAGE_ENTITIES: tuple[str, ...] = ("enquiry", "prospect", "lead", "customer", "company")
STAGE_TRIGGERS: tuple[str, ...] = ("person", "system", "sheet", "reply")
CLOSE_CATEGORIES: tuple[str, ...] = (
    "not_relevant", "rejected_by_them", "rejected_by_us", "no_response", "competitor", "budget", "timing", "duplicate",
    "other",
)
CLOSE_CATEGORY_LABELS: dict[str, str] = {
    "not_relevant": "Not relevant / disqualified", "rejected_by_them": "Rejected by them", "rejected_by_us": "Rejected by us",
    "no_response": "No response", "dormant": "Dormant (went quiet)", "competitor": "Chose a competitor", "budget": "Budget", "timing": "Timing",
    "duplicate": "Duplicate or spam", "other": "Other",
}
ACTIVITY_CHANNELS: tuple[str, ...] = ("email", "linkedin", "whatsapp", "call", "text", "meeting", "other")
ACTIVITY_DIRECTIONS: tuple[str, ...] = ("outbound", "inbound")
ACTIVITY_TYPES: tuple[str, ...] = (
    "first_outreach", "follow_up", "reply", "interest", "meeting_held", "pricing_asked", "custom_profile_asked",
    "proposal_sent", "rejection", "no_response",
)
ACTIVITY_TYPE_LABELS: dict[str, str] = {
    "first_outreach": "First outreach", "follow_up": "Follow-up", "reply": "Reply", "interest": "Interest shown",
    "meeting_held": "Call or meeting held", "pricing_asked": "Pricing asked", "custom_profile_asked": "Custom profile asked",
    "proposal_sent": "Proposal sent", "rejection": "Rejection", "no_response": "No response",
}
NOTE_SOURCES: tuple[str, ...] = ("follow_up_note", "prospect_note", "follow_up", "form_note")
MIN_CONFIDENCE = 0.6  # below this an activity event is kept but not counted in the headline numbers


class StageEvent(Base):
    __tablename__ = "stage_events"
    __table_args__ = (
        Index("ix_stage_events_company_occurred", "company_id", "occurred_at"),
        Index("ix_stage_events_entity_occurred", "entity", "occurred_at"),
        Index("ix_stage_events_to_occurred", "to_stage", "occurred_at"),
        UniqueConstraint("origin", "origin_id", name="uq_stage_events_origin"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    entity: Mapped[str] = mapped_column(String(10), nullable=False)
    entity_id: Mapped[int] = mapped_column(Integer, nullable=False)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id", ondelete="SET NULL"))
    prospect_id: Mapped[int | None] = mapped_column(ForeignKey("prospects.id", ondelete="SET NULL"))
    enquiry_id: Mapped[int | None] = mapped_column(ForeignKey("enquiries.id", ondelete="SET NULL"))
    from_stage: Mapped[str | None] = mapped_column(String(20))
    to_stage: Mapped[str] = mapped_column(String(20), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    trigger: Mapped[str] = mapped_column(String(8), nullable=False, default="person", server_default="person")
    actor: Mapped[str] = mapped_column(String(80), nullable=False, default="system", server_default="system")
    actor_member_id: Mapped[int | None] = mapped_column(ForeignKey("team_members.id", ondelete="SET NULL"))
    manual_override: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    channel: Mapped[str | None] = mapped_column(String(20))
    reason_category: Mapped[str | None] = mapped_column(String(20))
    reason_text: Mapped[str | None] = mapped_column(String(500))
    # where it was derived from: 'timeline' (timeline_events.id) or 'history' (status_history.id)
    origin: Mapped[str] = mapped_column(String(10), nullable=False)
    origin_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=now_utc)


class ActivityEvent(Base):
    __tablename__ = "activity_events"
    __table_args__ = (
        Index("ix_activity_events_company_happened", "company_id", "happened_on"),
        Index("ix_activity_events_type_happened", "event_type", "happened_on"),
        Index("ix_activity_events_source", "source", "source_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    source_id: Mapped[int] = mapped_column(Integer, nullable=False)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id", ondelete="SET NULL"))
    prospect_id: Mapped[int | None] = mapped_column(ForeignKey("prospects.id", ondelete="SET NULL"))
    contact_id: Mapped[int | None] = mapped_column(ForeignKey("contacts.id", ondelete="SET NULL"))
    contact_name: Mapped[str | None] = mapped_column(String(200))
    channel: Mapped[str] = mapped_column(String(10), nullable=False, default="other", server_default="other")
    direction: Mapped[str] = mapped_column(String(8), nullable=False, default="outbound", server_default="outbound")
    event_type: Mapped[str] = mapped_column(String(24), nullable=False)
    happened_on: Mapped[date] = mapped_column(Date, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.5, server_default="0.5")
    read_by: Mapped[str] = mapped_column(String(6), nullable=False, default="rules", server_default="rules")  # ai | rules
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=now_utc)


class NoteReading(Base):
    __tablename__ = "note_readings"
    __table_args__ = (UniqueConstraint("source", "source_id", name="uq_note_readings_source"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    source_id: Mapped[int] = mapped_column(Integer, nullable=False)
    text_hash: Mapped[str] = mapped_column(String(16), nullable=False)
    read_by: Mapped[str] = mapped_column(String(6), nullable=False)  # ai | rules
    events: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    error: Mapped[str | None] = mapped_column(Text)
    read_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=now_utc)


__all__ = [
    "ACTIVITY_CHANNELS", "ACTIVITY_DIRECTIONS", "ACTIVITY_TYPES", "ACTIVITY_TYPE_LABELS", "CLOSE_CATEGORIES",
    "CLOSE_CATEGORY_LABELS", "MIN_CONFIDENCE", "NOTE_SOURCES", "STAGE_ENTITIES", "STAGE_TRIGGERS", "ActivityEvent",
    "NoteReading", "StageEvent",
]


class MailTouch(Base):
    """SMA-214: one email read from a team member's Gmail that is about a company we deal with (to or from one of its
    people, or from its own domain). Only what the metrics need is kept: who, which company, when, the subject line;
    never the body. ``status``: counted | pending (a person confirms first) | dismissed."""

    __tablename__ = "mail_touches"

    id: Mapped[int] = mapped_column(primary_key=True)
    member_id: Mapped[int] = mapped_column(ForeignKey("team_members.id", ondelete="CASCADE"), nullable=False, index=True)
    gmail_message_id: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    gmail_thread_id: Mapped[str | None] = mapped_column(String(120))
    direction: Mapped[str] = mapped_column(String(8), nullable=False)  # outbound (we wrote) | inbound (they wrote)
    address: Mapped[str] = mapped_column(String(254), nullable=False)  # the other party
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    contact_id: Mapped[int | None] = mapped_column(ForeignKey("contacts.id", ondelete="SET NULL"))
    prospect_id: Mapped[int | None] = mapped_column(ForeignKey("prospects.id", ondelete="SET NULL"))
    subject: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    happened_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="pending", server_default="pending", index=True)
    reason: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    decided_by: Mapped[str | None] = mapped_column(String(80))
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=now_utc)
