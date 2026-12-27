"""LinkedIn search keywords."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, false, true
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from sales0.db.base import Base
from sales0.db.models.offerings import Offering
from sales0.db.models._types import UTCDateTime, collapse_ws, now_utc


class Keyword(Base):
    __tablename__ = "keywords"
    __table_args__ = (Index("uq_keywords_suggested_key", "suggested_key", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    text: Mapped[str] = mapped_column(String(100), nullable=False)
    text_key: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    group_name: Mapped[str | None] = mapped_column(String(40))
    # The offering this phrase searches for; an inactive offering pauses its keywords in runs.
    offering_id: Mapped[int | None] = mapped_column(
        ForeignKey("offerings.id", ondelete="SET NULL"), index=True
    )
    suggested_key: Mapped[str | None] = mapped_column(String(60))
    # SMA-270: added from the AI keyword ideas; runs as a trial on its first TRIAL_POSTS posts, then is kept or paused
    trial: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    scanned_total: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    relevant_total: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    last_scanned: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    last_relevant: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    last_run_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=now_utc
    )
    actor_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("team_members.id", ondelete="SET NULL")
    )

    offering: Mapped[Offering | None] = relationship(lazy="joined")

    @validates("text")
    def _normalise_text(self, _key: str, value: str) -> str:
        """Trim + collapse inner whitespace (original case kept); text_key = lower(text)."""
        value = collapse_ws(value)
        self.text_key = value.lower()
        return value
