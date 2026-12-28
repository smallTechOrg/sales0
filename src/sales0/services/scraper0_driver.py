"""Hosted step driver for scraper0 runs (SMA-187 Phase 4).

architecture.md -> "## scraper0 backend (SMA-187 Phase 4)" -> "Hosted step driver". Cloud Run gives CPU only during a
request, so a hosted run of a scraper0 account cannot live in the process. scraper0 calls are asynchronous jobs, so
the hosted app drives the run itself in short steps: each step does ONE bounded unit of work (at most one scraper0
request plus at most one triage batch), keeps everything it learnt in ``scraper0_run_state`` and releases its lease,
so any instance or request (the Runs page poller, ``POST /api/scraper0/tick``) can continue the run.

Dedupe, triage, caps, cool-downs and the run outcome are NOT re-implemented here: posts go through the laptop
worker's own server path (``hosted_runs.upload_posts`` / ``upload_links`` / ``complete``, i.e.
``discovery_job._Run``), watch runs through ``watch_job._WatchRun`` and ``watch_job.finalise_watch``, so a hosted
scraper0 run stores exactly what a local or laptop run over the same posts stores.

Phases (``scraper0_run_state.phase``): ``preflight`` -> ``submit`` -> ``poll`` -> ``upload`` (discovery) / ``ingest``
(watch) -> ``links`` -> ``finish`` -> ... -> ``complete`` -> ``done``. For a watch run the ``merger`` column holds the
current profile (``profile_id``, ``profile_url``, ``slug``) and ``pending`` the scraper0 output still to ingest.

The only ``POST /v1/jobs/{id}/cancel`` sales0 ever sends is here, once, for the state row's own job, after an admin
pressed Stop (``hosted_runs.cancel_run`` sets ``cancel_requested``).
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from sales0.clock import ensure_utc, local_today, utcnow
from sales0.config import Settings, get_settings
from sales0.db.models import ScrapeRun, ScrapeRunKeyword, Scraper0RunState, WatchRun
from sales0.llm import LLMClient
from sales0.logging import get_logger
from sales0.scraper import permalink
from sales0.scraper import scraper0_adapt as adapt
from sales0.scraper.errors import BackendUnavailable
from sales0.scraper.scraper0_adapt import PassMerger, Reaction
from sales0.scraper.scraper0_adapt import INTERVAL_REFUSED_MESSAGE as INTERVAL_REFUSED
from sales0.scraper.scraper0_adapt import JOB_DID_NOT_FINISH_MESSAGE as JOB_UNFINISHED
from sales0.scraper.scraper0_backend import BUSY_WAIT_S, INTERVAL_RETRIES, WALL_LIMIT_S
from sales0.scraper.scraper0_client import Scraper0Client, Scraper0Error
from sales0.scraper.urls import base_url
from sales0.scraper.variants import SearchPass, plan_passes
from sales0.services import hosted_runs, linkedin_accounts, read_backend
from sales0.services import run_reports as p
from sales0.services import runs as runs_service
from sales0.services._common import clip

log = get_logger("sales0.scraper0_driver")

WORKER_NAME = hosted_runs.SCRAPER0_WORKER_NAME  # scrape_runs.worker_name of a driver-owned run
LEASE_SLACK_S = 10.0  # a step's lease = its budget + this (so the lease always outlives the step budget)
MIN_CALL_S = 3.0  # a unit that needs a scraper0 request starts it only with at least this much of the step left
LOST_TEXT = "scraper0 runner stopped answering mid-call — retry later"
SUBMIT_UNCONFIRMED = "submit_unconfirmed"  # Reaction.code: a marked submit got no answer within SUBMIT_GIVE_UP_S
SUBMIT_UNCONFIRMED_TEXT = (
    "This read was sent to scraper0 several times and its answer never arrived - given up (scraper0 may have read it)"
)
# A submit whose answer was lost (a step died, scraper0 did not answer) is sent again with the same Idempotency-Key:
# scraper0 answers the job it already queued. This long after the first send it is given up, so that a step that
# always dies there cannot hold the run for ever.
SUBMIT_GIVE_UP_S = 600.0
_TERMINAL_SKIP = ("pending", "wait", "busy")
# A poll scraper0 does not answer (network / timeout / an HTTP answer without a scraper0 error code, after the client's
# own retries) keeps the job; this many in a row end the run "scraper0 at <host> did not answer" (scraper0-backend.md).
UNREACHABLE_POLL_LIMIT = 3


# Driver-only keys kept beside ``PassMerger.to_dict()`` in ``scraper0_run_state.merger`` (discovery; JSON-safe):
# the ref each kept post was queued for upload under (parallel to ``posts``: its SeenPost row's ``source_ref``), and
# ``{queued ref: permalink}`` found by a later pass for an already-uploaded post, waiting for ``upload_links``.
_QUEUED_REFS = "queued_refs"
_UPGRADE_LINKS = "upgrade_links"


def _queued_refs(saved: dict, merger: PassMerger) -> list[str]:
    refs = [r for r in (saved.get(_QUEUED_REFS) or []) if isinstance(r, str)][: len(merger.posts)]
    return refs + [x.source_ref for x in merger.posts[len(refs):]]


def _upgrade_links(saved: dict | None) -> dict[str, str]:
    links = (saved or {}).get(_UPGRADE_LINKS)
    if not isinstance(links, dict):
        return {}
    return {k: v for k, v in links.items() if isinstance(k, str) and isinstance(v, str)}


def _page_error(message: str | None) -> str:
    """"Page error: <detail>" with any "Page error:" the message already carries stripped (never doubled)."""
    detail = adapt.page_error_detail(message)
    return f"Page error: {detail}" if detail else "Page error"


@dataclass(frozen=True)
class StepResult:
    run_id: int | None
    task_id: int | None
    did: str  # claimed|preflight|submitted|polled|uploaded|links|finished|ingested|completed|waiting|busy|nothing|error


@dataclass(frozen=True)
class AdvanceReport:
    steps: list[StepResult]
    elapsed_ms: int

    @property
    def claimed(self) -> int:
        return sum(1 for s in self.steps if s.did == "claimed")

    @property
    def run_ids(self) -> list[int]:
        return sorted({s.run_id for s in self.steps if s.run_id is not None})

    @property
    def task_ids(self) -> list[int]:
        return sorted({s.task_id for s in self.steps if s.task_id is not None})


# ---------------------------------------------------------------------- entry points
def advance_due(
    db: Session,
    *,
    now: datetime | None = None,
    budget_s: float | None = None,
    llm: LLMClient | None = None,
    client: Scraper0Client | None = None,
    clock: Callable[[], float] | None = None,
    resolver: Callable[[str], str] | None = None,
    rng: random.Random | None = None,
) -> AdvanceReport:
    """Advance whatever scraper0 work is due, for at most ``budget_s`` (default ``SALES0_SCRAPER0_STEP_BUDGET_S``).

    1. ``hosted_runs.reap_stale``; 2. claim the oldest queued run when no run is running;
    3. advance the active driver-owned run, one unit per step, while a unit is due now and less than half the budget
    is used; 4. advance every pending scraper0 company-page task. Hosted only (local mode: an empty report). Never
    raises: an exception ends that step, is logged, and the lease is released.

    Time limit: ONE clock (``clock``; default the passed client's clock, else ``time.monotonic``) gives the deadline
    ``start + budget``; every scraper0 request of every step and task (retries and the Stop's cancel included) carries
    it as ``deadline=``, translated onto the client's own clock, and a client built here is built on ``clock``."""
    settings = get_settings()
    clock = _clock_of(clock, client)
    start = clock()
    if not settings.is_hosted:
        return AdvanceReport(steps=[], elapsed_ms=0)
    budget = float(budget_s if budget_s is not None else settings.scraper0_step_budget_s)
    deadline = start + budget
    steps: list[StepResult] = []
    shared = _ClientHolder(settings, client, clock)
    try:
        try:
            hosted_runs.reap_stale(db, now)
        except Exception as exc:  # noqa: BLE001 - one failed sweep must not stop the steps
            db.rollback()
            log.exception("scraper0_reap_failed", error_type=type(exc).__name__)

        run_id = _active_run_id(db)
        if run_id is None:
            claimed = _claim_next(db, now)
            if claimed is not None:
                steps.append(claimed)
                run_id = claimed.run_id if claimed.did == "claimed" else None

        if run_id is not None:
            while True:
                result = _advance(db, run_id, deadline=deadline, budget=budget, now=now, llm=llm, holder=shared,
                                  clock=clock, resolver=resolver, rng=rng)
                steps.append(result)
                if result.did in ("busy", "waiting", "nothing", "completed", "error"):
                    break
                if clock() - start >= budget / 2 or not _due(db, run_id, now):
                    break

        try:
            from sales0.services.research import linkedin_page

            for task_id in linkedin_page.pending_scraper0_tasks(db):
                if deadline - clock() < MIN_CALL_S:
                    break
                task_client = shared.try_get()  # None (not configured): the task fails itself with the reason
                try:
                    did = linkedin_page.advance_scraper0_task(
                        db, task_id, now=now, client=task_client, deadline=_deadline_on(task_client, deadline, clock)
                    )
                except Exception as exc:  # noqa: BLE001
                    db.rollback()
                    log.exception("scraper0_task_step_failed", task_id=task_id, error_type=type(exc).__name__)
                    did = "error"
                steps.append(StepResult(run_id=None, task_id=task_id, did=did))
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            log.exception("scraper0_tasks_failed", error_type=type(exc).__name__)
    finally:
        shared.close()
    elapsed_ms = int((clock() - start) * 1000)
    if steps:
        log.info("scraper0_advance", steps=len(steps), did=[s.did for s in steps][:20], elapsed_ms=elapsed_ms)
    return AdvanceReport(steps=steps, elapsed_ms=elapsed_ms)


def advance_run(
    db: Session,
    run_id: int,
    *,
    deadline: float,
    now: datetime | None = None,
    llm: LLMClient | None = None,
    client: Scraper0Client | None = None,
    clock: Callable[[], float] | None = None,
    resolver: Callable[[str], str] | None = None,
    rng: random.Random | None = None,
) -> StepResult:
    """ONE step of a driver-owned run (leased; ``busy`` when another step holds the lease). Never raises.
    ``deadline`` is an instant on ``clock`` (default: the client's clock, else ``time.monotonic``)."""
    settings = get_settings()
    clock = _clock_of(clock, client)
    holder = _ClientHolder(settings, client, clock)
    try:
        return _advance(db, run_id, deadline=deadline, budget=float(settings.scraper0_step_budget_s), now=now, llm=llm,
                        holder=holder, clock=clock, resolver=resolver, rng=rng)
    finally:
        holder.close()


# ---------------------------------------------------------------------- helpers: client, selection, lease
def _clock_of(clock: Callable[[], float] | None, client: Scraper0Client | None) -> Callable[[], float]:
    if clock is not None:
        return clock
    return client.clock if client is not None else time.monotonic


def _deadline_on(client: Scraper0Client | None, deadline: float, clock: Callable[[], float]) -> float:
    """``deadline`` (an instant on ``clock``) as an instant on ``client``'s clock (``time.monotonic`` when None: the
    callee builds its own client on it). Identity when both are one clock."""
    target = client.clock if client is not None else time.monotonic
    if target is clock:
        return deadline
    return target() + max(0.0, deadline - clock())


class _ClientHolder:
    """The scraper0 client of one advance call: the caller's, or one built lazily (and closed) here, on ``clock``."""

    def __init__(self, settings: Settings, client: Scraper0Client | None, clock: Callable[[], float]) -> None:
        self.settings = settings
        self.client = client
        self.clock = clock
        self.own = False

    def get(self) -> Scraper0Client:
        if self.client is None:
            # on the driver's clock (one clock for every time limit); BackendUnavailable when not configured
            self.client = read_backend.scraper0_client(self.settings, clock=self.clock)
            self.own = True
        return self.client

    def try_get(self) -> Scraper0Client | None:
        try:
            return self.get()
        except BackendUnavailable:
            return None

    def close(self) -> None:
        if self.own and self.client is not None:
            self.client.close()
        self.client, self.own = (None, False) if self.own else (self.client, False)


def _active_run_id(db: Session) -> int | None:
    return db.scalar(
        select(ScrapeRun.id).where(ScrapeRun.status == "running", ScrapeRun.worker_name == WORKER_NAME)
        .order_by(ScrapeRun.id).limit(1)
    )


def _next_run(db: Session) -> ScrapeRun | None:
    """The oldest queued run. One whose account does not read through scraper0 is refused (ended) by the claim."""
    return db.scalar(select(ScrapeRun).where(ScrapeRun.status == "queued").order_by(ScrapeRun.id).limit(1))


def _claim_next(db: Session, now: datetime | None) -> StepResult | None:
    try:
        if db.scalar(select(ScrapeRun.id).where(ScrapeRun.status == "running").limit(1)) is not None:
            return None  # one run at a time (another instance just claimed one)
        queued = _next_run(db)
        if queued is None:
            return None
        run_id = queued.id
        account_id = queued.linkedin_account_id or linkedin_accounts.default_account_id(db)
        if account_id is not None and hosted_runs.scraper0_task_in_flight(db, int(account_id), now or utcnow()):
            # one scraper0 call per LinkedIn account: the company-page job in flight ends first
            log.info("scraper0_claim_waits_for_task", run_id=run_id, linkedin_account_id=account_id)
            return StepResult(run_id=run_id, task_id=None, did="waiting")
        run = hosted_runs.claim_run(db, run_id, worker_name=WORKER_NAME, now=now)
        if run is None:
            db.expire_all()
            refused = db.get(ScrapeRun, run_id)
            if refused is not None and refused.status != "queued":
                return StepResult(run_id=run_id, task_id=None, did="completed")  # refused at claim (cap, cool-down, no scraper0)
            return StepResult(run_id=run_id, task_id=None, did="busy")
        if run.status != "running":  # nothing to plan (no keywords / nobody due): already closed
            return StepResult(run_id=run_id, task_id=None, did="completed")
        _ensure_state(db, run_id)
        db.commit()
        return StepResult(run_id=run_id, task_id=None, did="claimed")
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        log.exception("scraper0_claim_failed", error_type=type(exc).__name__)
        return StepResult(run_id=None, task_id=None, did="error")


def _ensure_state(db: Session, run_id: int) -> Scraper0RunState:
    st = db.get(Scraper0RunState, run_id)
    if st is None:
        kind = "watch" if db.get(WatchRun, run_id) is not None else "discovery"
        st = Scraper0RunState(run_id=run_id, kind=kind, phase="preflight")
        db.add(st)
        db.flush()
    return st


def _take_lease(db: Session, run_id: int, now: datetime, seconds: float) -> bool:
    res = db.execute(
        update(Scraper0RunState)
        .where(
            Scraper0RunState.run_id == run_id,
            or_(Scraper0RunState.lease_until.is_(None), Scraper0RunState.lease_until < now),
        )
        .values(lease_until=now + timedelta(seconds=seconds))
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return res.rowcount == 1


def _release_lease(db: Session, run_id: int) -> None:
    try:
        db.execute(
            update(Scraper0RunState).where(Scraper0RunState.run_id == run_id).values(lease_until=None)
            .execution_options(synchronize_session=False)
        )
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        log.exception("scraper0_lease_release_failed", run_id=run_id, error_type=type(exc).__name__)


def _after(value: datetime | None, now: datetime) -> bool:
    """``value`` is set and still in the future."""
    return value is not None and ensure_utc(value) > now


def _due(db: Session, run_id: int, now: datetime | None) -> bool:
    """Whether the run has a unit to do right now (no pause or poll interval pending)."""
    now = now or utcnow()
    db.expire_all()
    run = db.get(ScrapeRun, run_id)
    st = db.get(Scraper0RunState, run_id)
    if run is None or st is None or run.status != "running" or st.phase == "done":
        return False
    if st.phase == "submit":
        return not _after(st.not_before, now) or bool(run.cancel_requested)
    if st.phase == "poll":
        return not _after(st.next_poll_at, now) or (bool(run.cancel_requested) and not st.cancel_sent)
    return True


def _advance(
    db: Session, run_id: int, *, deadline: float, budget: float, now: datetime | None, llm: LLMClient | None,
    holder: _ClientHolder, clock: Callable[[], float], resolver: Callable[[str], str] | None, rng: random.Random | None,
) -> StepResult:
    settings = get_settings()
    stamp = now or utcnow()
    started = clock()
    try:
        db.expire_all()
        run = db.get(ScrapeRun, run_id)
        if run is None or run.status != "running" or run.worker_name != WORKER_NAME:
            return StepResult(run_id=run_id, task_id=None, did="nothing")
        st = _ensure_state(db, run_id)
        if st.phase == "done":
            return StepResult(run_id=run_id, task_id=None, did="nothing")
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        log.exception("scraper0_step_load_failed", run_id=run_id, error_type=type(exc).__name__)
        return StepResult(run_id=run_id, task_id=None, did="error")
    # the lease outlives the longest step: max(this advance's budget, the configured step budget) + LEASE_SLACK_S
    lease_s = max(budget, float(settings.scraper0_step_budget_s)) + LEASE_SLACK_S
    if not _take_lease(db, run_id, stamp, lease_s):
        return StepResult(run_id=run_id, task_id=None, did="busy")
    try:
        unit = _Unit(db, run_id, settings=settings, now=stamp, llm=llm, holder=holder, clock=clock, deadline=deadline,
                     budget=budget, resolver=resolver or permalink.resolve_short_link, rng=rng or random.Random())
        did = unit.execute()
    except Exception as exc:  # noqa: BLE001 - a step must never raise into the route
        db.rollback()
        log.exception("scraper0_step_failed", run_id=run_id, error_type=type(exc).__name__)
        did = "error"
    finally:
        _release_lease(db, run_id)
    log.info("scraper0_step", run_id=run_id, did=did, duration_ms=int((clock() - started) * 1000))
    return StepResult(run_id=run_id, task_id=None, did=did)


# ---------------------------------------------------------------------- one unit of work
class _Unit:
    """One step's unit of work on one run. Reads the state row, does ONE thing, writes the state row back."""

    def __init__(
        self, db: Session, run_id: int, *, settings: Settings, now: datetime, llm: LLMClient | None,
        holder: _ClientHolder, clock: Callable[[], float], deadline: float, budget: float,
        resolver: Callable[[str], str], rng: random.Random,
    ) -> None:
        self.db, self.run_id, self.settings, self.now, self.llm = db, run_id, settings, now, llm
        self.holder, self.clock, self.deadline, self.resolver, self.rng = holder, clock, deadline, resolver, rng
        self.budget = budget
        self.step_text: str | None = None
        self.first_sent: datetime | None = None  # when the submit now sent again was first sent (see ``_submit``)

    # -------------------------------------------------------------- time limit (one clock: architecture.md)
    def _left(self) -> float:
        return self.deadline - self.clock()

    def _can_call(self) -> bool:
        """Enough of the step is left to start a scraper0 request (else the next step makes it)."""
        return self._left() >= MIN_CALL_S

    def _call_deadline(self, client: Scraper0Client) -> float:
        """The step deadline as an instant on ``client``'s clock: passed to EVERY client call."""
        return _deadline_on(client, self.deadline, self.clock)

    # -------------------------------------------------------------- shortcuts
    @property
    def run(self) -> ScrapeRun:
        run = self.db.get(ScrapeRun, self.run_id)
        assert run is not None
        return run

    @property
    def st(self) -> Scraper0RunState:
        st = self.db.get(Scraper0RunState, self.run_id)
        assert st is not None
        return st

    @property
    def watch(self) -> bool:
        return self.st.kind == "watch"

    @property
    def account_id(self) -> int:
        run = self.run
        return int(run.linkedin_account_id or linkedin_accounts.default_account_id(self.db))

    def _run_as(self) -> str:
        return linkedin_accounts.scraper0_run_as(self.db, self.account_id) or ""

    def _message(self, reaction: Reaction, action: str) -> str:
        client = self.holder.try_get()
        host = client.host if client is not None else None
        return adapt.unavailable_message(reaction, run_as=self._run_as(), action=action, tz=self.settings.tz, host=host)

    def _row(self) -> ScrapeRunKeyword | None:
        st = self.st
        return self.db.get(ScrapeRunKeyword, st.row_id) if st.row_id is not None else None

    def _rows(self) -> list[ScrapeRunKeyword]:
        return list(
            self.db.scalars(
                select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == self.run_id).order_by(ScrapeRunKeyword.id)
            ).all()
        )

    def _next_pending_row(self) -> ScrapeRunKeyword | None:
        return self.db.scalar(
            select(ScrapeRunKeyword)
            .where(ScrapeRunKeyword.run_id == self.run_id, ScrapeRunKeyword.status == "pending")
            .order_by(ScrapeRunKeyword.id).limit(1)
        )

    def _position(self, row: ScrapeRunKeyword) -> tuple[int, int]:
        index = int(self.db.scalar(select(func.count(ScrapeRunKeyword.id)).where(
            ScrapeRunKeyword.run_id == self.run_id, ScrapeRunKeyword.id <= row.id)) or 1)
        return index, int(self.run.keywords_planned or index)

    def _set_outcome(self, outcome: str, **fields: Any) -> None:
        st = self.st
        if st.outcome:  # the first outcome wins (e.g. a Stop after a safety stop)
            return
        st.outcome = {"outcome": outcome, **{k: v for k, v in fields.items() if v is not None}}

    def _note_pause(self, reaction: Reaction) -> None:
        until = reaction.cooldown_until
        if until is None:
            return
        try:
            linkedin_accounts.note_scraper0_cooldown(
                self.db, self.account_id, until, reaction.cooldown_kind or reaction.safety_kind
            )
            self.db.flush()
        except Exception as exc:  # noqa: BLE001 - storing the pause must not hide the reaction itself
            log.warning("scraper0_cooldown_store_failed", run_id=self.run_id, error_type=type(exc).__name__)

    # -------------------------------------------------------------- dispatch
    def execute(self) -> str:
        phase = self.st.phase
        handler = {
            "preflight": self._preflight,
            "submit": self._submit,
            "poll": self._poll,
            "upload": self._upload,
            "links": self._links,
            "finish": self._finish,
            "ingest": self._ingest,
            "complete": self._complete,
        }.get(phase)
        if handler is None:
            return "nothing"
        did = handler()
        self._touch()
        return did

    def _touch(self) -> None:
        """Every step: heartbeat, page loads mirrored onto the run, the step text. Commits."""
        self.db.flush()
        run = self.db.get(ScrapeRun, self.run_id)
        st = self.db.get(Scraper0RunState, self.run_id)
        if run is not None and st is not None and run.status == "running":
            run.heartbeat_at = self.now
            run.page_loads = max(int(run.page_loads or 0), int(st.page_loads or 0))
            if self.step_text:
                run.current_step = clip(self.step_text, 200)
        self.db.commit()

    # -------------------------------------------------------------- preflight
    def _preflight(self) -> str:
        st = self.st
        if self.run.cancel_requested:
            self._set_outcome("cancelled")
            st.phase = "complete"
            return "preflight"
        target = read_backend.scraper0_target(self.db, self.account_id)
        if target is None:
            self._set_outcome("open_failed", error=adapt.RUN_AS_MISSING_MESSAGE)
            st.phase = "complete"
            return "preflight"
        if not self._can_call():
            return "waiting"
        try:
            client = self.holder.get()
            runner = client.find_runner(target.run_as, deadline=self._call_deadline(client))
        except (BackendUnavailable, Scraper0Error) as exc:
            self._set_outcome("open_failed", error=clip(exc.message, 500))
            st.phase = "complete"
            return "preflight"
        aid = self.account_id
        if runner is None or runner.status != "online":
            code = "runner_not_found" if runner is None else "runner_offline"
            log.warning("scraper0_preflight", run_id=self.run_id, linkedin_account_id=aid, outcome=code)
            self._set_outcome("open_failed", error=self._message(Reaction(kind="unavailable", code=code, message=""),
                                                                 "search_posts"))
            st.phase = "complete"
            return "preflight"
        if runner.session_state != "ok":
            log.warning("scraper0_preflight", run_id=self.run_id, linkedin_account_id=aid, outcome="session_missing")
            self._set_outcome("session_missing")
            st.phase = "complete"
            return "preflight"
        if _after(runner.cooldown_until, self.now):
            reaction = Reaction(kind="cooldown", code="runner_rate_limited", message="",
                                cooldown_until=runner.cooldown_until, cooldown_kind=runner.cooldown_kind)
            self._note_pause(reaction)
            self._set_outcome("open_failed", error=self._message(reaction, "search_posts"))
            st.phase = "complete"
            return "preflight"
        cap, today = runner.page_loads_cap, runner.page_loads_today
        if cap is not None and today is not None and today >= cap:
            st.budget_hit = True  # the runner's day is used up: every keyword ends page_budget without a call
        log.info("scraper0_preflight", run_id=self.run_id, linkedin_account_id=aid, outcome="ok",
                 budget_exhausted=bool(st.budget_hit))
        st.phase = "submit"
        self.step_text = f"Runner '{runner.name or runner.runner_id}' online - reading through scraper0"
        return "preflight"

    # -------------------------------------------------------------- submit
    def _submit(self) -> str:
        st = self.st
        run = self.run
        self.first_sent = None
        if run.cancel_requested:
            st.job_action, st.job_submitted_at = None, None
            self._set_outcome("cancelled")
            st.phase = "complete"
            return "finished"
        if st.job_submitted_at is not None and not st.job_id:
            first = ensure_utc(st.job_submitted_at)
            if (self.now - first).total_seconds() >= SUBMIT_GIVE_UP_S:
                return self._unconfirmed_submit()
            # sent before, its answer never kept: the same call (same state, so the same key) is sent again below
            log.info("scraper0_submit_again", run_id=self.run_id, action=st.job_action, row_id=st.row_id)
            self.first_sent, st.job_submitted_at = first, None
        if st.row_id is None:
            started = self._start_watch_profile() if self.watch else self._start_keyword()
            if started is not None:
                return started
            st = self.st
        if self.watch:
            return self._submit_activity()
        return self._submit_pass()

    def _unconfirmed_submit(self) -> str:
        """A submit was marked (``job_submitted_at`` set, no ``job_id``) and, sent again for ``SUBMIT_GIVE_UP_S``,
        still has no saved answer (every step that sends it dies): this pass ends like a ``lost`` call (keyword /
        profile error, breaker untouched)."""
        st = self.st
        action = st.job_action or ("recent_activity" if self.watch else "search_posts")
        log.warning("scraper0_submit_unconfirmed", run_id=self.run_id, action=action, row_id=st.row_id)
        st.job_action, st.job_submitted_at = None, None
        if st.row_id is None:  # no keyword / profile was current: nothing to end
            return "nothing"
        self._terminal(Reaction(kind="lost", code=SUBMIT_UNCONFIRMED, message=SUBMIT_UNCONFIRMED_TEXT), action)
        return "submitted"

    def _waiting_for_pause(self) -> bool:
        return _after(self.st.not_before, self.now)

    def _start_keyword(self) -> str | None:
        """Pick the next keyword and plan its passes. Returns the step's ``did`` when no call follows."""
        st = self.st
        row = self._next_pending_row()
        if row is None:
            self._set_outcome("finished")
            st.phase = "complete"
            return "finished"
        if self._waiting_for_pause():
            return "waiting"
        s = self.settings
        caps = hosted_runs.caps_for(self.db, self.run, s)
        cap = max(0, min(max(1, min(caps.max_posts_per_keyword, caps.posts_left_today)), s.scrape_max_posts_per_keyword))
        plan = plan_passes(
            row.keyword_text,
            tuple(s.scrape_date_filters),
            s.scrape_sort,
            variants=s.scrape_variants and s.linkedin_mode == "live",
            max_passes=s.scrape_max_passes_per_keyword,
            today=local_today(s.tz),
        )
        st.row_id = row.id
        st.passes = [{"query": x.query, "date_filter": x.date_filter, "sort": x.sort, "kind": x.kind} for x in plan]
        st.pass_index = 0
        st.merger = PassMerger(row.keyword_text, cap).to_dict()
        st.pending, st.short_links, st.link_refs, st.keyword_error = None, None, None, None
        st.interval_waits, st.busy_retried, st.not_before = 0, False, None
        row.status = "running"
        self.run.current_keyword = clip(row.keyword_text, 100)
        self.db.flush()
        return None

    def _keyword_done(self) -> bool:
        st = self.st
        merger = PassMerger.from_dict(st.merger or {})
        return bool(
            st.keyword_error is not None
            or st.budget_hit
            or merger.drift
            or (merger.full and merger.passes > 0)
            or st.pass_index >= len(st.passes or [])
        )

    def _submit_pass(self) -> str:
        st = self.st
        row = self._row()
        if row is None:  # the row vanished (run deleted mid-step): start over with the next one
            st.row_id = None
            return "nothing"
        s = self.settings
        if not st.budget_hit and runs_service.page_loads_today(self.db, account_id=self.account_id) >= s.scrape_max_pageloads_per_day:
            st.budget_hit = True  # sales0's own daily page-load cap, checked before every pass as the browser does
        if self._keyword_done():
            return self._keyword_work_next("finished")
        if self._waiting_for_pause():
            return "waiting"
        spec = (st.passes or [])[st.pass_index]
        merger = PassMerger.from_dict(st.merger or {})
        search = SearchPass(query=spec["query"], date_filter=spec["date_filter"], sort=spec["sort"], kind=spec["kind"])
        inp = adapt.search_input(
            search,
            max_posts=min(adapt.SEARCH_MAX_POSTS, merger.cap + len(merger.posts)),
            settings=s,
            permalinks_left=max(0, s.scrape_permalink_max_per_keyword - merger.permalink_attempts),
        )
        index, total = self._position(row)
        self.step_text = (
            f"Searching '{row.keyword_text}' ({index}/{total}), pass {st.pass_index + 1}/{len(st.passes or [])}, "
            "through scraper0"
        )
        return self._send("search_posts", inp)

    def _send(self, action: str, inp: dict) -> str:
        """Submit one read (the unit's one request) and act on the answer."""
        st = self.st
        if not self._can_call():
            return "waiting"
        try:
            client = self.holder.get()
        except BackendUnavailable as exc:
            self._set_outcome("open_failed", error=clip(exc.message, 500))
            st.phase = "upload" if st.pending and not self.watch else "complete"
            return "submitted"
        # Mark the submit BEFORE it leaves, committed, with the time of its FIRST send: a crash after the send is then
        # seen by the next step, which sends the same call again (same key: never a second read of the page).
        st.job_id, st.job_action, st.job_submitted_at = None, action, self.first_sent or self.now
        self.first_sent = None
        run_as = self._run_as()
        key = self._read_key(run_as, inp)
        self.db.commit()
        try:
            answer = client.submit(action, inp, run_as, key=key, deadline=self._call_deadline(client))
        except Scraper0Error as exc:
            st = self.st
            if exc.kind == "unreachable":
                st.unreachable_polls = int(st.unreachable_polls or 0) + 1
                log.warning("scraper0_submit_unreachable", run_id=self.run_id, action=action, count=st.unreachable_polls)
                if st.unreachable_polls < UNREACHABLE_POLL_LIMIT:
                    # scraper0 may have queued it: keep the mark and ask again with the same key, as for a poll
                    st.not_before = self.now + timedelta(seconds=float(self.settings.scraper0_poll_s))
                    self.step_text = "scraper0 did not answer - asking again shortly"
                    return "waiting"
            st.unreachable_polls = 0
            st.job_action, st.job_submitted_at = None, None
            self._set_outcome("open_failed", error=clip(exc.message, 500))
            st.phase = "upload" if st.pending and not self.watch else "complete"
            return "submitted"
        st = self.st
        st.job_submitted_at = None  # the answer is in hand: _react records the job (pending) or ends the call
        st.unreachable_polls = 0
        reaction = adapt.react_v2(answer, now=self.now)
        st.job_action = action
        self._react(reaction, action)
        return "submitted"

    def _read_key(self, run_as: str, inp: dict) -> str:
        """The name of the current call. The one retry after ``runner_busy`` is a new call: scraper0 queued the first
        one and ended it, and would only answer that again. A 429 queued nothing, so its retry keeps the name."""
        st = self.st
        name = f"run-{self.run_id}/row-{st.row_id}/pass-{int(st.pass_index or 0) + 1}/try-{2 if st.busy_retried else 1}"
        return adapt.read_key(name, ensure_utc(st.created_at), run_as, inp)

    # -------------------------------------------------------------- poll
    def _poll(self) -> str:
        st = self.st
        run = self.run
        action = st.job_action or ("recent_activity" if self.watch else "search_posts")
        if not st.job_id:
            st.job_submitted_at = None
            st.phase = "submit"
            return "nothing"
        if run.cancel_requested and not st.cancel_sent:
            if not self._can_call():
                return "waiting"
            try:
                client = self.holder.get()
                # the ONLY cancel sales0 sends: an admin Stop, this run's own job; time-limited like every call
                client.cancel(st.job_id, deadline=self._call_deadline(client))
            except (BackendUnavailable, Scraper0Error) as exc:
                log.warning("scraper0_cancel_failed", run_id=self.run_id, error=getattr(exc, "kind", None))
            st.cancel_sent = True
            st.next_poll_at = None
            log.info("scraper0_cancel_sent", run_id=self.run_id, job_id=st.job_id)
            self.step_text = "Stopping - asked scraper0 to cancel the current read"
            return "polled"
        if _after(st.next_poll_at, self.now):
            return "waiting"
        submitted = ensure_utc(st.job_submitted_at) if st.job_submitted_at else self.now
        running_s = max(0, int((self.now - submitted).total_seconds()))
        if running_s >= WALL_LIMIT_S.get(action, 1065.0):
            log.warning("scraper0_job_unfinished", run_id=self.run_id, action=action, job_id=st.job_id)
            self._clear_job()
            self._react(Reaction(kind="page_error", code="job_unfinished", message=JOB_UNFINISHED), action)
            return "polled"
        if not self._can_call():
            return "waiting"
        try:
            client = self.holder.get()
            answer = client.job(st.job_id, deadline=self._call_deadline(client))
        except Scraper0Error as exc:
            if exc.kind == "unreachable":
                st.unreachable_polls = int(st.unreachable_polls or 0) + 1
                log.warning("scraper0_poll_unreachable", run_id=self.run_id, job_id=st.job_id, count=st.unreachable_polls)
                if st.unreachable_polls >= UNREACHABLE_POLL_LIMIT:
                    # scraper0 itself is not answering: the run ends "scraper0 at <host> did not answer" (run-level)
                    self._clear_job()
                    self._terminal(Reaction(kind="unavailable", code=adapt.UNREACHABLE_CODE, message=exc.message),
                                   action, unavailable=True)
                    return "polled"
                # the job may still finish on the runner: keep it and poll again (up to UNREACHABLE_POLL_LIMIT polls)
                st.next_poll_at = self.now + timedelta(seconds=float(self.settings.scraper0_poll_s))
                self.step_text = "scraper0 did not answer - asking again shortly"
                return "waiting"
            self._clear_job()
            self._set_outcome("open_failed", error=clip(exc.message, 500))
            st.phase = "upload" if st.pending and not self.watch else "complete"
            return "polled"
        except BackendUnavailable as exc:
            self._clear_job()
            self._set_outcome("open_failed", error=clip(exc.message, 500))
            st.phase = "upload" if st.pending and not self.watch else "complete"
            return "polled"
        st.unreachable_polls = 0  # scraper0 answered: the count is of CONSECUTIVE unanswered polls
        reaction = adapt.react_job(answer, now=self.now)
        if reaction.kind == "pending":
            st.next_poll_at = self.now + timedelta(seconds=float(self.settings.scraper0_poll_s))
            self.step_text = f"Waiting for scraper0 (running {running_s // 60}m {running_s % 60}s)"
            return "polled"
        self._clear_job()
        self._react(reaction, action)
        return "polled"

    def _clear_job(self) -> None:
        st = self.st
        st.job_id, st.job_submitted_at, st.next_poll_at = None, None, None
        st.unreachable_polls = 0  # the count belongs to the job in flight

    # -------------------------------------------------------------- reactions (both the /v2 answer and a poll)
    def _react(self, reaction: Reaction, action: str) -> None:
        st = self.st
        kind = reaction.kind
        if kind == "pending":
            st.job_id = reaction.job_id
            st.job_action = action
            st.job_submitted_at = self.now
            st.next_poll_at = self.now + timedelta(seconds=float(self.settings.scraper0_poll_s))
            st.phase = "poll"
            return
        if kind == "wait":
            st.interval_waits = int(st.interval_waits or 0) + 1
            if st.interval_waits > INTERVAL_RETRIES:
                self._react(Reaction(kind="page_error", code=reaction.code, message=INTERVAL_REFUSED), action)
                return
            wait = reaction.retry_after_s if reaction.retry_after_s is not None else adapt.DEFAULT_INTERVAL_WAIT_S
            st.not_before = self.now + timedelta(seconds=max(0.0, float(wait)) + self.rng.uniform(0, 2))
            st.phase = "submit"
            return
        if kind == "busy":
            if not st.busy_retried:
                st.busy_retried = True
                st.not_before = self.now + timedelta(seconds=BUSY_WAIT_S)
                st.phase = "submit"
                return
            reaction = replace(reaction, kind="busy")
            self._terminal(reaction, action, unavailable=True)
            return
        self._terminal(reaction, action)

    def _terminal(self, reaction: Reaction, action: str, *, unavailable: bool = False) -> None:
        st = self.st
        st.interval_waits, st.busy_retried, st.not_before = 0, False, None
        out = reaction.output if reaction.output is not None else reaction.partial
        st.page_loads = int(st.page_loads or 0) + adapt.page_loads_of(
            reaction.usage, out, runner_reported=reaction.runner_reported
        )
        self._note_pause(reaction)
        log.info("scraper0_read", run_id=self.run_id, linkedin_account_id=self.account_id, action=action,
                 reaction=reaction.kind, code=reaction.code, job_id=reaction.job_id, page_loads=st.page_loads)
        if self.watch:
            self._terminal_watch(reaction, action, unavailable=unavailable)
        else:
            self._terminal_discovery(reaction, action, unavailable=unavailable)

    def _terminal_discovery(self, reaction: Reaction, action: str, *, unavailable: bool) -> None:
        st = self.st
        kind = reaction.kind
        row = self._row()
        keyword = row.keyword_text if row is not None else ""
        if kind == "ok":
            self._merge(reaction.output or {}, reaction, keyword)
            st.pass_index = int(st.pass_index or 0) + 1
            self._keyword_work_next("polled")
            return
        if isinstance(reaction.partial, dict):
            self._merge(reaction.partial, reaction, keyword)
        if unavailable or kind in ("unavailable", "bad_input", "cooldown"):
            if kind == "bad_input":
                log.error("scraper0_invalid_input", run_id=self.run_id, action=action, code=reaction.code,
                          message=reaction.message[:200])
            self._set_outcome("open_failed", error=clip(self._message(reaction, action), 500))
        elif kind == "page_budget":
            st.budget_hit = True
        elif kind == "safety":
            self._set_outcome("safety_stop", kind=reaction.safety_kind or "rate_limited",
                              url=clip(reaction.safety_url or base_url(self.settings), 2000), row_id=st.row_id)
        elif kind == "session_missing":
            self._set_outcome("session_missing")
        elif kind == "cancelled":
            self._set_outcome("cancelled")
        elif kind == "lost":  # NOT counted by the consecutive-error breaker
            st.keyword_error = clip(SUBMIT_UNCONFIRMED_TEXT if reaction.code == SUBMIT_UNCONFIRMED else LOST_TEXT, 300)
        else:  # page_error and anything unknown
            st.keyword_error = clip(_page_error(reaction.message), 300)
            st.consecutive_errors = int(st.consecutive_errors or 0) + 1
            if st.consecutive_errors >= self.settings.scrape_max_consecutive_errors:
                log.warning("scraper0_consecutive_errors", run_id=self.run_id, count=st.consecutive_errors)
                self._set_outcome("safety_stop", kind="rate_limited", url=base_url(self.settings), row_id=st.row_id)
        self._keyword_work_next("polled")

    def _merge(self, out: dict, reaction: Reaction, keyword: str) -> None:
        """Fold one pass in. A post new to the keyword is queued for upload under its ref of that pass; a later
        sighting that gives an already-queued post its permalink queues ``{queued ref: permalink}`` for
        ``upload_links`` (the SeenPost row is keyed by the ref it was uploaded under), and short links are keyed by
        the queued ref too, so the server's ``link_refs`` match them."""
        st = self.st
        saved = st.merger or {}
        merger = PassMerger.from_dict(saved)
        known = len(merger.posts)
        queued = _queued_refs(saved, merger)
        had_post_link = [x.link_kind == "post" and bool(x.url) for x in merger.posts]
        merger.add(adapt.pass_result(out, keyword=keyword, usage=reaction.usage, runner_reported=reaction.runner_reported))
        # posts new to the keyword are appended in order; read them from ``merger.posts`` (their final form: a card
        # seen twice in this same pass was upgraded there by its later sighting)
        new = merger.posts[known:]
        queued += [x.source_ref for x in new]
        pending = list(st.pending or [])
        upgrades = dict(saved.get(_UPGRADE_LINKS) or {})
        for i in range(known):
            post = merger.posts[i]
            if had_post_link[i] or post.link_kind != "post" or not post.url:
                continue
            at = next((j for j, d in enumerate(pending) if isinstance(d, dict) and d.get("source_ref") == queued[i]), None)
            if at is not None:  # not uploaded yet: upload the upgraded post instead (under its new ref)
                pending[at] = adapt.post_to_dict(post)
                queued[i] = post.source_ref
            else:
                upgrades[queued[i]] = post.url
        if new:
            pending += [adapt.post_to_dict(x) for x in new]
        st.pending = pending or None
        d = merger.to_dict()
        d[_QUEUED_REFS] = queued
        if upgrades:
            d[_UPGRADE_LINKS] = upgrades
        st.merger = d
        shorts = dict(st.short_links or {})
        for ref, post in zip(queued, merger.posts, strict=True):
            for link in adapt.short_links([post]).values():
                shorts.setdefault(ref, link)
        st.short_links = shorts or None

    def _keyword_work_next(self, did: str) -> str:
        """Where a discovery keyword goes once a call ended: upload what is pending, then finish or the next pass."""
        st = self.st
        if st.pending or _upgrade_links(st.merger):
            st.phase = "upload"
        elif st.outcome:
            st.phase = "complete"
        elif self.run.cancel_requested:
            self._set_outcome("cancelled")
            st.phase = "complete"
        elif self._keyword_done():
            st.phase = "links" if self._wanted_links() else "finish"
        else:
            st.phase = "submit"
        return did

    # -------------------------------------------------------------- upload / links / finish (discovery)
    def _payloads(self, posts: list[dict]) -> list[p.PostPayload]:
        out: list[p.PostPayload] = []
        for d in posts:
            try:
                out.append(p.PostPayload.model_validate(d))
            except ValidationError:
                try:
                    out.append(p.PostPayload.model_validate({**d, "raw_card": None}))
                except ValidationError:
                    log.warning("scraper0_post_dropped", run_id=self.run_id, ref=str(d.get("source_ref"))[:80])
        return out

    def _upload(self) -> str:
        st = self.st
        row = self._row()
        pending = list(st.pending or [])
        if row is None:
            st.pending = None
            if st.merger:
                st.merger = {k: v for k, v in st.merger.items() if k != _UPGRADE_LINKS}
            return self._keyword_work_next("uploaded")
        if not pending:
            st.pending = None
            if _upgrade_links(st.merger):
                return self._upload_upgrades(row.id)
            return self._keyword_work_next("uploaded")
        if self._left() < self.budget / 2:
            return "waiting"  # one triage batch needs at least half a step: the next step does it
        size = self.settings.scraper0_upload_batch
        batch, rest = pending[:size], pending[size:]
        row_id = row.id

        def applied(ack: p.KeywordAck) -> None:
            # runs inside upload_posts right before its final commit: the batch leaves ``pending`` in the SAME
            # transaction that records it as applied (upload_seq), so a crash keeps both or loses both (B4)
            st = self.st
            st.pending = rest or None
            if ack.link_refs:
                st.link_refs = list(dict.fromkeys([*(st.link_refs or []), *ack.link_refs]))
            if ack.stop_kind == "llm":
                self._set_outcome("finished")  # the server fails the run with the AI message (as for the laptop)

        hosted_runs.upload_posts(
            self.db, self.run_id, row_id, p.UploadPostsRequest(seq=row.upload_seq + 1, posts=self._payloads(batch)),
            llm=self.llm, now=self.now, on_applied=applied,
        )
        st = self.st
        if st.pending:
            st.phase = "upload"
            return "uploaded"
        return self._keyword_work_next("uploaded")

    def _upload_upgrades(self, row_id: int) -> str:
        """Attach the permalinks a later pass found for posts already uploaded (queued by ``_merge``). The queue
        leaves the state only in ``on_applied`` (same transaction as the attached links, B4)."""
        queued = _upgrade_links(self.st.merger)
        links = dict(list(queued.items())[: p.MAX_LINKS_PER_UPLOAD])

        def applied(_answer: p.UploadLinksResponse) -> None:
            st = self.st
            rest = {k: v for k, v in _upgrade_links(st.merger).items() if k not in links}
            st.merger = {k: v for k, v in (st.merger or {}).items() if k != _UPGRADE_LINKS}
            if rest:
                st.merger[_UPGRADE_LINKS] = rest
            if st.link_refs:  # a post with its permalink attached needs no short-link resolution
                st.link_refs = [r for r in st.link_refs if r not in links] or None

        hosted_runs.upload_links(
            self.db, self.run_id, row_id, p.UploadLinksRequest(links=links, attempts=0), now=self.now,
            on_applied=applied, count=False,  # the local path stores these with the post and counts nothing
        )
        return self._keyword_work_next("uploaded")

    def _wanted_links(self) -> dict[str, str]:
        st = self.st
        shorts = st.short_links or {}
        wanted: dict[str, str] = {}
        for ref in st.link_refs or []:
            if ref in shorts and ref not in wanted:
                wanted[ref] = shorts[ref]
            if len(wanted) >= self.settings.scrape_permalink_max_per_keyword:
                break
        return wanted if self.settings.scrape_permalink_max_per_keyword > 0 else {}

    def _links(self) -> str:
        st = self.st
        row = self._row()
        wanted = self._wanted_links()
        if row is None or not wanted:
            st.phase = "finish"
            return "links"
        if self._left() < float(self.settings.scraper0_short_link_budget_s):
            return "waiting"  # resolution may take its whole budget: only started when it fits in this step
        st.phase = "finish"
        row_id = row.id
        captured = adapt.resolve_links(
            wanted, base=base_url(self.settings), budget_s=float(self.settings.scraper0_short_link_budget_s),
            resolve=self.resolver,
        )
        self.db.flush()

        def applied(_answer: p.UploadLinksResponse) -> None:
            self.st.link_refs = None  # committed with the attached links

        hosted_runs.upload_links(
            self.db, self.run_id, row_id,
            p.UploadLinksRequest(links=dict(captured.links), attempts=int(captured.attempts)), now=self.now,
            on_applied=applied,
        )
        return "links"

    def _finish(self) -> str:
        st = self.st
        row = self._row()
        if row is None:
            st.row_id = None
            st.phase = "submit"
            return "finished"
        merger = PassMerger.from_dict(st.merger or {})
        res = merger.result(budget_hit=bool(st.budget_hit))
        meta = p.KeywordResultMeta(
            scrolls=max(0, res.scrolls), parse_errors=max(0, res.parse_errors), drift_warning=res.drift_warning,
            cards_found=max(0, res.cards_found), no_results=res.no_results, field_misses=dict(res.field_misses),
            strategy=str(res.strategy), passes=max(0, res.passes), expanded=max(0, res.expanded),
            stop_reason=str(res.stop_reason), page_loads=max(0, res.page_loads),
            page_loads_total=int(st.page_loads or 0), scan_error=st.keyword_error,
        )
        keyword_error = st.keyword_error
        row_id = row.id
        self.db.flush()

        def applied(ack: p.KeywordAck) -> None:
            # inside upload_posts, before its final commit: the keyword's state is cleared (and the stop recorded)
            # in the same transaction that closes the keyword, so a crash never closes it twice
            st = self.st
            if keyword_error is None:
                st.consecutive_errors = 0  # an ok keyword resets the breaker, as LinkedInSearcher.scan does
            runner_exhausted = bool(st.budget_hit) and merger.passes == 0  # the budget was gone before this keyword
            st.row_id, st.passes, st.pass_index, st.merger = None, None, 0, None
            st.pending, st.short_links, st.link_refs, st.keyword_error = None, None, None, None
            st.budget_hit = runner_exhausted
            if ack.stop_kind in ("post", "page"):
                self._set_outcome("cap_hit", cap_kind=ack.stop_kind)
            elif ack.stop_kind == "llm":
                self._set_outcome("finished")

        hosted_runs.upload_posts(
            self.db, self.run_id, row_id, p.UploadPostsRequest(seq=row.upload_seq + 1, final=True, result=meta),
            llm=self.llm, now=self.now, on_applied=applied,
        )
        st = self.st
        if st.outcome:
            st.phase = "complete"
            return "finished"
        seconds = self.rng.uniform(self.settings.scrape_keyword_pause_min_s, self.settings.scrape_keyword_pause_max_s)
        st.not_before = self.now + timedelta(seconds=seconds)
        st.phase = "submit"
        if self._next_pending_row() is not None:
            self.step_text = f"Pausing {round(seconds)}s before next keyword"
        return "finished"

    # -------------------------------------------------------------- watch
    def _watch_state(self) -> Any:
        from sales0.jobs import watch_job

        state = watch_job._WatchRun(  # noqa: SLF001
            self.db, self.run_id, self.settings, self.llm, lambda _s: None, self.rng, self.account_id
        )
        hits = self.db.scalar(select(WatchRun.hits).where(WatchRun.run_id == self.run_id))
        state.hits = int(hits or 0)
        state.consecutive_errors = int(self.st.consecutive_errors or 0)
        state.page_budget_hit = bool(self.st.budget_hit)
        return state

    def _start_watch_profile(self) -> str | None:
        from sales0.jobs import watch_job

        st = self.st
        while True:
            row = self._next_pending_row()
            if row is None:
                self._set_outcome("finished")
                st.phase = "complete"
                return "finished"
            visited = self.db.scalar(select(func.count(ScrapeRunKeyword.id)).where(
                ScrapeRunKeyword.run_id == self.run_id, ScrapeRunKeyword.status != "pending"))
            state = self._watch_state()
            if visited:
                # watch_phase's between-profile checks: the daily post cap, then the page-load / visit caps
                if runs_service.posts_seen_today(self.db, account_id=self.account_id) >= self.settings.scrape_max_posts_per_day:
                    self._set_outcome("cap_hit", cap_kind="post")
                    st.phase = "complete"
                    return "finished"
                kind = watch_job._daily_cap_reached(state)  # noqa: SLF001
                if kind is not None:
                    self._set_outcome("cap_hit", cap_kind=kind)
                    st.phase = "complete"
                    return "finished"
                if self._waiting_for_pause():
                    return "waiting"
            index, total = self._position(row)
            begun = state.begin_profile(row, index, total)
            st = self.st
            if begun is None:  # untracked since planning: skipped (committed), never visited
                continue
            profile_id, profile_url, slug = begun
            st.row_id = row.id
            st.merger = {"profile_id": profile_id, "profile_url": profile_url, "slug": slug}
            st.pending, st.keyword_error, st.interval_waits, st.busy_retried, st.not_before = None, None, 0, False, None
            self.db.flush()
            return None

    def _submit_activity(self) -> str:
        st = self.st
        row = self._row()
        ctx = st.merger or {}
        if row is None or not ctx.get("slug"):
            st.row_id = None
            return "nothing"
        if self._waiting_for_pause():
            return "waiting"
        s = self.settings
        remaining = s.scrape_max_posts_per_day - runs_service.posts_seen_today(self.db, account_id=self.account_id)
        max_posts = max(1, min(s.watch_max_posts_per_profile, remaining))
        try:
            inp = adapt.activity_input(str(ctx["slug"]), max_posts=max(1, min(max_posts, s.watch_max_posts_per_profile)),
                                       settings=s)
        except ValueError as exc:
            self._terminal(Reaction(kind="page_error", code=None, message=str(exc)), "recent_activity")
            return "finished"
        index, total = self._position(row)
        self.step_text = f"Checking {ctx['slug']} ({index}/{total}) through scraper0"
        return self._send("recent_activity", inp)

    def _terminal_watch(self, reaction: Reaction, action: str, *, unavailable: bool) -> None:
        st = self.st
        kind = reaction.kind
        ctx = st.merger or {}
        rr = reaction.runner_reported

        def pend(output: dict | None, after: str | None, **extra: Any) -> None:
            st.pending = {"output": output, "usage": reaction.usage, "runner_reported": rr, "after": after, **extra}
            st.phase = "ingest"

        partial = reaction.partial if isinstance(reaction.partial, dict) else None
        if kind == "ok":
            pend(reaction.output or {}, None)
            return
        if unavailable or kind in ("unavailable", "bad_input", "cooldown"):
            if kind == "bad_input":
                log.error("scraper0_invalid_input", run_id=self.run_id, action=action, code=reaction.code,
                          message=reaction.message[:200])
            self._set_outcome("open_failed", error=clip(self._message(reaction, action), 500))
            st.phase = "complete"
            return
        if kind == "session_missing":
            self._set_outcome("session_missing")
            st.phase = "complete"
            return
        if kind == "page_budget":
            st.budget_hit = True
            pend(partial or {}, "budget")
            return
        if kind == "safety":
            pend(partial, "stop", kind=reaction.safety_kind or "rate_limited",
                 url=reaction.safety_url or str(ctx.get("profile_url") or base_url(self.settings)))
            return
        if kind == "cancelled":
            pend(partial, "cancel")
            return
        if kind == "lost":
            pend(partial, "lost", message=SUBMIT_UNCONFIRMED_TEXT if reaction.code == SUBMIT_UNCONFIRMED else LOST_TEXT)
            return
        pend(partial, "fail", message=_page_error(reaction.message))

    def _ingest(self) -> str:
        st = self.st
        pending = dict(st.pending or {})
        row = self._row()
        ctx = dict(st.merger or {})
        if row is None or not ctx:
            st.pending, st.row_id, st.phase = None, None, "submit"
            return "nothing"
        if self._left() < self.budget / 2:
            return "waiting"  # triage of up to 15 posts needs at least half a step: the next step does it
        after = pending.get("after")
        output = pending.get("output")
        state = self._watch_state()
        profile_id, profile_url, slug = int(ctx["profile_id"]), str(ctx["profile_url"]), str(ctx["slug"])
        # Durations only: watch_job._WatchRun measures them on time.monotonic() itself (its contract), so ``started``
        # must be on that clock. Every time LIMIT of this unit is read on the injected clock (``self._left()``) and
        # every stored instant is ``self.now``.
        started = time.monotonic()
        result = None
        if isinstance(output, dict):
            result = adapt.pass_result(output, keyword=f"watch:{slug}", usage=pending.get("usage"),
                                       runner_reported=bool(pending.get("runner_reported")))
        if after == "budget":
            from sales0.scraper.types import KeywordScrapeResult

            base = result or KeywordScrapeResult(keyword=f"watch:{slug}", posts=[], scrolls=0, parse_errors=0,
                                                 drift_warning=False)
            result = replace(base, stop_reason="page_budget")
        self.db.flush()
        if after in (None, "budget"):
            assert result is not None
            state.consecutive_errors = 0
            state.ingest_profile_result(row, profile_id, profile_url, slug, result, started)
        else:
            if result is not None and result.posts:
                state.ingest_profile_result(row, profile_id, profile_url, slug, result, started, final=False)
            row = self.db.get(ScrapeRunKeyword, row.id) or row
            if after == "stop":
                state.stop_profile(row, profile_id, started)
                self._set_outcome("safety_stop", kind=pending.get("kind") or "rate_limited",
                                  url=clip(str(pending.get("url") or profile_url), 2000), row_id=row.id)
            elif after == "cancel":
                self._set_outcome("cancelled")
            elif after == "lost":
                state.fail_profile(row, profile_id, str(pending.get("message") or LOST_TEXT), started, breaker=False)
            else:  # fail: a page error, counted by the breaker
                if state.fail_profile(row, profile_id, str(pending.get("message") or "Page error"), started):
                    self._set_outcome("safety_stop", kind="rate_limited", url=clip(profile_url, 2000))
        st = self.st
        st.consecutive_errors = int(state.consecutive_errors)
        if state.fatal_llm is not None:
            self._set_outcome("finished", fatal_llm=clip(state.fatal_llm, 500))
        st.pending, st.row_id, st.merger = None, None, None
        if st.outcome:
            st.phase = "complete"
            return "ingested"
        if self.run.cancel_requested:
            self._set_outcome("cancelled")
            st.phase = "complete"
            return "ingested"
        s = self.settings
        seconds = self.rng.uniform(s.watch_profile_pause_min_s, s.watch_profile_pause_max_s)
        st.not_before = self.now + timedelta(seconds=seconds)
        st.phase = "submit"
        if self._next_pending_row() is not None:
            self.step_text = f"Pausing {round(seconds)}s before next profile"
        return "ingested"

    # -------------------------------------------------------------- complete
    def _complete(self) -> str:
        st = self.st
        if st.job_id:  # a job still in flight: a Stop cancels it once, then it is followed to its end
            if self.run.cancel_requested and not st.cancel_sent:
                st.phase = "poll"
                return self._poll()
            st.phase = "poll"
            return "waiting"
        outcome = dict(st.outcome or {"outcome": "finished"})
        page_loads = int(st.page_loads or 0)
        st.phase = "done"
        st.lease_until = None
        self.db.flush()
        if self.watch:
            self._complete_watch(outcome)
        else:
            req = p.CompleteRequest(
                outcome=outcome.get("outcome", "finished"), kind=outcome.get("kind"), url=outcome.get("url"),
                cap_kind=outcome.get("cap_kind"), error=outcome.get("error"), row_id=outcome.get("row_id"),
                page_loads=page_loads,
            )
            hosted_runs.complete(self.db, self.run_id, req, llm=self.llm, now=self.now)
        run = self.db.get(ScrapeRun, self.run_id)
        log.info("scraper0_run_completed", run_id=self.run_id, outcome=outcome.get("outcome"),
                 status=getattr(run, "status", None), page_loads=page_loads)
        return "completed"

    def _complete_watch(self, outcome: dict) -> None:
        from sales0.jobs import watch_job

        run = self.run
        run.page_loads = max(int(run.page_loads or 0), int(self.st.page_loads or 0))
        rows = self._rows()
        kind = outcome.get("outcome")
        if kind == "cancelled":
            hosted_runs.end_run_plain(self.db, run, rows, "aborted", "Stopped by an admin.")
            return
        state = self._watch_state()
        state.fatal_llm = outcome.get("fatal_llm")
        kwargs: dict[str, Any] = {}
        if kind == "safety_stop":
            kwargs.update(abort_kind=outcome.get("kind") or "rate_limited", abort_url=outcome.get("url"))
        elif kind == "session_missing":
            kwargs.update(session_missing=True)
        elif kind == "open_failed":
            message = clip(outcome.get("error") or "scraper0 could not be reached", 500)
            kwargs.update(open_error=message, open_skip=message)
        elif kind == "cap_hit":
            state.cap_kind = outcome.get("cap_kind") or "post"
            kwargs.update(cap_hit=True)
        watch_job.finalise_watch(self.db, state, rows, run.linkedin_account_id, self.settings, **kwargs)


__all__ = ["WORKER_NAME", "AdvanceReport", "StepResult", "advance_due", "advance_run"]
