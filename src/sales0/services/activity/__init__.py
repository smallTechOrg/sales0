"""SMA-69: the structured activity record (stage events, activity read from notes) behind Metrics and the Digest."""

from __future__ import annotations

from sqlalchemy.orm import Session


def sync(db: Session) -> int:
    """Derive the stage events not derived yet (cheap, incremental). Notes are read in the background."""
    from sales0.services.activity import stages
    from sales0.services.crm import linkedin_connect

    n = stages.sync(db)
    linkedin_connect.suggest(db)  # SMA-214: a logged LinkedIn DM suggests "connected on LinkedIn"; a person confirms
    return n


def install() -> None:
    """Nightly: derive stage events and read the notes again (the AI re-reads what the rules read when it was down)."""
    from sales0.jobs.scheduler import register_purge_hook
    from sales0.services.activity import notes

    register_purge_hook("activity_stage_events", lambda db, _cutoff: sync(db))
    register_purge_hook("activity_notes", lambda db, _cutoff: notes.read_pending(db, retry_rules=True).read)


def startup(db: Session) -> None:
    """Startup: the backfill of stage events (incremental after the first run), then the notes in the background."""
    from sales0.services.activity import notes

    sync(db)
    notes.recheck_replies(db)  # SMA-223: once - replies read by the old rules are read again
    notes.read_in_background()


__all__ = ["install", "startup", "sync"]
