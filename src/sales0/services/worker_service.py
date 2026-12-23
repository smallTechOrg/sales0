"""Hosted side of the laptop worker (``/api/worker/*``).

Cloud Run gives CPU only during a request and scales to zero, so no discovery run can live in the hosted process.
Instead the run is a *row* that the worker drives through short requests:

* ``claim``      - hand the oldest queued run to the worker (plans its keywords like the local job does);
* ``heartbeat``  - progress text, page-load count, the Stop flag;
* ``upload_posts`` - raw posts of one keyword in batches. Each batch is registered (dedupe on fingerprint),
                  counted and triaged by Haiku INSIDE the request (the same ``discovery_job._Run`` the local job
                  uses), so what the team sees is identical in both modes. The last batch (``final``) closes the
                  keyword and answers whether to continue;
* ``upload_links`` - permalinks the worker captured for the posts the previous answer asked about;
* ``complete``   - the worker's verdict (finished / safety stop / not logged in / ...), turned into the same run
                  status, cool-down and account state as the local job.

Idempotency: every post batch carries a per-keyword ``seq`` (stored in ``scrape_run_keywords.upload_seq``); a retry
of an already-applied batch is acknowledged without being re-applied.
Crash safety: a claimed run whose worker stops heartbeating for ``SALES0_WORKER_STALE_S`` is marked lost
(``reap_stale``); the same worker claiming again RESUMES its own running run.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

from sqlalchemy import exists, func, select, text, update
from sqlalchemy.orm import Session, aliased

from sales0.clock import ensure_utc, utcnow
from sales0.config import Settings, get_settings
from sales0.db.models import LinkedInAccount, ScrapeRun, ScrapeRunKeyword, SeenPost, WatchRun, Worker
from sales0.errors import DomainError
from sales0.jobs import discovery_job
from sales0.llm import LLMClient
from sales0.logging import get_logger
from sales0.scraper.types import ScrapedPost
from sales0.services import linkedin_accounts, seen_posts
from sales0.services import runs as runs_service
from sales0.services._common import clip, not_found, now_or, record_history
from sales0.worker import protocol as p

log = get_logger("sales0.worker_service")

LOST_MESSAGE = "The laptop worker stopped responding - the run was ended. The next run continues with the keywords it had not reached."
SCRAPER0_LOST_MESSAGE = (
    "Nobody kept the scraper0 run going (the Runs page was closed and no scheduler calls /api/scraper0/tick) - "
    "the next run continues with the keywords it had not reached."
)
SCRAPER0_WORKER_NAME = "scraper0"  # scrape_runs.worker_name of a run driven by services.scraper0_driver
WORKER_NAME_RESERVED = (
    "The worker name 'scraper0' is reserved for the hosted scraper0 driver - set another SALES0_WORKER_NAME on the laptop."
)
ONLINE_WINDOW_S = 90  # a worker polls every ~15 s; silent for longer than this = offline


# ---------------------------------------------------------------------- worker registry / status
def is_reserved_worker_name(name: str | None) -> bool:
    """``scraper0`` (any case, surrounding blanks ignored) belongs to the hosted step driver: a laptop worker using it
    would resume / heartbeat / complete the driver's run."""
    return (name or "").strip().casefold() == SCRAPER0_WORKER_NAME


def upsert_worker(db: Session, info: p.WorkerInfo, linkedin: p.LinkedInReport | None, now: datetime) -> Worker:
    if is_reserved_worker_name(info.name):
        raise DomainError("worker_name_reserved", WORKER_NAME_RESERVED, 422)
    row = db.scalar(select(Worker).where(Worker.name == info.name))
    if row is None:
        row = Worker(name=info.name, first_seen_at=now, last_seen_at=now)
        db.add(row)
    row.version, row.host, row.protocol, row.last_seen_at = info.version, info.host, info.protocol, now
    if linkedin is not None and linkedin.status != "unknown":
        row.linkedin_status, row.linkedin_detail = linkedin.status, clip(linkedin.detail, 300)
    db.flush()
    return row


@dataclass(frozen=True)
class WorkerStatusView:
    name: str | None
    version: str | None
    host: str | None
    last_seen_at: datetime | None
    online: bool
    queued_runs: int
    waiting_since: datetime | None  # the oldest queued run, when no worker is online
    offline_hint: str | None
    needed: bool = True  # False: every enabled LinkedIn account reads through scraper0, so no laptop worker is


OFFLINE_HINT = "Worker offline: start `sales0 worker` on the laptop (it needs SALES0_WORKER_SERVER_URL and SALES0_WORKER_TOKEN)."


def worker_status(db: Session, now: datetime | None = None) -> WorkerStatusView:
    now = now_or(now)
    row = db.scalar(select(Worker).order_by(Worker.last_seen_at.desc()).limit(1))
    online = row is not None and (now - ensure_utc(row.last_seen_at)).total_seconds() <= ONLINE_WINDOW_S
    oldest = db.scalar(select(func.min(ScrapeRun.started_at)).where(ScrapeRun.status == "queued"))
    queued = int(db.scalar(select(func.count(ScrapeRun.id)).where(ScrapeRun.status == "queued")) or 0)
    needed = linkedin_accounts.any_reads_with_browser(db)
    return WorkerStatusView(
        name=row.name if row else None,
        version=row.version if row else None,
        host=row.host if row else None,
        last_seen_at=row.last_seen_at if row else None,
        online=online,
        queued_runs=queued,
        waiting_since=oldest if queued and not online else None,
        offline_hint=OFFLINE_HINT if needed and not online else None,
        needed=needed,
    )


# ---------------------------------------------------------------------- stale runs / cancel
def reap_stale(db: Session, now: datetime | None = None, *, keep_worker: str | None = None) -> int:
    """End runs whose driver went silent. ``keep_worker``: that worker's own run is resumed, not reaped.

    Two rules (SMA-187 Phase 4): a laptop-worker run is lost after ``SALES0_WORKER_STALE_S`` without a heartbeat; a
    driver-owned scraper0 run (``worker_name = 'scraper0'``) after ``SALES0_SCRAPER0_STALE_S`` without a step, with
    ``SCRAPER0_LOST_MESSAGE``. Neither starts a cool-down; the scraper0 job in flight is left to finish (no cancel)."""
    now = now_or(now)
    settings = get_settings()
    laptop_cutoff = now - timedelta(seconds=settings.worker_stale_s)
    scraper0_cutoff = now - timedelta(seconds=settings.scraper0_stale_s)
    laptop = db.scalars(
        select(ScrapeRun).where(
            ScrapeRun.status == "running",
            ScrapeRun.worker_name.is_not(None),
            ScrapeRun.worker_name != SCRAPER0_WORKER_NAME,
            ScrapeRun.heartbeat_at < laptop_cutoff,
        )
    ).all()
    driven = db.scalars(
        select(ScrapeRun).where(
            ScrapeRun.status == "running",
            ScrapeRun.worker_name == SCRAPER0_WORKER_NAME,
            ScrapeRun.heartbeat_at < scraper0_cutoff,
        )
    ).all()
    count = 0
    for run in laptop:
        if keep_worker is not None and run.worker_name == keep_worker:
            continue
        _end_lost(db, run, now)
        count += 1
    for run in driven:
        _end_lost(db, run, now, message=SCRAPER0_LOST_MESSAGE, step="Nobody kept the scraper0 run going - run ended")
        count += 1
    if count:
        db.commit()
        log.warning("worker_runs_reaped", count=count, scraper0=len(driven))
    return count


def _end_lost(
    db: Session, run: ScrapeRun, now: datetime, *, message: str = LOST_MESSAGE, step: str = "Worker lost - run ended"
) -> None:
    record_history(db, "scrape_run", run.id, "status", run.status, "aborted", note=message[:200], now=now)
    run.status = "aborted"
    run.abort_reason = None  # no cool-down: nothing LinkedIn-side was observed
    run.error_message = message[:500]
    run.finished_at = now
    run.current_step = step
    run.current_keyword = None
    for row in db.scalars(select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == run.id)).all():
        if row.status in ("pending", "running"):
            row.status = "skipped"
            row.error_message = "Not finished - worker lost"[:300]


def cancel_run(db: Session, run_id: int, *, actor_user_id: int | None = None) -> str:
    """Admin Stop. A queued run is dropped at once; a claimed one is asked to stop at its next heartbeat."""
    run = db.get(ScrapeRun, run_id)
    if run is None:
        raise not_found()
    now = utcnow()
    if run.status == "queued":
        record_history(db, "scrape_run", run.id, "status", "queued", "aborted", note="cancelled", actor_user_id=actor_user_id, now=now)
        run.status, run.finished_at, run.error_message = "aborted", now, "Cancelled before a worker picked it up."
        run.current_step = "Cancelled"
        db.commit()
        return "The queued run was cancelled."
    if run.status == "running":
        run.cancel_requested = True
        db.commit()
        return "Stop requested - the worker finishes its current page and ends the run."
    raise DomainError("run_not_active", "That run has already finished.", 409)


# ---------------------------------------------------------------------- caps
def caps_for(db: Session, run: ScrapeRun, settings: Settings) -> p.RunCaps:
    account_id = run.linkedin_account_id
    return p.RunCaps(
        max_posts_per_keyword=settings.scrape_max_posts_per_keyword,
        posts_left_today=max(0, settings.scrape_max_posts_per_day - runs_service.posts_seen_today(db, account_id=account_id)),
        page_loads_left_today=max(
            0, settings.scrape_max_pageloads_per_day - runs_service.page_loads_today(db, account_id=account_id)
        ),
        keyword_pause_min_s=settings.scrape_keyword_pause_min_s,
        keyword_pause_max_s=settings.scrape_keyword_pause_max_s,
        max_scrolls=settings.scrape_max_scrolls,
    )


def _planned(db: Session, run_id: int) -> list[p.PlannedKeyword]:
    rows = db.scalars(select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == run_id).order_by(ScrapeRunKeyword.id)).all()
    return [p.PlannedKeyword(row_id=r.id, text=r.keyword_text, status=r.status) for r in rows]


# ---------------------------------------------------------------------- claim
def _next_laptop_run(db: Session) -> ScrapeRun | None:
    """The oldest queued run the laptop worker may take: a keyword run (never a watch run: the laptop has no watch
    protocol) whose resolved account reads with the browser. A scraper0 account's runs are the driver's."""
    scraper0_ids = linkedin_accounts.scraper0_account_ids(db)
    query = select(ScrapeRun).where(ScrapeRun.status == "queued", ScrapeRun.id.not_in(select(WatchRun.run_id)))
    if scraper0_ids:
        default_id = linkedin_accounts.default_account_id(db)
        if default_id in scraper0_ids:  # an unstamped run resolves to the default account
            query = query.where(ScrapeRun.linkedin_account_id.is_not(None))
        query = query.where(
            (ScrapeRun.linkedin_account_id.is_(None)) | (ScrapeRun.linkedin_account_id.not_in(sorted(scraper0_ids)))
        )
    return db.scalar(query.order_by(ScrapeRun.id).limit(1))


def _no_other_run_running(run_id: int) -> Any:
    """SQL: no OTHER run is ``running`` (one run at a time), for the conditional claim UPDATE (SQLite + PostgreSQL)."""
    other = aliased(ScrapeRun)
    return ~exists(select(other.id).where(other.status == "running", other.id != run_id))


def _scraper0_task_in_flight_clause(account_id: int, now: datetime) -> Any:
    """SQL: a scraper0 company-page call of ``account_id`` is in flight at ``now``. The ONE clause both sides use
    (``linkedin_page.in_flight_clause``): a claimed task (its job is being read) or a queued task holding the submit
    slot (``worker_name = 'scraper0:submitting'``) whose step lease (``scraper0_next_poll_at``) has not run out."""
    from sales0.services.research import linkedin_page

    return linkedin_page.in_flight_clause(account_id, now)


def scraper0_task_in_flight(db: Session, account_id: int, now: datetime | None = None) -> bool:
    """A scraper0 company-page call of ``account_id`` is in flight (claimed, or its submit holds the account's slot):
    a run of that account waits (one scraper0 call per LinkedIn account)."""
    return bool(db.scalar(select(_scraper0_task_in_flight_clause(account_id, now_or(now)))))


# Any constant key: every run claim (laptop ``claim``, driver ``claim_run``) and the company-page submit slot take it.
CLAIM_LOCK_KEY = 0x5A1E5_0C1A


def lock_claims(db: Session) -> None:
    """ONE global claim lock, held to the end of the transaction, taken before every conditional claim UPDATE.

    On PostgreSQL READ COMMITTED two claims that update DIFFERENT rows (the laptop's run and the driver's run) could
    both pass "no other run is running"; ``pg_advisory_xact_lock`` serialises them (the second sees the first's
    commit). SQLite serialises writers already: a no-op there. Taken before any account row lock (one lock order)."""
    bind = db.get_bind()
    if bind.dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": CLAIM_LOCK_KEY})


def _lock_account(db: Session, account_id: int | None) -> None:
    """Row lock on the account (PostgreSQL ``SELECT … FOR UPDATE``; SQLite serialises writers and ignores it), so a
    run claim and a company-page task claim of one account are serialised when both take it."""
    if account_id is not None:
        db.execute(select(LinkedInAccount.id).where(LinkedInAccount.id == account_id).with_for_update())


def _purge_after_claim(db: Session) -> int:
    """Retention purge of ``seen_posts`` raw text, run once a claim has COMMITTED (its own commit), so the global
    claim lock (``lock_claims``, a transaction-scoped advisory lock) is never held through the purge UPDATE."""
    purged = seen_posts.purge_expired(db)
    db.commit()
    return purged


def claim_run(db: Session, run_id: int, *, worker_name: str, now: datetime | None = None) -> ScrapeRun | None:
    """Move ONE queued run to ``running`` for ``worker_name`` (the hosted scraper0 driver), race-safe.

    The move is a conditional UPDATE (``WHERE status = 'queued'``): of two instances claiming the same run, the loser
    gets None. Before it, caps and the cool-down are re-checked exactly as ``claim`` does (the queue may be old); a
    refusal ends the queued run ``aborted`` with the reason and returns None. After it, the keyword rows are planned
    (discovery) or ``watch_job.plan_rows`` (watch). Returns the run, which is ``running`` unless planning found nothing
    to do (discovery without keywords -> ``failed``; watch with no profile due -> ``succeeded``). Commits.

    The UPDATE also requires that no other run is ``running`` and (scraper0, one call per account) that no scraper0
    company-page call of the run's account is in flight at ``now`` (claimed, or holding the submit slot with a live
    lease: ``linkedin_page.in_flight_clause``); the global claim lock and then the account row are taken first. A claim
    held back by either returns None with the run still ``queued``."""
    from sales0.jobs import watch_job

    now = now_or(now)
    settings = get_settings()
    run = db.get(ScrapeRun, run_id)
    if run is None or run.status != "queued":
        return None
    busy = db.scalar(select(ScrapeRun.id).where(ScrapeRun.status == "running", ScrapeRun.id != run.id).limit(1))
    if busy is not None:
        return None
    watch = db.get(WatchRun, run_id) is not None
    if run.linkedin_account_id is None:
        run.linkedin_account_id = linkedin_accounts.default_account_id(db)
        db.flush()
    error, _, _ = runs_service._check(db, now, run.linkedin_account_id, watch=watch, ignore_run_id=run.id)  # noqa: SLF001
    # A queued watch run counts itself in today's watch runs: the cap was checked when it was queued.
    if error is not None and error.code not in ("run_in_progress", "daily_watch_cap"):
        refused = db.execute(
            update(ScrapeRun)
            .where(ScrapeRun.id == run_id, ScrapeRun.status == "queued")
            .values(
                status="aborted", finished_at=now, error_message=error.message[:500],
                current_step=("Not started - " + error.message)[:200],
            )
            .execution_options(synchronize_session=False)
        )
        if refused.rowcount == 1:
            record_history(db, "scrape_run", run_id, "status", "queued", "aborted", note=error.code, now=now)
            log.info("scraper0_claim_refused", run_id=run_id, code=error.code)
        db.commit()
        db.expire_all()
        return None
    if error is not None and error.code == "run_in_progress":
        db.rollback()
        return None
    account_id = run.linkedin_account_id
    lock_claims(db)
    _lock_account(db, account_id)
    conditions = [ScrapeRun.id == run_id, ScrapeRun.status == "queued", _no_other_run_running(run_id)]
    if worker_name == SCRAPER0_WORKER_NAME and account_id is not None:
        conditions.append(~_scraper0_task_in_flight_clause(account_id, now))
    moved = db.execute(
        update(ScrapeRun)
        .where(*conditions)
        .values(status="running", worker_name=worker_name, claimed_at=now, heartbeat_at=now)
        .execution_options(synchronize_session=False)
    )
    if moved.rowcount != 1:  # another instance / the laptop won the claim, or the account's task call is in flight
        db.rollback()
        return None
    record_history(db, "scrape_run", run_id, "status", "queued", "running", now=now)
    db.flush()
    db.expire_all()
    run = db.get(ScrapeRun, run_id)
    assert run is not None
    if watch:
        rows = watch_job.plan_rows(db, run_id)
        run.keywords_planned = len(rows)
        if not rows:
            record_history(db, "scrape_run", run_id, "status", "running", "succeeded", note="nothing_due", now=now)
            run.status, run.finished_at = "succeeded", now
            run.current_step = "No tracked profile is due for a check"
            db.commit()
            _purge_after_claim(db)
            return run
    else:
        keywords = discovery_job.select_keywords(db, settings.scrape_max_keywords_per_run)
        if not keywords:
            record_history(db, "scrape_run", run_id, "status", "running", "failed", note="no_keywords", now=now)
            run.status, run.finished_at, run.error_message = "failed", now, "Add at least one active keyword in Setup."
            run.current_step = "Run failed - no active keywords"
            db.commit()
            _purge_after_claim(db)
            return run
        db.add_all(
            [ScrapeRunKeyword(run_id=run_id, keyword_id=kid, keyword_text=text, status="pending") for kid, text in keywords]
        )
        run.keywords_planned = len(keywords)
    run.current_step = "Claimed - checking the scraper0 runner"
    db.commit()
    purged = _purge_after_claim(db)
    log.info("scraper0_run_claimed", run_id=run_id, watch=watch, planned=run.keywords_planned, purged=purged)
    return run


def claim(db: Session, req: p.ClaimRequest, *, now: datetime | None = None) -> p.ClaimResponse:
    now = now_or(now)
    settings = get_settings()
    worker = upsert_worker(db, req.worker, req.linkedin, now)
    reap_stale(db, now, keep_worker=worker.name)
    poll = settings.worker_poll_s

    mine = db.scalar(
        select(ScrapeRun)
        .where(ScrapeRun.status == "running", ScrapeRun.worker_name == worker.name)
        .order_by(ScrapeRun.id)
        .limit(1)
    )
    if mine is not None:  # the worker restarted mid-run: hand the same run back
        for row in db.scalars(select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == mine.id)).all():
            if row.status == "running":
                row.upload_seq = 0  # it is searched again from scratch; its re-sent posts count as already-seen
        mine.heartbeat_at = now
        mine.current_step = "Worker resumed the run"
        worker.last_run_id = mine.id
        db.commit()
        return p.ClaimResponse(
            run=p.ClaimedRun(
                run_id=mine.id, resumed=True, keywords=_planned(db, mine.id), caps=caps_for(db, mine, settings),
                page_loads_so_far=mine.page_loads,
            ),
            poll_s=poll,
        )

    if "company_page" in req.capabilities:  # q15: a one-page task first (a user is waiting on the prospect page)
        from sales0.services.research import linkedin_page

        task = linkedin_page.claim_next(db, worker.name, now)
        if task is not None:
            worker.last_seen_at = now
            db.commit()
            return p.ClaimResponse(task=task, poll_s=poll)

    run = _next_laptop_run(db)
    if run is None:
        db.commit()
        return p.ClaimResponse(reason="nothing queued", poll_s=poll)
    busy = db.scalar(select(ScrapeRun.id).where(ScrapeRun.status == "running", ScrapeRun.id != run.id).limit(1))
    if busy is not None:
        db.commit()
        return p.ClaimResponse(reason="another run is in progress", poll_s=poll)
    if run.linkedin_account_id is None:
        run.linkedin_account_id = linkedin_accounts.default_account_id(db)
    run_id = run.id
    # The queue may be hours old: caps and the cool-down are checked again NOW, before LinkedIn is touched.
    error, _, _ = runs_service._check(db, now, run.linkedin_account_id, ignore_run_id=run_id)  # noqa: SLF001
    if error is not None and error.code != "run_in_progress":
        refused = db.execute(
            update(ScrapeRun)
            .where(ScrapeRun.id == run_id, ScrapeRun.status == "queued")
            .values(status="aborted", finished_at=now, error_message=error.message[:500],
                    current_step="Not started - " + error.message[:150])
            .execution_options(synchronize_session=False)
        )
        if refused.rowcount == 1:
            record_history(db, "scrape_run", run_id, "status", "queued", "aborted", note=error.code, now=now)
            log.info("worker_claim_refused", run_id=run_id, code=error.code)
        db.commit()
        db.expire_all()
        return p.ClaimResponse(reason=error.message, poll_s=poll)

    # Atomic: of the laptop and the hosted scraper0 driver (or two laptops), only one moves the run out of 'queued',
    # and only while no other run is running. The loser hands out nothing. The global claim lock first: on PostgreSQL
    # the driver's claim of ANOTHER run would otherwise pass "no other run running" concurrently.
    lock_claims(db)
    moved = db.execute(
        update(ScrapeRun)
        .where(ScrapeRun.id == run_id, ScrapeRun.status == "queued", _no_other_run_running(run_id))
        .values(status="running", worker_name=worker.name, claimed_at=now, heartbeat_at=now,
                current_step="Worker claimed the run - opening LinkedIn and checking the session")
        .execution_options(synchronize_session=False)
    )
    if moved.rowcount != 1:
        db.commit()
        db.expire_all()
        return p.ClaimResponse(reason="another run is in progress", poll_s=poll)
    record_history(db, "scrape_run", run_id, "status", "queued", "running", now=now)
    db.flush()
    db.expire_all()
    run = db.get(ScrapeRun, run_id)
    worker = db.get(Worker, worker.id) or worker
    assert run is not None
    keywords = discovery_job.select_keywords(db, settings.scrape_max_keywords_per_run)
    if not keywords:
        record_history(db, "scrape_run", run_id, "status", "running", "failed", note="no_keywords", now=now)
        run.status, run.finished_at, run.error_message = "failed", now, "Add at least one active keyword in Setup."
        run.current_step = "Run failed - no active keywords"
        db.commit()
        _purge_after_claim(db)
        return p.ClaimResponse(reason="no active keywords", poll_s=poll)
    rows = [ScrapeRunKeyword(run_id=run_id, keyword_id=kid, keyword_text=text, status="pending") for kid, text in keywords]
    db.add_all(rows)
    run.keywords_planned = len(rows)
    worker.last_run_id = run_id
    db.commit()
    purged = _purge_after_claim(db)
    log.info("worker_run_claimed", run_id=run_id, worker=worker.name, keywords=len(rows), purged=purged)
    return p.ClaimResponse(
        run=p.ClaimedRun(run_id=run.id, keywords=_planned(db, run.id), caps=caps_for(db, run, settings), page_loads_so_far=run.page_loads),
        poll_s=poll,
    )


# ---------------------------------------------------------------------- heartbeat
def _running(db: Session, run_id: int) -> ScrapeRun:
    run = db.get(ScrapeRun, run_id)
    if run is None:
        raise not_found()
    if run.status != "running":
        raise DomainError("run_not_running", f"Run {run_id} is {run.status}, not running.", 409)
    return run


def heartbeat(db: Session, run_id: int, req: p.HeartbeatRequest, *, now: datetime | None = None) -> p.HeartbeatResponse:
    now = now_or(now)
    run = _running(db, run_id)
    run.heartbeat_at = now
    if req.step:
        run.current_step = clip(req.step, 200)
    if req.keyword:
        run.current_keyword = clip(req.keyword, 100)
    if req.page_loads is not None:
        run.page_loads = max(run.page_loads, req.page_loads)
    if run.worker_name:
        db.execute(
            Worker.__table__.update().where(Worker.name == run.worker_name).values(last_seen_at=now)  # type: ignore[attr-defined]
        )
    cancel = bool(run.cancel_requested)
    db.commit()
    return p.HeartbeatResponse(cancel=cancel)


# ---------------------------------------------------------------------- uploads
def _state(db: Session, run: ScrapeRun, settings: Settings, llm: LLMClient | None) -> discovery_job._Run:  # noqa: SLF001
    state = discovery_job._Run(  # noqa: SLF001
        db, run.id, settings, llm, lambda _s: None, random.Random(), run.linkedin_account_id
    )
    if run.error_message:  # a fatal AI error ended triage earlier in this run (stored as the run's message)
        state.fatal_llm = run.error_message
    return state


def _scraped(post: p.PostPayload) -> ScrapedPost:
    return ScrapedPost(
        source_ref=post.source_ref,
        url=post.url,
        author_name=post.author_name,
        author_profile_url=post.author_profile_url,
        author_headline=post.author_headline,
        posted_relative=post.posted_relative,
        posted_date=post.posted_date,
        text=post.text,
        link_kind=post.link_kind,
        search_url=post.search_url,
        truncated=post.truncated,
        raw_card=post.raw_card,
    )


def _result_of(row: ScrapeRunKeyword, meta: p.KeywordResultMeta) -> SimpleNamespace:
    """The facts ``keyword_outcome`` / the logger read from a ``KeywordScrapeResult``. ``posts`` only needs a length."""
    return SimpleNamespace(
        keyword=row.keyword_text,
        posts=range(row.posts_seen),
        scrolls=meta.scrolls,
        parse_errors=meta.parse_errors,
        drift_warning=meta.drift_warning,
        cards_found=meta.cards_found,
        no_results=meta.no_results,
        field_misses=dict(meta.field_misses),
        strategy=meta.strategy,
        passes=meta.passes,
        expanded=meta.expanded,
        stop_reason=meta.stop_reason,
        page_loads=meta.page_loads,
        layout_sample=meta.layout_sample.model_dump() if meta.layout_sample is not None else None,
    )


def upload_posts(
    db: Session, run_id: int, row_id: int, req: p.UploadPostsRequest, *, llm: LLMClient | None = None,
    now: datetime | None = None, on_applied: Callable[[p.KeywordAck], None] | None = None,
) -> p.KeywordAck:
    """Apply one batch (see the module doc). ``on_applied(ack)`` (the hosted scraper0 driver) runs right before the
    batch's final commit, so whatever it changes (e.g. dropping the batch from ``scraper0_run_state.pending``) is
    committed in the SAME transaction as ``upload_seq``: a crash either loses both or keeps both. A duplicate batch
    (already applied) calls it too."""
    now = now_or(now)
    settings = get_settings()
    run = _running(db, run_id)
    row = db.get(ScrapeRunKeyword, row_id)
    if row is None or row.run_id != run_id:
        raise not_found()
    if req.seq <= row.upload_seq:  # a retry of a batch that was already applied
        dup = p.KeywordAck(duplicate=True, continue_run=run.error_message is None, caps=caps_for(db, run, settings))
        if on_applied is not None:
            on_applied(dup)
            db.commit()
        return dup
    if req.seq != row.upload_seq + 1:
        raise DomainError("out_of_order", f"Send batch {row.upload_seq + 1} of this keyword next (got {req.seq}).", 409)

    state = _state(db, run, settings, llm)
    run.heartbeat_at = now
    if row.status == "pending":
        row.status = "running"
    before = (row.posts_new, row.posts_dupe)
    link_refs: list[str] = []
    if req.posts:
        state.begin_keyword()
        run.current_keyword = clip(row.keyword_text, 100)
        state.step(f"Checking {len(req.posts)} posts for '{row.keyword_text}'")
        keyword_id = state._live_keyword_id(row)  # noqa: SLF001
        link_ids, refs, _ = state.ingest_batch(row, [_scraped(x) for x in req.posts], keyword_id, triage=state.fatal_llm is None)
        link_refs = [refs[sid] for sid in sorted(link_ids) if sid in refs]
    if state.fatal_llm and not run.error_message:
        run.error_message = clip(state.fatal_llm, 500)  # remembered: later batches skip triage, complete() fails the run
    row = db.get(ScrapeRunKeyword, row_id) or row
    run = db.get(ScrapeRun, run_id) or run

    stop_kind: str = "llm" if state.fatal_llm else "none"
    if req.final:
        meta = req.result or p.KeywordResultMeta()
        _close_keyword(db, state, run, row, meta)
        if stop_kind == "none":
            stop_kind = _stop_after_keyword(db, state, run, row, settings)
    row.upload_seq = req.seq
    ack = p.KeywordAck(
        accepted=len(req.posts),
        new=row.posts_new - before[0],
        dupes=row.posts_dupe - before[1],
        link_refs=link_refs,
        continue_run=stop_kind == "none",
        stop_kind=stop_kind,  # type: ignore[arg-type]
        caps=caps_for(db, run, settings),
    )
    if on_applied is not None:
        on_applied(ack)
    db.commit()
    return ack


def _close_keyword(db: Session, state: Any, run: ScrapeRun, row: ScrapeRunKeyword, meta: p.KeywordResultMeta) -> None:
    result = _result_of(row, meta)
    searcher = SimpleNamespace(page_loads=meta.page_loads_total)
    started = time.monotonic() - (meta.duration_ms or 0) / 1000
    if meta.scan_error:  # the scan itself failed (ScrapeError): same bookkeeping as the local job
        state.note_page_loads(searcher, None)
        row.status = "error"
        row.errors += 1
        row.error_message = clip(meta.scan_error, 300)
        row.duration_ms = int((time.monotonic() - started) * 1000)
        run.errors_count += 1
        run.keywords_done += 1
        state._mark_keyword_run(row)  # noqa: SLF001
        db.commit()
        state._log_keyword(row, "error", None)  # noqa: SLF001
        return
    state.note_page_loads(searcher, result)
    row.scrolls = meta.scrolls
    state.finish_keyword(row, result, state._live_keyword_id(row), started)  # noqa: SLF001


def _stop_after_keyword(db: Session, state: Any, run: ScrapeRun, row: ScrapeRunKeyword, settings: Settings) -> str:
    """The local job's between-keyword checks: daily post cap, then daily page-load cap (only while keywords remain)."""
    remaining = db.scalar(
        select(func.count(ScrapeRunKeyword.id)).where(
            ScrapeRunKeyword.run_id == run.id, ScrapeRunKeyword.status.in_(("pending", "running")), ScrapeRunKeyword.id != row.id
        )
    )
    if not remaining:
        return "none"
    if runs_service.posts_seen_today(db, account_id=run.linkedin_account_id) >= settings.scrape_max_posts_per_day:
        return "post"
    if state.page_cap_reached():
        return "page"
    return "none"


def upload_links(
    db: Session, run_id: int, row_id: int, req: p.UploadLinksRequest, *, now: datetime | None = None,
    on_applied: Callable[[p.UploadLinksResponse], None] | None = None, count: bool = True,
) -> p.UploadLinksResponse:
    """Attach captured permalinks. ``on_applied`` runs before the commit (same transaction), as in ``upload_posts``.

    ``count=False`` attaches without adding to ``permalinks_found``: the hosted scraper0 driver uses it for a
    permalink a later pass gave an already-uploaded post, which the local path stores with the post itself and never
    counts (only resolved short links count, ``discovery_job._Run.capture_links``)."""
    run = _running(db, run_id)
    row = db.get(ScrapeRunKeyword, row_id)
    if row is None or row.run_id != run_id:
        raise not_found()
    run.heartbeat_at = now_or(now)
    from sales0.scraper.urls import urn_from_href

    found = 0
    for ref, url in req.links.items():
        sid = db.scalar(select(SeenPost.id).where(SeenPost.source_ref == ref))
        if sid is None:
            continue
        urn = ref if ref.startswith("urn:li:") else urn_from_href(url)
        try:
            with db.begin_nested():
                if seen_posts.attach_permalink(db, sid, url, urn=urn):
                    found += 1
        except Exception:  # noqa: BLE001 - one bad link must not lose the others
            log.exception("attach_permalink_failed", seen_post_id=sid)
    if count:
        row.permalinks_found += found
        run.permalinks_found += found
    answer = p.UploadLinksResponse(attached=found)
    if on_applied is not None:
        on_applied(answer)
    db.commit()
    return answer


# ---------------------------------------------------------------------- complete
def complete(db: Session, run_id: int, req: p.CompleteRequest, *, llm: LLMClient | None = None, now: datetime | None = None) -> p.CompleteResponse:
    run = db.get(ScrapeRun, run_id)
    if run is None:
        raise not_found()
    if run.status not in ("running", "queued"):  # a retry after the answer was lost
        return p.CompleteResponse(status=run.status, summary=run.current_step)
    settings = get_settings()
    state = _state(db, run, settings, llm)
    account_id = run.linkedin_account_id
    if req.page_loads is not None:
        run.page_loads = max(run.page_loads, req.page_loads)
    rows = list(db.scalars(select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == run_id).order_by(ScrapeRunKeyword.id)).all())
    if req.row_id is not None:  # the keyword being searched when LinkedIn stopped it ends 'error', planned last next time
        stopped = db.get(ScrapeRunKeyword, req.row_id)
        if stopped is not None and stopped.run_id == run_id and stopped.status in ("pending", "running"):
            stopped.status = "error"
            state._mark_keyword_run(stopped, at=utcnow())  # noqa: SLF001
    db.commit()

    fatal = state.fatal_llm
    # The run message doubled as the fatal-AI marker while running; it is rewritten below by the outcome.
    if fatal and req.outcome not in ("safety_stop",):
        run.error_message = None
    kwargs: dict[str, Any] = {}
    if req.outcome == "safety_stop":
        kwargs.update(abort_kind=req.kind or "rate_limited", abort_url=req.url)
    elif req.outcome == "session_missing":
        kwargs.update(session_missing=True)
    elif req.outcome == "open_failed":
        kwargs.update(open_error=clip(req.error or "Could not open LinkedIn", 500))
        if run.worker_name == SCRAPER0_WORKER_NAME and req.error:  # scraper0 named the fix: keywords say it too
            kwargs.update(open_skip=clip(req.error, 500))
    elif req.outcome == "cap_hit":
        kwargs.update(cap_hit=True, cap_kind=req.cap_kind or "post")
    elif req.outcome in ("crashed", "cancelled"):
        message = (
            "Stopped by an admin." if req.outcome == "cancelled" else clip(req.error or "The laptop worker failed unexpectedly", 500)
        )
        status = "aborted" if req.outcome == "cancelled" else "failed"
        end_run_plain(db, run, rows, status, message)
        return p.CompleteResponse(status=run.status, summary=run.current_step)
    state.fatal_llm = fatal
    discovery_job.finalise_run(db, state, rows, account_id, settings, **kwargs)
    run = db.get(ScrapeRun, run_id) or run
    if run.status == "succeeded":
        linkedin_accounts.mark_connected(db, account_id)  # the worker just used the session successfully
        db.commit()
    return p.CompleteResponse(status=run.status, summary=run.current_step)


def end_run_plain(db: Session, run: ScrapeRun, rows: list[ScrapeRunKeyword], status: str, message: str) -> None:
    """End a run with ``status`` and ``message`` and no cool-down (Stop, crash); unfinished rows are skipped. Commits."""
    now = utcnow()
    record_history(db, "scrape_run", run.id, "status", run.status, status, note=message[:200], now=now)
    run.status, run.error_message, run.finished_at, run.current_keyword = status, message[:500], now, None
    run.current_step = ("Run stopped - " if status == "aborted" else "Run failed - ") + discovery_job.summary_text(run)
    for row in rows:
        if row.status in ("pending", "running"):
            row.status = "skipped"
            row.error_message = "Not searched - run ended"[:300]
    runs_service.sync_account_state(db, run.linkedin_account_id, now)
    db.commit()


_end_plain = end_run_plain  # the name callers used before SMA-187 Phase 4


__all__ = [
    "OFFLINE_HINT", "SCRAPER0_LOST_MESSAGE", "SCRAPER0_WORKER_NAME", "WorkerStatusView", "cancel_run", "claim",
    "CLAIM_LOCK_KEY", "claim_run", "complete", "end_run_plain", "heartbeat", "is_reserved_worker_name", "lock_claims", "reap_stale",
    "scraper0_task_in_flight", "upload_links", "upload_posts", "worker_status",
]
