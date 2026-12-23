"""The LinkedIn company page of a prospect (``worker_tasks`` kind ``company_page``), read by the laptop worker or,
for an account that reads through scraper0, by scraper0's ``company_page_text`` on the person's own runner.

Flow: the prospect page's Research button queues ONE task (``queue_for_prospect``) when the company has a LinkedIn
page and a reader is configured. Laptop worker: a worker that advertises the ``company_page`` capability claims it on
its next poll (``claim_next``), visits that ONE page with the logged-in Chrome profile (same pacing and
checkpoint/captcha detection as a search) and uploads the visible text (``record_result``). scraper0 (SMA-187
Phase 4, both modes): the task stores ``read_backend = 'scraper0'`` and is submitted at once; each view of the
prospect page and the tick follow the job in short bounded steps (``advance_scraper0_task``). The team then re-runs
research / the summary to include the text. Nothing here runs on a schedule of its own.

Account safety: a task is only handed out when the account could run a search right now - no other run in progress,
not disabled, no safety cool-down (scraper0's own stored pause included), the daily page-load cap not reached - plus
its own daily cap (``SALES0_COMPANY_PAGE_MAX_PER_DAY``); a scraper0 task also waits while another scraper0 company-page
call of the same account is in flight. Its page loads count in ``runs.page_loads_today`` (the same daily counter as
discovery and the watch). A safety stop it reports (checkpoint / captcha / rate limit / logout) is recorded on the
account exactly like a Re-check stop, so the usual cool-down applies to every later run and task.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo

from typing import TYPE_CHECKING

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from sales0.clock import ensure_utc, local_day_bounds_utc
from sales0.config import get_settings
from sales0.db.models import ScrapeRun, WorkerTask
from sales0.linkedin_url import canonical_linkedin
from sales0.logging import get_logger
from sales0.services import linkedin_accounts
from sales0.services._common import clip, now_or
from sales0.services.crm.actor import Actor
from sales0.worker import protocol as p

if TYPE_CHECKING:
    from sales0.scraper.scraper0_adapt import Reaction
    from sales0.scraper.scraper0_client import Scraper0Client

log = get_logger("sales0.research.linkedin_page")

CAPABILITY = "company_page"
LIVE_BASE = "https://www.linkedin.com"
MAX_TEXT_CHARS = 20_000
SAFETY_OUTCOMES = {"safety_stop"}


@dataclass(frozen=True)
class PageStatus:
    """The prospect page's "LinkedIn page:" line: the newest task's state and the sentence shown for it."""

    state: str  # none | unavailable | queued | claimed | fetched | failed
    detail: str
    task_id: int | None = None
    fetched_at: datetime | None = None
    requested_at: datetime | None = None
    url: str | None = None


def company_slug(url: str | None) -> str | None:
    """The ``<slug>`` of a ``linkedin.com/company/<slug>`` URL (fixture URLs only in fixture mode)."""
    found = canonical_linkedin(url, allow_fixture=get_settings().linkedin_mode == "fixture")
    if found is None or found[0] != "company":
        return None
    return found[1]


def _account_id(db: Session) -> int:
    return linkedin_accounts.default_account_id(db)


def tasks_today(db: Session, account_id: int, now: datetime | None = None) -> tuple[int, int]:
    """(company-page tasks handed out today, their page loads) for ONE account, local day."""
    start, end = local_day_bounds_utc(get_settings().tz, now_or(now))
    row = db.execute(
        select(func.count(WorkerTask.id), func.coalesce(func.sum(WorkerTask.page_loads), 0)).where(
            WorkerTask.claimed_at >= start, WorkerTask.claimed_at < end, WorkerTask.linkedin_account_id == account_id
        )
    ).one()
    return int(row[0] or 0), int(row[1] or 0)


def _latest(db: Session, prospect_id: int, *, status: tuple[str, ...] | None = None) -> WorkerTask | None:
    q = select(WorkerTask).where(WorkerTask.prospect_id == prospect_id, WorkerTask.kind == "company_page")
    if status:
        q = q.where(WorkerTask.status.in_(status))
    return db.scalar(q.order_by(WorkerTask.id.desc()).limit(1))


def latest_text(db: Session, prospect_id: int) -> WorkerTask | None:
    """The newest fetched company page of this prospect (or of its company), if any."""
    row = _latest(db, prospect_id, status=("done",))
    if row is not None and row.result_text:
        return row
    company_id = db.scalar(select(WorkerTask.company_id).where(WorkerTask.prospect_id == prospect_id).limit(1))
    if company_id is None:
        from sales0.db.models import Prospect

        prospect = db.get(Prospect, prospect_id)
        company_id = prospect.company_id if prospect else None
    if company_id is None:
        return None
    return db.scalar(
        select(WorkerTask)
        .where(WorkerTask.company_id == company_id, WorkerTask.status == "done", WorkerTask.result_text.is_not(None))
        .order_by(WorkerTask.id.desc())
        .limit(1)
    )


def _expire_stale(db: Session, now: datetime) -> None:
    cutoff = now - timedelta(seconds=get_settings().company_page_stale_s)
    for row in db.scalars(select(WorkerTask).where(WorkerTask.status == "claimed", WorkerTask.claimed_at < cutoff)).all():
        row.status, row.outcome, row.finished_at = "failed", "lost", now
        if _is_scraper0(row):
            row.scraper0_next_poll_at = None
            row.error = "scraper0 did not finish reading the page - press Research again to retry."
        else:
            row.error = "The laptop worker did not report back - press Research again to retry."


def status_for(db: Session, prospect_id: int, company_url: str | None, now: datetime | None = None) -> PageStatus:
    """The company-page state for the prospect page. Ends stale claimed tasks first; a pending scraper0 task whose
    next poll is due is followed ONE step here (each view of the page moves the job on; never raises)."""
    now = now_or(now)
    _expire_stale(db, now)
    last = _latest(db, prospect_id)
    if last is not None and last.status in ("queued", "claimed") and _is_scraper0(last) and _due(last, now):
        _follow(db, last.id, now)  # one scraper0 request per render when due (the job is followed while someone looks)
        last = _latest(db, prospect_id)
    fetched = latest_text(db, prospect_id)
    if last is not None and last.status in ("queued", "claimed"):
        if _is_scraper0(last):
            detail = "pending - waiting to be sent to scraper0" if last.status == "queued" else "being read through scraper0"
        else:
            detail = "pending - the laptop worker picks it up on its next poll" if last.status == "queued" else "being read by the laptop worker"
        if fetched is not None:
            detail += f" (last fetched {fetched.finished_at:%d %b %H:%M} UTC)" if fetched.finished_at else ""
        return PageStatus(last.status, detail, last.id, fetched.finished_at if fetched else None, last.created_at, last.target_url)
    if fetched is not None:
        return PageStatus("fetched", "fetched", fetched.id, fetched.finished_at, fetched.created_at, fetched.result_url or fetched.target_url)
    if last is not None and last.status == "failed":
        return PageStatus("failed", last.error or "The page could not be read.", last.id, None, last.created_at, last.target_url)
    if not company_slug(company_url):
        return PageStatus("none", "No LinkedIn company page on the company - add it under Edit details.")
    if _default_reads_through_scraper0(db):
        if not get_settings().scraper0_configured:
            return PageStatus("unavailable", "Needs scraper0 (SALES0_SCRAPER0_BASE_URL, SALES0_SCRAPER0_API_KEY) - not configured here.")
        return PageStatus("none", "Not fetched yet - press Research to read it through scraper0.")
    if not get_settings().worker_token_value:
        return PageStatus("unavailable", "Needs the laptop worker (SALES0_WORKER_TOKEN) - not configured here.")
    return PageStatus("none", "Not fetched yet - press Research to queue it for the laptop worker.")


def _due(task: WorkerTask, now: datetime) -> bool:
    at = task.scraper0_next_poll_at
    return at is None or ensure_utc(at) <= now


def _follow(db: Session, task_id: int, now: datetime) -> str:
    """advance_scraper0_task for a page render / the Research press: never raises (the page must render)."""
    try:
        return advance_scraper0_task(db, task_id, now=now)
    except Exception:  # noqa: BLE001 - logged; the task stays as it is and the next view / tick retries
        log.exception("company_page_scraper0_step_failed", task_id=task_id)
        db.rollback()
        return "failed"


def queue_for_prospect(
    db: Session, prospect_id: int, company_id: int | None, company_url: str | None, *, actor: Actor, now: datetime | None = None
) -> tuple[WorkerTask | None, str]:
    """Queue (at most) one company-page task. Returns (task or None, a sentence for the UI)."""
    now = now_or(now)
    settings = get_settings()
    slug = company_slug(company_url)
    if slug is None:
        return None, "No LinkedIn company page is set for this company, so only the website, our records and the web were used."
    via_scraper0 = _default_reads_through_scraper0(db)
    if via_scraper0 and not settings.scraper0_configured:
        return None, "The LinkedIn company page reads through scraper0, which is not configured here (SALES0_SCRAPER0_BASE_URL, SALES0_SCRAPER0_API_KEY)."
    if not via_scraper0 and not settings.worker_token_value:
        return None, "The LinkedIn company page needs the laptop worker, which is not configured here."
    if settings.company_page_max_per_day <= 0:
        return None, "LinkedIn company-page visits are turned off (SALES0_COMPANY_PAGE_MAX_PER_DAY=0)."
    _expire_stale(db, now)
    pending = _latest(db, prospect_id, status=("queued", "claimed"))
    if pending is not None:
        if _is_scraper0(pending):
            return pending, "The LinkedIn company page is already being read through scraper0."
        return pending, "The LinkedIn company page is already queued for the laptop worker."
    task = WorkerTask(
        kind="company_page", status="queued", prospect_id=prospect_id, company_id=company_id,
        target_url=f"{LIVE_BASE}/company/{slug}/", requested_by_member_id=actor.member_id, created_at=now,
    )  # fmt: skip
    if via_scraper0:
        task.read_backend, task.linkedin_account_id = "scraper0", _account_id(db)
    db.add(task)
    db.flush()
    log.info("company_page_queued", task_id=task.id, prospect_id=prospect_id, read_backend=task.read_backend or "browser")
    if not via_scraper0:
        return task, "The LinkedIn company page was queued for the laptop worker; press Research again once it shows as fetched."
    did = _follow(db, task.id, now)  # the submit, at once (commits)
    db.refresh(task)
    if task.status == "failed":
        return task, f"The LinkedIn company page could not be read through scraper0: {task.error}"
    if task.status == "done":
        return task, "The LinkedIn company page was read through scraper0; press Research again to use it."
    if did == "waiting" and task.status == "queued":
        return task, "The LinkedIn company page is queued for scraper0 (it waits for the current read); press Research again once it shows as fetched."
    return task, "The LinkedIn company page is being read through scraper0; press Research again once it shows as fetched."


# ---------------------------------------------------------------------- worker side
def _refuse(db: Session, now: datetime, account_id: int) -> str | None:
    """Why no company-page task may be handed out right now (None = it may)."""
    from sales0.services import runs as runs_service

    settings = get_settings()
    account = linkedin_accounts.get_account(db, account_id)
    if account.disabled:
        return f"LinkedIn account '{account.label}' is disabled"
    until = runs_service.safety_cooldown_until(db, now, account_id)
    if until is not None:
        return runs_service.cooldown_reason(until, now)
    if runs_service.page_loads_today(db, now, account_id) >= settings.scrape_max_pageloads_per_day:
        return "Daily LinkedIn page-load limit reached - try again tomorrow"
    if tasks_today(db, account_id, now)[0] >= settings.company_page_max_per_day:
        return f"Daily LinkedIn company-page limit reached ({settings.company_page_max_per_day}) - try again tomorrow"
    return None


def claim_next(db: Session, worker_name: str, now: datetime | None = None) -> p.ClaimedTask | None:
    """Hand the oldest queued task to a capable worker, or None. A task that cannot run (cool-down, cap,
    disabled account) is FAILED with the reason so the prospect page says why; it waits while a run is in
    progress. Commits."""
    now = now_or(now)
    _expire_stale(db, now)
    laptop = or_(WorkerTask.read_backend.is_(None), WorkerTask.read_backend == "browser")  # never a scraper0 task
    task = db.scalar(select(WorkerTask).where(WorkerTask.status == "queued", laptop).order_by(WorkerTask.id).limit(1))
    if task is None:
        db.commit()
        return None
    if db.scalar(select(ScrapeRun.id).where(ScrapeRun.status == "running").limit(1)) is not None:
        db.commit()
        return None  # one browser job at a time: after the run
    account_id = _account_id(db)
    reason = _refuse(db, now, account_id)
    if reason:
        task.status, task.outcome, task.finished_at, task.error = "failed", "refused", now, clip(reason, 500)
        task.linkedin_account_id = account_id
        db.commit()
        log.info("company_page_refused", task_id=task.id, reason=reason)
        return None
    slug = company_slug(task.target_url)
    if slug is None:  # cannot happen for rows we wrote; never hand an arbitrary URL to the browser
        task.status, task.outcome, task.finished_at, task.error = "failed", "invalid", now, "Not a LinkedIn company page URL"
        db.commit()
        return None
    task.status, task.claimed_at, task.worker_name, task.linkedin_account_id = "claimed", now, worker_name[:80], account_id
    task.page_loads = 1  # counted when handed out: the visit is attempted (a failed load still hit LinkedIn)
    db.commit()
    log.info("company_page_claimed", task_id=task.id, worker=worker_name)
    return p.ClaimedTask(task_id=task.id, kind="company_page", slug=f"company/{slug}")


def record_result(db: Session, task_id: int, req: p.TaskResultRequest, *, now: datetime | None = None) -> p.TaskResultResponse:
    """The worker's report. Idempotent (a retry after a lost answer returns the stored status). Commits."""
    from sales0.errors import DomainError

    now = now_or(now)
    task = db.get(WorkerTask, task_id)
    if task is None:
        raise DomainError("not_found", "That task no longer exists.", 404)
    if task.status not in ("claimed", "queued"):
        return p.TaskResultResponse(status=task.status)
    _apply_result(db, task, req, now)
    db.commit()
    return p.TaskResultResponse(status=task.status)


def _apply_result(db: Session, task: WorkerTask, req: p.TaskResultRequest, now: datetime, *, page_loads: int | None = None) -> None:
    """Store one report on an open task (flushed, not committed). ``page_loads`` (scraper0 only) REPLACES the
    count set at hand-out: scraper0 reports what it used (0 when the server refused before opening anything)."""
    via_scraper0 = _is_scraper0(task)
    account_id = task.linkedin_account_id or _account_id(db)
    task.finished_at, task.outcome = now, req.outcome
    if page_loads is not None:
        task.page_loads = max(0, min(page_loads, 5))
    elif req.page_loads is not None:
        task.page_loads = max(task.page_loads, min(req.page_loads, 5))
    if req.outcome == "done" and (req.text or "").strip():
        task.status = "done"
        task.result_text = req.text[:MAX_TEXT_CHARS]
        task.result_title = clip(req.title, 300)
        task.result_url = clip(req.url, 1000) if (req.url or "").startswith(("https://", "http://")) else task.target_url
        task.error = None
        linkedin_accounts.mark_connected(db, account_id, now=now)
    else:
        task.status = "failed"
        if req.outcome == "done":
            task.outcome = "empty"
        task.error = clip(_message(req, scraper0=via_scraper0), 500)
        where = "through scraper0" if via_scraper0 else ""
        if req.outcome in SAFETY_OUTCOMES:
            kind = req.kind if req.kind in ("logout", "checkpoint", "captcha", "rate_limited") else "rate_limited"
            if via_scraper0:  # the spec's fix on the person's machine (session.safety_message), never Connect
                stop = req.error or _scraper0_safety_text(db, task, kind)
            else:
                stop = f"LinkedIn {kind.replace('_', ' ')} while reading a company page {where}".rstrip() + " - paused for safety"
            linkedin_accounts.mark_needs_attention(db, kind, stop, account_id, now=now)
        elif req.outcome == "session_missing":
            if via_scraper0:  # sign in on the scraper0 runner, never the laptop's Connect
                text = req.error or _login_text(_run_as(db, task) or "the account owner")
            else:
                text = "Not logged in to LinkedIn on the laptop"
            linkedin_accounts.mark_not_connected(db, text, account_id, now=now)
    db.flush()
    log.info("company_page_result", task_id=task.id, status=task.status, outcome=req.outcome, chars=len(task.result_text or ""),
             read_backend=task.read_backend or "browser")  # fmt: skip


def _scraper0_safety_text(db: Session, task: WorkerTask, kind: str) -> str:
    from sales0.services import session as session_service

    return session_service.safety_message(kind, None, read_backend="scraper0", email=_run_as(db, task))


def _message(req: p.TaskResultRequest, *, scraper0: bool = False) -> str:
    if scraper0:
        if req.outcome == "session_missing" and req.error:
            return req.error  # already the scraper0 login instruction (no doubled "not logged in")
        base = {
            "done": "The page had no readable text.",
            "safety_stop": f"LinkedIn showed a {(req.kind or 'safety').replace('_', ' ')} page to the scraper0 runner - the account is paused (cool-down).",
            "session_missing": "The scraper0 runner is not logged in to LinkedIn.",
            "open_failed": "scraper0 could not read the page.",
            "page_error": "scraper0 could not read the company page.",
            "crashed": "Reading the page through scraper0 failed unexpectedly.",
        }.get(req.outcome, "The page could not be read through scraper0.")
        return base + (f" ({req.error})" if req.error else "")
    return {
        "done": "The page had no readable text.",
        "safety_stop": f"LinkedIn showed a {(req.kind or 'safety').replace('_', ' ')} page - the account is paused (cool-down).",
        "session_missing": "The laptop is not logged in to LinkedIn.",
        "open_failed": "The laptop worker could not open LinkedIn.",
        "page_error": "LinkedIn did not show the company page.",
        "crashed": "The laptop worker failed unexpectedly.",
    }.get(req.outcome, "The page could not be read.") + (f" ({req.error})" if req.error else "")


# ---------------------------------------------------------------------- scraper0 side (both modes)
SCRAPER0_WORKER = "scraper0"
BUSY_RETRY_S = 30
BUSY_MARK = "runner_busy"  # ``outcome`` mark of a still-queued task whose first submit met runner_busy (the second fails it)
INTERVAL_MARK = "interval_"  # ``outcome`` mark: how many times scraper0's 20 s interval 429 made the submit wait
MAX_INTERVAL_WAITS = 5  # spec: at most 5 interval waits per call, then an error
COOLDOWN_OUTCOME = "refused"  # scraper0's pause refuses the task like sales0's own cool-down (spec: ``safety_cooldown``)
LEASE_SLACK_S = 10  # the lease outlives the step's whole time budget by this much (as the run driver's lease)
SUBMITTING = "scraper0:submitting"  # ``worker_name`` of a queued task whose submit is in flight (the account's slot)
MIN_REQUEST_S = 2.0  # a queued task's step sends no request with less than this left of its deadline (it waits)


def _tz() -> tzinfo:
    """sales0's time zone for "until HH:MM" (``settings.tz`` is a ZoneInfo; a plain name is accepted too)."""
    from zoneinfo import ZoneInfo

    tz = get_settings().tz
    return tz if isinstance(tz, tzinfo) else ZoneInfo(str(tz))


def _wording(reaction: Reaction, run_as: str) -> str:
    from sales0.scraper import scraper0_adapt as adapt
    from sales0.scraper.scraper0_client import display_host

    host = display_host(get_settings().scraper0_base_url or "") or None  # as Scraper0Client.host, never userinfo
    return adapt.unavailable_message(reaction, run_as=run_as, action="company_page_text", tz=_tz(), host=host)


def _login_text(run_as: str) -> str:
    from sales0.scraper import scraper0_adapt as adapt

    return _wording(adapt.Reaction(kind="session_missing", code="runner_session_missing", message=""), run_as)


def _preflight(db: Session, client: Scraper0Client, run_as: str, account_id: int, now: datetime,
               deadline: float) -> tuple[str, str] | None:  # fmt: skip
    """GET /v1/runners before the submit: (outcome, message) when the page must not be read now, else None.
    scraper0's own pause is refused like sales0's cool-down (outcome ``refused``, the spec's ``safety_cooldown``)."""
    from sales0.scraper import scraper0_adapt as adapt

    runner = client.find_runner(run_as, deadline=deadline)

    def unavailable(code: str) -> str:
        return _wording(adapt.Reaction(kind="unavailable", code=code, message=""), run_as)

    if runner is None:
        return "open_failed", unavailable("runner_not_found")
    if runner.status != "online":
        return "open_failed", unavailable("runner_offline")
    if runner.session_state != "ok":
        return "session_missing", _login_text(run_as)
    if runner.cooldown_until is not None and runner.cooldown_until > now:
        linkedin_accounts.note_scraper0_cooldown(db, account_id, runner.cooldown_until, runner.cooldown_kind)
        reaction = adapt.Reaction(kind="cooldown", code="runner_rate_limited", message="", cooldown_until=runner.cooldown_until,
                                  cooldown_kind=runner.cooldown_kind)  # fmt: skip
        return COOLDOWN_OUTCOME, _wording(reaction, run_as)
    if runner.page_loads_cap is not None and runner.page_loads_today is not None and runner.page_loads_today >= runner.page_loads_cap:
        return "open_failed", f"scraper0's daily page-load limit for {run_as} is reached - try again tomorrow"
    return None


def _is_scraper0(task: WorkerTask) -> bool:
    return task.read_backend == "scraper0"


def _default_reads_through_scraper0(db: Session) -> bool:
    from sales0.services import read_backend

    return read_backend.backend_of(db, None) == "scraper0"


def reads_through_scraper0(db: Session) -> bool:
    """True when research's company page is read through scraper0 (the default account's read backend), so the
    prospect page names scraper0, never the laptop worker."""
    return _default_reads_through_scraper0(db)


def pending_scraper0_tasks(db: Session) -> list[int]:
    """Queued / claimed company-page tasks driven through scraper0, oldest first."""
    q = select(WorkerTask.id).where(
        WorkerTask.kind == "company_page", WorkerTask.read_backend == "scraper0", WorkerTask.status.in_(("queued", "claimed"))
    )
    return list(db.scalars(q.order_by(WorkerTask.id)).all())


def _take_turn(db: Session, task_id: int, now: datetime, lease_until: datetime) -> bool:
    """Throttle + lease: claim this task's next step (conditional UPDATE; False = not due / taken). The lease runs
    past the step budget, so no other instance / request steps the task while this step's requests are in flight."""
    res = db.execute(
        update(WorkerTask)
        .where(
            WorkerTask.id == task_id,
            or_(WorkerTask.scraper0_next_poll_at.is_(None), WorkerTask.scraper0_next_poll_at <= now),
        )
        .values(scraper0_next_poll_at=lease_until)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return bool(res.rowcount)


def _release_turn(db: Session, task_id: int, lease_until: datetime, next_at: datetime) -> None:
    """After the step: the next poll time, unless the step set its own (a wait / busy retry) or ended the task; a
    still-queued task gives the account's submit slot back (``SUBMITTING`` cleared)."""
    db.execute(
        update(WorkerTask)
        .where(WorkerTask.id == task_id, WorkerTask.scraper0_next_poll_at == lease_until,
               WorkerTask.status.in_(("queued", "claimed")))  # fmt: skip
        .values(scraper0_next_poll_at=next_at)
        .execution_options(synchronize_session=False)
    )
    db.execute(
        update(WorkerTask)
        .where(WorkerTask.id == task_id, WorkerTask.status == "queued", WorkerTask.worker_name == SUBMITTING)
        .values(worker_name=None)
        .execution_options(synchronize_session=False)
    )
    db.commit()


def in_flight_clause(account_id: int, now: datetime, *, other_than: int | None = None):  # noqa: ANN202 - a SQL clause
    """SQL: a scraper0 company-page call of ``account_id`` is in flight at ``now`` - a claimed task (its job is being
    read), or a queued task holding the submit slot (``worker_name = 'scraper0:submitting'``) whose step lease
    (``scraper0_next_poll_at``) has not run out (a crashed step frees it at lease end). The ONE clause of the rule
    "one scraper0 call per account": the submit slot here and the run claim (``worker_service.claim_run`` and the
    driver's pre-check) both use it."""
    from sqlalchemy import and_, exists
    from sqlalchemy.orm import aliased

    other = aliased(WorkerTask)
    conds = [
        other.kind == "company_page", other.read_backend == "scraper0", other.linkedin_account_id == account_id,
        or_(other.status == "claimed",
            and_(other.status == "queued", other.worker_name == SUBMITTING, other.scraper0_next_poll_at > now)),
    ]  # fmt: skip
    if other_than is not None:
        conds.append(other.id != other_than)
    return exists().where(*conds)


def scraper0_call_in_flight(db: Session, account_id: int, now: datetime | None = None) -> bool:
    """True while a scraper0 company-page call of this LinkedIn account is in flight (submitted and not finished, or
    being submitted). A run of the same account must not start meanwhile (spec: one scraper0 call per account)."""
    return bool(db.scalar(select(in_flight_clause(account_id, now_or(now)))))


def _reserve_submit(db: Session, task_id: int, account_id: int, now: datetime) -> bool:
    """Take the account's single scraper0 submit slot for this queued task, race-safe in the database: ONE
    conditional UPDATE that succeeds only while no other company-page call of the account is in flight and no run
    is running (SQLite serialises writers; on PostgreSQL the global claim lock and then the account row are taken
    first, the same order as a run claim, so neither two instances nor a run claim can pass together). False =
    another call holds the slot; the task stays queued. Commits."""
    from sqlalchemy import exists

    from sales0.db.models import LinkedInAccount
    from sales0.services import worker_service

    worker_service.lock_claims(db)  # the one claim lock shared with the run claims
    db.execute(select(LinkedInAccount.id).where(LinkedInAccount.id == account_id).with_for_update())
    res = db.execute(
        update(WorkerTask)
        .where(
            WorkerTask.id == task_id, WorkerTask.status == "queued",
            ~in_flight_clause(account_id, now, other_than=task_id),
            ~exists().where(ScrapeRun.status == "running"),  # one scraper0 call per account: after the run
        )  # fmt: skip
        .values(worker_name=SUBMITTING, linkedin_account_id=account_id)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return bool(res.rowcount)


def _finish(db: Session, task: WorkerTask, now: datetime, outcome: str, *, error: str | None = None, kind: str | None = None,
            page_loads: int | None = None, out: dict | None = None) -> str:  # fmt: skip
    req = p.TaskResultRequest(
        outcome=outcome, kind=kind, error=clip(error, 300),
        title=clip(str((out or {}).get("title") or ""), 300), url=clip(str((out or {}).get("url") or ""), 1000),
        text=(str((out or {}).get("text") or ""))[:30_000] or None,
    )  # fmt: skip
    _apply_result(db, task, req, now, page_loads=page_loads)
    task.scraper0_next_poll_at = None
    db.commit()
    return task.status


def _fail_unclaimed(db: Session, task: WorkerTask, now: datetime, outcome: str, reason: str, *, account_id: int) -> str:
    """A queued task that cannot start (gate / pre-flight / a final refusal at submit): failed with the reason,
    nothing was opened, ``claimed_at`` stays NULL (it never counts against SALES0_COMPANY_PAGE_MAX_PER_DAY)."""
    task.status, task.outcome, task.finished_at, task.error = "failed", outcome, now, clip(reason, 500)
    task.linkedin_account_id, task.scraper0_next_poll_at, task.page_loads = account_id, None, 0
    task.claimed_at, task.worker_name = None, None
    db.commit()
    log.info("company_page_refused", task_id=task.id, outcome=outcome, read_backend="scraper0")
    return "failed"


def _waits(outcome: str | None) -> tuple[bool, int]:
    """The submit retries a still-queued task has used, from its ``outcome`` mark: (runner_busy seen, interval waits)."""
    text = outcome or ""
    busy = text == BUSY_MARK or text.startswith(BUSY_MARK + "+")
    count = text.rsplit(INTERVAL_MARK, 1)[1] if INTERVAL_MARK in text else "0"
    return busy, int(count) if count.isdigit() else 0


def _mark(busy: bool, waits: int) -> str | None:
    parts = ([BUSY_MARK] if busy else []) + ([f"{INTERVAL_MARK}{waits}"] if waits else [])
    return "+".join(parts) or None


def advance_scraper0_task(db: Session, task_id: int, *, now: datetime | None = None, client: Scraper0Client | None = None,
                          deadline: float | None = None) -> str:  # fmt: skip
    """One bounded step of a scraper0 company-page task. Returns submitted | polled | done | failed | waiting | busy.

    A queued task's step takes the account's submit slot (``waiting`` while another company-page call or a run of
    the account is in flight), then the pre-flight ``GET /v1/runners`` and ONE ``POST /v2 .../company_page_text/read``;
    a claimed task's step is ONE ``GET /v1/jobs/{id}``. ``deadline`` (an instant on the passed client's clock
    (``client.clock``; ``time.monotonic`` when it builds its own), default now + ``SALES0_SCRAPER0_STEP_BUDGET_S``)
    bounds every request of the step, retries included; every time limit of the step is read on that one clock. The
    step's lease lasts at least until that deadline plus ``LEASE_SLACK_S``. Never cancels a job. Commits."""
    from sales0.scraper.errors import BackendUnavailable
    from sales0.scraper.scraper0_client import Scraper0Error

    now = now_or(now)
    settings = get_settings()
    clock = client.clock if client is not None else time.monotonic  # the one clock of the step's time limits
    if deadline is None:
        deadline = clock() + settings.scraper0_step_budget_s
    task = db.get(WorkerTask, task_id)
    if task is None or not _is_scraper0(task):
        return "failed"
    if task.status not in ("queued", "claimed"):
        return "done" if task.status == "done" else "failed"
    budget = max(float(settings.scraper0_step_budget_s), deadline - clock())  # the step's whole time budget
    lease_until = now + timedelta(seconds=max(settings.scraper0_poll_s, budget + LEASE_SLACK_S))
    if not _take_turn(db, task_id, now, lease_until):
        return "busy"
    db.refresh(task)
    if task.status not in ("queued", "claimed"):  # another instance finished it between our read and the lease
        return "done" if task.status == "done" else "failed"
    own_client = client is None
    try:
        if own_client:
            from sales0.services import read_backend

            client = read_backend.scraper0_client(settings, clock=clock)
        if task.status == "queued":
            did = _submit(db, task, now, client, deadline)
        else:
            did = _poll(db, task, now, client, deadline)
    except BackendUnavailable as exc:  # not configured
        if task.status == "queued":
            return _fail_unclaimed(db, task, now, "open_failed", exc.message, account_id=task.linkedin_account_id or _account_id(db))
        return _finish(db, task, now, "open_failed", error=exc.message, page_loads=0)
    except Scraper0Error as exc:
        if task.status == "queued":
            return _fail_unclaimed(db, task, now, "open_failed", exc.message, account_id=task.linkedin_account_id or _account_id(db))
        # a claimed job: scraper0 may still finish it; the next step polls again (the stale rule ends it eventually)
        log.warning("company_page_poll_unreachable", task_id=task.id, error=exc.kind)
        did = "waiting"
    finally:
        if own_client and client is not None:
            client.close()
    _release_turn(db, task_id, lease_until, now + timedelta(seconds=settings.scraper0_poll_s))
    return did


def _left(deadline: float, client: Scraper0Client) -> float:
    """Seconds left before ``deadline``, read on the client's clock (the clock the deadline is an instant on)."""
    return deadline - client.clock()


def _submit(db: Session, task: WorkerTask, now: datetime, client: Scraper0Client, deadline: float) -> str:
    """A queued task's step: the slot, the gates, the pre-flight and ONE submit. A refusal that ends the task leaves
    ``claimed_at`` NULL (nothing was handed out); ``claimed_at`` is set only once scraper0 accepted the call."""
    from sales0.scraper import scraper0_adapt as adapt
    from sales0.services import read_backend

    account_id = task.linkedin_account_id or _account_id(db)
    if _left(deadline, client) < MIN_REQUEST_S:
        return "waiting"  # too little time left for a request: the next step sends it (nothing was asked)
    if not _reserve_submit(db, task.id, account_id, now):
        return "waiting"  # one scraper0 call per account: after the other company page / the run
    db.refresh(task)
    reason = _refuse(db, now, account_id)
    if reason:
        return _fail_unclaimed(db, task, now, "refused", reason, account_id=account_id)
    slug = company_slug(task.target_url)
    if slug is None:
        return _fail_unclaimed(db, task, now, "invalid", "Not a LinkedIn company page URL", account_id=account_id)
    target = read_backend.scraper0_target(db, account_id)
    if target is None:
        return _fail_unclaimed(db, task, now, "open_failed", adapt.RUN_AS_MISSING_MESSAGE, account_id=account_id)
    blocked = _preflight(db, client, target.run_as, account_id, now, deadline)
    if blocked is not None:
        outcome, message = blocked
        if outcome == "session_missing":
            linkedin_accounts.mark_not_connected(db, message, account_id, now=now)
        return _fail_unclaimed(db, task, now, outcome, message, account_id=account_id)
    if _left(deadline, client) < MIN_REQUEST_S:
        return "waiting"  # the pre-flight used the step's time: the submit goes on the next step, never past the deadline
    answer = client.submit("company_page_text", adapt.company_input(f"company/{slug}"), target.run_as, deadline=deadline)
    reaction = adapt.react_v2(answer, now=now)
    busy, waits = _waits(task.outcome)
    task.linkedin_account_id = account_id
    if reaction.kind == "wait":  # scraper0's >= 20 s between calls: the same call later, not an error (at most 5 times)
        if waits >= MAX_INTERVAL_WAITS:
            message = f"{_wording(reaction, target.run_as)} - gave up after {MAX_INTERVAL_WAITS} retries; press Research again later"
            return _fail_unclaimed(db, task, now, "open_failed", message, account_id=account_id)
        task.outcome = _mark(busy, waits + 1)
        task.scraper0_next_poll_at = now + timedelta(seconds=reaction.retry_after_s or 20)
        db.commit()
        return "waiting"
    if reaction.kind == "busy" and not busy:  # the first runner_busy: once more after BUSY_RETRY_S
        task.outcome = _mark(True, waits)
        task.scraper0_next_poll_at = now + timedelta(seconds=BUSY_RETRY_S)
        db.commit()
        return "waiting"
    if reaction.kind in ("busy", "cooldown", "page_budget", "unavailable", "bad_input"):
        # a final refusal: scraper0 opened nothing, so the task was never handed out (no claimed_at)
        if reaction.kind == "cooldown" and reaction.cooldown_until is not None:
            linkedin_accounts.note_scraper0_cooldown(db, account_id, reaction.cooldown_until, reaction.cooldown_kind)
        if reaction.kind == "bad_input":
            log.error("scraper0_invalid_input", task_id=task.id, code=reaction.code, field=adapt.invalid_field(reaction.message))
        outcome = COOLDOWN_OUTCOME if reaction.kind == "cooldown" else "open_failed"
        return _fail_unclaimed(db, task, now, outcome, _wording(reaction, target.run_as), account_id=account_id)
    task.worker_name, task.outcome, task.scraper0_job_id = SCRAPER0_WORKER, None, reaction.job_id
    if reaction.kind in ("pending", "ok"):  # scraper0 accepted the call: handed out, the visit counted from here
        task.status, task.claimed_at, task.page_loads = "claimed", now, 1
        db.commit()
        log.info("company_page_claimed", task_id=task.id, worker=SCRAPER0_WORKER, job_id=reaction.job_id)
        if reaction.kind == "pending":
            return "submitted"
        return _react(db, task, now, reaction, target.run_as)
    # any other answer to a ``timeout_s`` 0 submit is a refusal with no job (contract: "a refusal ... is still
    # answered at once with no job"), so nothing was opened: not handed out (claimed_at stays NULL) and only page
    # loads scraper0 explicitly reports are counted (never the "runner reported" fallback of 1)
    task.worker_name = None
    db.commit()
    loads = adapt.page_loads_of(reaction.usage, None, runner_reported=False)
    return _react(db, task, now, reaction, target.run_as, page_loads=loads)


def _poll(db: Session, task: WorkerTask, now: datetime, client: Scraper0Client, deadline: float) -> str:
    from sales0.scraper import scraper0_adapt as adapt

    if not task.scraper0_job_id:  # cannot happen for rows we wrote
        return _finish(db, task, now, "page_error", error="the scraper0 job id is missing", page_loads=0)
    reaction = adapt.react_job(client.job(task.scraper0_job_id, deadline=deadline), now=now)
    if reaction.kind == "pending":
        return "polled"  # the next poll time is set when the step releases its lease
    run_as = _run_as(db, task) or "the account owner"
    return _react(db, task, now, reaction, run_as)


def _run_as(db: Session, task: WorkerTask) -> str | None:
    from sales0.services import read_backend

    target = read_backend.scraper0_target(db, task.linkedin_account_id)
    return target.run_as if target else None


def _react(db: Session, task: WorkerTask, now: datetime, reaction: Reaction, run_as: str, *,
           page_loads: int | None = None) -> str:  # fmt: skip
    """A terminal scraper0 answer onto the existing task outcomes (record_result's bookkeeping). ``page_loads``
    overrides the reaction's count (a refusal at submit opened nothing)."""
    from sales0.scraper import scraper0_adapt as adapt
    from sales0.services import session as session_service

    account_id = task.linkedin_account_id or _account_id(db)
    loads = reaction.page_loads if page_loads is None else page_loads
    kind = reaction.kind
    if kind == "ok":
        page = adapt.company_page(reaction.output)  # lenient: missing fields -> "" (an empty text fails as "empty")
        out = {"title": page.title, "url": page.url, "text": page.text}
        return _finish(db, task, now, "done", out=out, page_loads=loads)
    if kind == "safety":
        if reaction.cooldown_until is not None:
            linkedin_accounts.note_scraper0_cooldown(db, account_id, reaction.cooldown_until, reaction.cooldown_kind or reaction.safety_kind)
        stop_kind = reaction.safety_kind or "rate_limited"
        fix = session_service.safety_message(stop_kind, reaction.safety_url, read_backend="scraper0", email=run_as)
        return _finish(db, task, now, "safety_stop", kind=stop_kind, error=fix, page_loads=loads)
    if kind == "session_missing":
        return _finish(db, task, now, "session_missing", error=_login_text(run_as), page_loads=loads)
    if kind == "cooldown":
        if reaction.cooldown_until is not None:
            linkedin_accounts.note_scraper0_cooldown(db, account_id, reaction.cooldown_until, reaction.cooldown_kind)
        return _finish(db, task, now, COOLDOWN_OUTCOME, error=_wording(reaction, run_as), page_loads=loads)
    if kind in ("unavailable", "bad_input", "busy", "page_budget"):
        if kind == "bad_input":
            log.error("scraper0_invalid_input", task_id=task.id, code=reaction.code, field=adapt.invalid_field(reaction.message))
        return _finish(db, task, now, "open_failed", error=_wording(reaction, run_as), page_loads=loads)
    # page_error | lost | cancelled | anything new: the page was not read; no cool-down
    return _finish(db, task, now, "page_error", error=_wording(reaction, run_as), page_loads=loads)


__all__ = [
    "CAPABILITY", "PageStatus", "advance_scraper0_task", "claim_next", "pending_scraper0_tasks", "company_slug", "latest_text", "queue_for_prospect", "record_result",
    "in_flight_clause", "scraper0_call_in_flight", "status_for", "tasks_today",
]
