"""The hosted scraper0 step driver's state: one row per driver-owned run (migration q44, SMA-187 Phase 4).

A leaf table (nothing references it), so its CHECKs follow the ``in_check`` style. Every step of
``services.scraper0_driver`` reads and writes this row, so any instance or request can continue a run.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from sales0.db.base import Base
from sales0.db.models._types import UTCDateTime, in_check, now_utc
from sales0.db.models.enums import SCRAPER0_PHASES, SCRAPER0_RUN_KINDS


def _counter() -> Mapped[int]:
    return mapped_column(Integer, nullable=False, default=0, server_default="0")


def _flag() -> Mapped[bool]:
    return mapped_column(Boolean, nullable=False, default=False, server_default="0")


class Scraper0RunState(Base):
    __tablename__ = "scraper0_run_state"
    __table_args__ = (
        Index("ix_scraper0_run_state_phase", "phase"),
        in_check("kind", SCRAPER0_RUN_KINDS, "kind"),
        in_check("phase", SCRAPER0_PHASES, "phase"),
    )

    run_id: Mapped[int] = mapped_column(ForeignKey("scrape_runs.id", ondelete="CASCADE"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    phase: Mapped[str] = mapped_column(String(12), nullable=False, default="preflight", server_default="preflight")
    # the current scrape_run_keywords.id (plain column: rows are deleted only with the run, which cascades this row)
    row_id: Mapped[int | None] = mapped_column(Integer)
    pass_index: Mapped[int] = _counter()
    passes: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)  # [{query, date_filter, sort, kind}]
    merger: Mapped[dict[str, Any] | None] = mapped_column(JSON)  # PassMerger.to_dict()
    pending: Mapped[Any | None] = mapped_column(JSON)  # PostPayload dicts, or the mapped profile result (watch)
    short_links: Mapped[dict[str, str] | None] = mapped_column(JSON)  # {source_ref: copied lnkd.in URL}
    link_refs: Mapped[list[str] | None] = mapped_column(JSON)
    keyword_error: Mapped[str | None] = mapped_column(String(300))
    budget_hit: Mapped[bool] = _flag()
    outcome: Mapped[dict[str, Any] | None] = mapped_column(JSON)  # the CompleteRequest fields sent at ``complete``
    job_id: Mapped[str | None] = mapped_column(String(64))
    job_action: Mapped[str | None] = mapped_column(String(20))
    job_submitted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    next_poll_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    not_before: Mapped[datetime | None] = mapped_column(UTCDateTime())
    cancel_sent: Mapped[bool] = _flag()
    busy_retried: Mapped[bool] = _flag()
    interval_waits: Mapped[int] = _counter()
    consecutive_errors: Mapped[int] = _counter()
    unreachable_polls: Mapped[int] = _counter()  # consecutive unanswered submits or polls of the current call (3 end the run)
    page_loads: Mapped[int] = _counter()
    lease_until: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=now_utc)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=now_utc, onupdate=now_utc)


__all__ = ["Scraper0RunState"]
