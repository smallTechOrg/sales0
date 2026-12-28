"""Hosted scraper0 step driver: time limits, one call per account, crash safety (SMA-187 Phase 4, slice D audit).

architecture.md -> "Hosted step driver": ONE clock gives each advance its deadline and every scraper0 request of a
step (find_runner, submit, job, cancel) and of a company-page task carries it; the lease outlives the step budget; a run
claim waits while a scraper0 company-page task of the same account is in flight; an upload batch stays in the saved
state until ``upload_posts`` has applied it; a submit is marked (committed) before it leaves, so a crash after the send
is seen and the same call is sent again with the same Idempotency-Key. All against the in-memory fake scraper0 and a fake monotonic clock.
"""

# ruff: noqa: F811  (the ``rig`` / ``fake_scraper0`` fixtures are imported from the discovery driver tests)

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select

from sales0.clock import ensure_utc, utcnow
from sales0.db.engine import get_sessionmaker, session_scope
from sales0.db.models import ScrapeRun, ScrapeRunKeyword, Scraper0RunState, SeenPost, WorkerTask
from sales0.scraper.scraper0_client import Scraper0Client
from sales0.services import linkedin_accounts, scraper0_driver, hosted_runs
from tests.integration.hosted.test_scraper0_driver_discovery import (  # noqa: F401
    Rig,
    counters,
    fake_scraper0,
    queue_run,
    rig,
    run_info,
    run_status,
    seed_keywords,
)

BUDGET = 20.0  # SALES0_SCRAPER0_STEP_BUDGET_S default


def state(run_id: int) -> Scraper0RunState:
    with session_scope() as db:
        st = db.get(Scraper0RunState, run_id)
        assert st is not None
        db.expunge(st)
        return st


def to_inflight(rig: Rig, *texts: str) -> tuple[int, str]:
    seed_keywords(*(texts or ("hiring ai trainer", "ai workshop")))
    f = rig.fake
    job = f.queue_job("search_posts", f.running())
    run_id = queue_run()
    rig.advance()
    st = state(run_id)
    assert (st.phase, st.job_id) == ("poll", job)
    return run_id, job


def spy_calls(monkeypatch: pytest.MonkeyPatch, rig: Rig) -> list[tuple[str, float | None, bool, float]]:
    """Record (method, deadline, client on the driver's clock, clock at the call) of every Scraper0Client call."""
    calls: list[tuple[str, float | None, bool, float]] = []
    for name in ("find_runner", "submit", "job", "cancel"):
        original = getattr(Scraper0Client, name)

        def wrapper(self, *a, _name=name, _orig=original, **kw):  # noqa: ANN001, ANN002, ANN003, ANN202
            calls.append((_name, kw.get("deadline"), self.clock is rig.mono, rig.mono()))
            return _orig(self, *a, **kw)

        monkeypatch.setattr(Scraper0Client, name, wrapper)
    return calls


# ---------------------------------------------------------------------- B1: a time limit on every call, one clock
def test_every_scraper0_call_carries_the_step_deadline_on_the_drivers_clock_including_the_stop_cancel(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = spy_calls(monkeypatch, rig)
    run_id, job = to_inflight(rig)
    f = rig.fake
    f.on_cancel(job, f.cancelled(partial=f.feed(posts=[f.post(7)])))
    with session_scope() as db:
        hosted_runs.cancel_run(db, run_id)
    assert rig.drive(run_id) == "aborted"
    assert {c[0] for c in calls} == {"find_runner", "submit", "job", "cancel"}
    for name, deadline, same_clock, at in calls:
        assert deadline is not None, name
        assert same_clock, name  # the client the driver built runs on the driver's clock
        assert scraper0_driver.MIN_CALL_S <= deadline - at <= BUDGET, name
    assert f.cancels == [job]


def test_a_step_with_less_than_a_calls_time_left_makes_no_request(rig: Rig) -> None:
    run_id, job = to_inflight(rig)
    rig.now += timedelta(seconds=10)
    before = len(rig.fake.requests)
    with session_scope() as db:
        result = scraper0_driver.advance_run(db, run_id, deadline=rig.mono() + 2, now=rig.now, clock=rig.mono)
    assert result.did == "waiting"
    assert len(rig.fake.requests) == before
    assert state(run_id).job_id == job and state(run_id).lease_until is None
    with session_scope() as db:
        result = scraper0_driver.advance_run(db, run_id, deadline=rig.mono() + BUDGET, now=rig.now, clock=rig.mono)
    assert result.did == "polled"


def test_the_clients_retries_stop_at_the_step_deadline_read_on_the_drivers_clock(rig: Rig) -> None:
    run_id, job = to_inflight(rig)
    rig.now += timedelta(seconds=10)
    rig.mono.latency = 6.0  # every request costs 6 s on the driver's clock
    rig.fake.fail_next(*([httpx.ConnectError] * 10))
    before = len(rig.fake.requests)
    with session_scope() as db:
        result = scraper0_driver.advance_run(db, run_id, deadline=rig.mono() + 5, now=rig.now, clock=rig.mono)
    # one attempt: after it the deadline has passed, so no retry (on a separate clock the client would retry 3 times)
    assert len(rig.fake.requests) - before == 1
    assert result.did == "waiting"
    st = state(run_id)
    assert st.job_id == job and st.phase == "poll"  # an unanswered poll keeps the job: it may still finish
    assert run_status(run_id) == "running"


def test_a_passed_client_on_its_own_clock_gets_the_deadline_translated(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = spy_calls(monkeypatch, rig)
    run_id, _ = to_inflight(rig)
    rig.now += timedelta(seconds=10)

    class Other:
        t = 50.0

        def __call__(self) -> float:
            return self.t

    other = Other()
    client = rig.fake.client(clock=other)
    calls.clear()
    with session_scope() as db:
        scraper0_driver.advance_run(db, run_id, deadline=rig.mono() + 12, now=rig.now, clock=rig.mono, client=client)
    assert [c[0] for c in calls] == ["job"]
    assert calls[0][1] == pytest.approx(50.0 + 12)  # 12 s left, expressed on the client's clock


def test_a_poll_scraper0_never_answers_is_retried_and_the_run_goes_on(rig: Rig) -> None:
    run_id, job = to_inflight(rig, "hiring ai trainer")
    f = rig.fake
    f.fail_next(502, 502, 502, 502)  # the first poll and its 3 retries
    rig.now += timedelta(seconds=10)
    assert [s.did for s in rig.advance().steps] == ["waiting"]
    assert state(run_id).job_id == job
    f.job(job, f.succeeded(f.feed(posts=[f.post(1)])))
    assert rig.drive(run_id) == "succeeded"
    assert counters(run_id)["new"] == 1


def test_three_unanswered_polls_in_a_row_end_the_run_scraper0_did_not_answer(rig: Rig) -> None:
    run_id, job = to_inflight(rig, "hiring ai trainer", "ai workshop")
    f = rig.fake
    for poll in (1, 2):
        f.fail_next(httpx.ConnectError, 502, 503, httpx.ReadTimeout)  # one poll: the request and its 3 retries
        rig.now += timedelta(seconds=31)
        assert [s.did for s in rig.advance().steps] == ["waiting"]
        st = state(run_id)
        assert (st.job_id, st.unreachable_polls) == (job, poll)  # the job is kept: it may still finish
        assert run_status(run_id) == "running"
    f.fail_next(502, 502, 502, 502)  # a code-less HTTP answer counts as unanswered too
    rig.now += timedelta(seconds=31)
    rig.advance()
    st = state(run_id)
    assert st.job_id is None and st.unreachable_polls == 0
    assert rig.drive(run_id) == "failed"
    info = run_info(run_id)
    assert info["msg"].startswith("scraper0 at 127.0.0.1:5999 did not answer"), info["msg"]
    assert f.submitted_actions == ["search_posts"]  # the second keyword was never sent: the run ended at run level
    assert f.cancels == []  # never a cancel of its own accord


def test_an_answered_poll_resets_the_unanswered_count(rig: Rig) -> None:
    run_id, job = to_inflight(rig, "hiring ai trainer")
    f = rig.fake
    for _ in range(2):
        f.fail_next(502, 502, 502, 502)
        rig.now += timedelta(seconds=31)
        rig.advance()
    assert state(run_id).unreachable_polls == 2
    rig.now += timedelta(seconds=31)
    rig.advance()  # scraper0 answers "running"
    assert (state(run_id).job_id, state(run_id).unreachable_polls) == (job, 0)
    for _ in range(2):
        f.fail_next(502, 502, 502, 502)
        rig.now += timedelta(seconds=31)
        rig.advance()
    assert state(run_id).unreachable_polls == 2 and run_status(run_id) == "running"
    f.job(job, f.succeeded(f.feed(posts=[f.post(1)])))
    assert rig.drive(run_id) == "succeeded"


def test_a_page_error_that_already_says_page_error_is_not_doubled(rig: Rig) -> None:
    seed_keywords("hiring ai trainer")
    f = rig.fake
    f.queue_job("search_posts", f.failed("site_http_error", message="Page error: HTTP 500 on search"))
    run_id = queue_run()
    rig.drive(run_id)
    with session_scope() as db:
        msg = db.scalar(select(ScrapeRunKeyword.error_message).where(ScrapeRunKeyword.run_id == run_id))
    assert msg == "Page error: HTTP 500 on search"


def test_the_lease_outlives_the_step_budget(rig: Rig) -> None:
    run_id, job = to_inflight(rig)
    seen: list[float] = []
    tick = rig.mono.tick

    def hook(request: httpx.Request) -> None:
        tick(request)
        with session_scope() as db:
            until = db.scalar(select(Scraper0RunState.lease_until).where(Scraper0RunState.run_id == run_id))
            seen.append((ensure_utc(until) - rig.now).total_seconds())

    rig.fake.on_request = hook
    rig.now += timedelta(seconds=10)
    rig.advance()
    assert seen and seen[0] == BUDGET + scraper0_driver.LEASE_SLACK_S
    seen.clear()
    rig.now += timedelta(seconds=10)
    rig.advance(budget_s=40)
    assert seen and seen[0] == 40 + scraper0_driver.LEASE_SLACK_S


# ---------------------------------------------------------------------- B2: company-page tasks get the deadline
def test_company_page_tasks_get_the_advance_deadline_and_the_loop_stops_at_it(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    from sales0.services.research import linkedin_page

    got: list[tuple[int, float | None, bool]] = []

    def step(db, task_id, *, now=None, client=None, deadline=None):  # noqa: ANN001, ANN202
        got.append((task_id, deadline, client is not None and client.clock is rig.mono))
        rig.mono.t += 8  # each task step takes 8 s
        return "polled"

    monkeypatch.setattr(linkedin_page, "pending_scraper0_tasks", lambda db: [101, 102, 103, 104, 105])
    monkeypatch.setattr(linkedin_page, "advance_scraper0_task", step)
    start = rig.mono()
    report = rig.advance()
    # 20 s left -> 12 -> 4 (>= MIN_CALL_S) -> -4: three task steps, then the loop stops
    assert [g[0] for g in got] == [101, 102, 103]
    assert all(g[1] == start + BUDGET and g[2] for g in got)
    assert report.task_ids == [101, 102, 103]


# ---------------------------------------------------------------------- B3: one scraper0 call per LinkedIn account
def _claimed_task(account_id: int, job_id: str = "job_task0001") -> int:
    with session_scope() as db:
        task = WorkerTask(kind="company_page", status="claimed", target_url="https://www.linkedin.com/company/acme-example/",
                          read_backend="scraper0", linkedin_account_id=account_id, scraper0_job_id=job_id,
                          worker_name="scraper0", claimed_at=utcnow(), created_at=utcnow())
        db.add(task)
        db.flush()
        return task.id


def _end_task(task_id: int) -> None:
    with session_scope() as db:
        task = db.get(WorkerTask, task_id)
        assert task is not None
        task.status, task.finished_at = "done", utcnow()


def test_a_run_claim_waits_while_a_company_page_task_of_the_same_account_is_in_flight(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sales0.services.research import linkedin_page

    monkeypatch.setattr(linkedin_page, "pending_scraper0_tasks", lambda db: [])  # the task is not stepped here
    seed_keywords("hiring ai trainer")
    with session_scope() as db:
        account = linkedin_accounts.default_account_id(db)
    task_id = _claimed_task(account)
    run_id = queue_run()
    report = rig.advance()
    assert [s.did for s in report.steps] == ["waiting"]
    assert run_status(run_id) == "queued"
    assert rig.fake.requests == []  # not even the runner pre-flight
    # the claim itself refuses too (the conditional UPDATE), for a caller that skipped the check
    with session_scope() as db:
        assert hosted_runs.claim_run(db, run_id, worker_name="scraper0", now=rig.now) is None
    assert run_status(run_id) == "queued"
    _end_task(task_id)
    assert [s.did for s in rig.advance().steps][0] == "claimed"


def test_a_company_page_task_of_another_account_does_not_hold_the_run(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    from sales0.services.research import linkedin_page

    monkeypatch.setattr(linkedin_page, "pending_scraper0_tasks", lambda db: [])
    seed_keywords("hiring ai trainer")
    with session_scope() as db:
        other = linkedin_accounts.add_account(db, "Second account").id
    _claimed_task(other)
    run_id = queue_run()
    rig.fake.queue_job("search_posts", rig.fake.running())
    assert [s.did for s in rig.advance().steps][0] == "claimed"
    assert run_status(run_id) == "running"


def _slot_task(account_id: int, lease_until) -> int:  # noqa: ANN001
    """A queued scraper0 company-page task holding the account's submit slot (its submit step is in flight)."""
    from sales0.services.research import linkedin_page

    with session_scope() as db:
        task = WorkerTask(kind="company_page", status="queued", target_url="https://www.linkedin.com/company/acme-example/",
                          read_backend="scraper0", linkedin_account_id=account_id, worker_name=linkedin_page.SUBMITTING,
                          scraper0_next_poll_at=lease_until, created_at=utcnow())
        db.add(task)
        db.flush()
        return task.id


def test_a_run_claim_waits_while_a_company_page_submit_holds_the_accounts_slot(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sales0.services.research import linkedin_page

    monkeypatch.setattr(linkedin_page, "pending_scraper0_tasks", lambda db: [])  # the task is not stepped here
    seed_keywords("hiring ai trainer")
    with session_scope() as db:
        account = linkedin_accounts.default_account_id(db)
    _slot_task(account, rig.now + timedelta(seconds=30))  # the slot's step lease is live
    run_id = queue_run()
    assert [s.did for s in rig.advance().steps] == ["waiting"]
    assert run_status(run_id) == "queued"
    assert rig.fake.requests == []
    with session_scope() as db:  # the conditional UPDATE refuses it too (same clause, claim_run's ``now``)
        assert hosted_runs.scraper0_task_in_flight(db, account, rig.now)
        assert hosted_runs.claim_run(db, run_id, worker_name="scraper0", now=rig.now) is None
    assert run_status(run_id) == "queued"


def test_a_run_claim_goes_ahead_once_the_slot_holders_lease_has_ended(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    from sales0.services.research import linkedin_page

    monkeypatch.setattr(linkedin_page, "pending_scraper0_tasks", lambda db: [])
    seed_keywords("hiring ai trainer")
    with session_scope() as db:
        account = linkedin_accounts.default_account_id(db)
    _slot_task(account, rig.now + timedelta(seconds=30))  # a step died holding the slot
    run_id = queue_run()
    rig.fake.queue_job("search_posts", rig.fake.running())
    rig.now += timedelta(seconds=31)  # its lease is over: the slot is free
    with session_scope() as db:
        assert not hosted_runs.scraper0_task_in_flight(db, account, rig.now)
    assert [s.did for s in rig.advance().steps][0] == "claimed"
    assert run_status(run_id) == "running"


def test_a_run_queued_while_a_company_page_submit_is_on_the_wire_stays_queued(rig: Rig) -> None:
    """Interleaving: the company-page task's submit step holds the slot; an advance in another request meanwhile
    (a new run queued) must not claim the run of the same account."""
    from sales0.services.research import linkedin_page

    seed_keywords("hiring ai trainer")
    f = rig.fake
    f.queue_job("company_page_text", f.running())
    with session_scope() as db:
        account = linkedin_accounts.default_account_id(db)
        task = WorkerTask(kind="company_page", status="queued", target_url="https://www.linkedin.com/company/acme-example/",
                          read_backend="scraper0", linkedin_account_id=account, created_at=utcnow())
        db.add(task)
        db.flush()
        task_id = task.id
    nested: list[list[str]] = []
    queued: list[int] = []
    tick = rig.mono.tick

    def hook(request: httpx.Request) -> None:
        tick(request)
        if request.method == "POST" and "/v2/" in request.url.path and not nested:
            queued.append(queue_run())
            with session_scope() as other:
                report = scraper0_driver.advance_due(other, now=rig.now, llm=rig.llm, clock=rig.mono,
                                                     resolver=rig.resolver)
            nested.append([s.did for s in report.steps])

    f.on_request = hook
    report = rig.advance()
    f.on_request = tick
    assert [s.did for s in report.steps] == ["submitted"]
    assert report.task_ids == [task_id]
    assert nested and nested[0][0] == "waiting"  # the run claim waited; the leased task step was skipped
    assert run_status(queued[0]) == "queued"
    assert f.submitted_actions == ["company_page_text"]  # no search_posts submit, not even a runner pre-flight for it
    with session_scope() as db:
        assert linkedin_page.scraper0_call_in_flight(db, account, rig.now)  # the task is claimed now


# ---------------------------------------------------------------------- B4: an upload batch survives a crash
def test_a_crash_inside_upload_keeps_the_batch_in_the_saved_state_and_no_post_is_lost(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sales0.jobs import discovery_job

    seed_keywords("hiring ai trainer")
    f = rig.fake
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[f.post(n) for n in range(1, 7)])))
    original = discovery_job._Run.ingest_batch  # noqa: SLF001
    crashed: list[bool] = []

    def crash_once(self, *a, **kw):  # noqa: ANN001, ANN002, ANN003, ANN202
        out = original(self, *a, **kw)
        if not crashed:
            crashed.append(True)
            self.db.commit()  # what ingest_batch's own every-10-posts commit does mid-batch
            raise RuntimeError("synthetic crash after the batch was partly committed")
        return out

    monkeypatch.setattr(discovery_job._Run, "ingest_batch", crash_once)  # noqa: SLF001
    run_id = queue_run()
    for _ in range(10):
        report = rig.advance()
        if "error" in [s.did for s in report.steps]:
            break
        rig.now += timedelta(seconds=31)
    assert crashed
    st = state(run_id)
    assert st.phase == "upload"
    assert len(st.pending or []) == 6  # the batch is still there: upload_posts never acknowledged it
    with session_scope() as db:
        assert db.scalar(select(ScrapeRunKeyword.upload_seq).where(ScrapeRunKeyword.run_id == run_id)) == 0
    assert rig.drive(run_id) == "succeeded"
    with session_scope() as db:
        assert db.scalar(select(func.count(SeenPost.id))) == 6  # every post registered
        assert db.scalar(select(ScrapeRunKeyword.upload_seq).where(ScrapeRunKeyword.run_id == run_id)) == 2  # batch + final


def test_a_batch_leaves_the_saved_state_only_with_its_acknowledgement(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SALES0_SCRAPER0_UPLOAD_BATCH", "2")
    from sales0.config import reset_settings

    reset_settings()
    seed_keywords("hiring ai trainer")
    f = rig.fake
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[f.post(n) for n in range(1, 6)])))
    run_id = queue_run()
    seen: list[tuple[int, int]] = []
    original = hosted_runs.upload_posts

    def watch(db, run, row, req, **kw):  # noqa: ANN001, ANN003, ANN202
        before = len(state(run).pending or [])
        ack = original(db, run, row, req, **kw)
        with session_scope() as other:  # what another instance sees right after the commit
            st = other.get(Scraper0RunState, run)
            seq = other.scalar(select(ScrapeRunKeyword.upload_seq).where(ScrapeRunKeyword.id == row))
            seen.append((before - len(st.pending or []), seq))
        return ack

    monkeypatch.setattr(hosted_runs, "upload_posts", watch)
    assert rig.drive(run_id) == "succeeded"
    # 5 posts in batches of 2: each commit drops exactly the applied batch together with its seq; then the final
    assert seen == [(2, 1), (2, 2), (1, 3), (0, 4)]


# ---------------------------------------------------------------------- a submit is marked before it leaves
def test_the_submit_mark_is_committed_before_the_request_leaves(rig: Rig) -> None:
    seed_keywords("hiring ai trainer")
    f = rig.fake
    f.queue_job("search_posts", f.running())
    run_id = queue_run()
    marks: list[tuple] = []
    tick = rig.mono.tick

    def hook(request: httpx.Request) -> None:
        tick(request)
        if request.method == "POST" and "/v2/" in request.url.path:
            with session_scope() as db:
                st = db.get(Scraper0RunState, run_id)
                marks.append((st.job_submitted_at is not None, st.job_id, st.job_action))

    f.on_request = hook
    rig.advance()
    assert marks == [(True, None, "search_posts")]
    st = state(run_id)
    assert st.job_id is not None and st.phase == "poll"


def _posts(f) -> list:  # noqa: ANN001
    return [(r.idem_key, r.json) for r in f.submits]


def test_a_submit_whose_answer_was_lost_is_sent_again_and_finds_its_job(rig: Rig) -> None:
    """scraper0 queued the job, then the step died before the answer was kept: the next step sends the same call with
    the same key, gets that job, and the keyword is read once."""
    seed_keywords("hiring ai trainer", "ai workshop")
    f = rig.fake
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[f.post(1)])))
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[f.post(2)])))
    f.lose_answers(RuntimeError)  # not a transport error: the step itself dies
    run_id = queue_run()
    report = rig.advance()
    assert "error" in [s.did for s in report.steps]
    st = state(run_id)
    assert st.job_submitted_at is not None and st.job_id is None  # the mark survived the crash
    assert rig.drive(run_id) == "succeeded"
    (key1, body1), (key2, body2), (key3, body3) = _posts(f)
    assert key1 and (key1, body1) == (key2, body2)  # the same call again
    assert key3 != key1 and body3 != body1  # the next keyword is its own call
    c = counters(run_id)
    assert (c["rows"]["hiring ai trainer"][0], c["rows"]["ai workshop"][0], c["new"]) == ("done", "done", 2)


def test_a_submit_scraper0_does_not_answer_is_asked_for_again_on_the_next_steps(rig: Rig) -> None:
    """The answer stays away for a whole step (all the client's retries): the run goes on, with the same key."""
    seed_keywords("hiring ai trainer")
    f = rig.fake
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[f.post(1)])))
    f.lose_answers(*[httpx.ReadTimeout])
    run_id = queue_run()
    tick = rig.mono.tick
    down: list[bool] = [True]

    def hook(request: httpx.Request) -> None:
        tick(request)
        if request.method == "POST" and down[0] and len(f.submits) > 1:
            raise httpx.ReadTimeout("synthetic: no answer", request=request)

    f.on_request = hook
    rig.advance()
    st = state(run_id)
    assert (st.job_submitted_at is not None, st.job_id, st.unreachable_polls) == (True, None, 1)
    assert run_status(run_id) == "running"
    down[0] = False
    assert rig.drive(run_id) == "succeeded"
    assert len({key for key, _ in _posts(f)}) == 1 and counters(run_id)["new"] == 1
    assert state(run_id).unreachable_polls == 0


def test_three_unanswered_submits_in_a_row_end_the_run(rig: Rig) -> None:
    seed_keywords("hiring ai trainer")
    f = rig.fake
    run_id = queue_run()

    def hook(request: httpx.Request) -> None:
        rig.mono.tick(request)
        if request.method == "POST":
            raise httpx.ReadTimeout("synthetic: no answer", request=request)

    f.on_request = hook
    assert rig.drive(run_id) == "failed"
    assert (run_info(run_id)["msg"] or "").startswith("scraper0 at 127.0.0.1:5999 did not answer")
    assert len({key for key, _ in _posts(f)}) == 1


def test_a_step_that_always_dies_at_the_submit_gives_the_keyword_up_in_the_end(rig: Rig) -> None:
    seed_keywords("hiring ai trainer", "ai workshop")
    f = rig.fake
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[f.post(1)])))
    run_id = queue_run()
    tick = rig.mono.tick

    def hook(request: httpx.Request) -> None:
        tick(request)
        if request.method == "POST" and request.url.path.endswith("/read") and b"hiring ai trainer" in request.content:
            raise RuntimeError("synthetic crash: the request left, its answer is never seen")

    f.on_request = hook
    rig.advance()
    sent = state(run_id).job_submitted_at
    rig.now += timedelta(seconds=40)
    rig.advance()
    assert state(run_id).job_submitted_at == sent and len(f.submits) == 2  # counted from the first send
    rig.now += timedelta(seconds=scraper0_driver.SUBMIT_GIVE_UP_S)
    with session_scope() as db:
        db.get(ScrapeRun, run_id).heartbeat_at = rig.now  # not the stale rule: this test is about the submit
    assert rig.drive(run_id) in ("succeeded", "failed")
    rows = counters(run_id)["rows"]
    assert (rows["hiring ai trainer"][0], rows["ai workshop"][0]) == ("error", "done")
    with session_scope() as db:
        msg = db.scalar(select(ScrapeRunKeyword.error_message).where(ScrapeRunKeyword.keyword_text == "hiring ai trainer"))
    assert msg and "its answer never arrived" in msg


def test_the_retry_after_a_busy_runner_is_a_new_call_and_the_one_after_an_interval_is_not(rig: Rig) -> None:
    """runner_busy ended a job, so the same key would only answer that again; a 429 queued nothing."""
    seed_keywords("hiring ai trainer")
    f = rig.fake
    f.on_submit("search_posts", f.v2_error(429, "runner_rate_limited", limit="interval", retry_after_s=14),
                f.v2_error(503, "runner_busy", job_id="job_busy"))
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[f.post(1)])))
    run_id = queue_run()
    assert rig.drive(run_id) == "succeeded"
    keys = [key for key, _ in _posts(f)]
    assert len(keys) == 3 and keys[0] == keys[1] != keys[2]


def test_two_sessions_one_driver_run_and_the_state_row_is_the_only_memory(rig: Rig) -> None:
    """A new process after a crash mid-submit (fresh session, fresh client) sees the same mark."""
    seed_keywords("hiring ai trainer")
    f = rig.fake
    run_id = queue_run()

    def hook(request: httpx.Request) -> None:
        rig.mono.tick(request)
        if request.method == "POST" and "/v2/" in request.url.path:
            raise RuntimeError("crash")

    f.on_request = hook
    rig.advance()
    f.on_request = rig.mono.tick
    db = get_sessionmaker()()
    try:
        rig.now += timedelta(seconds=31)
        scraper0_driver.advance_due(db, now=rig.now, llm=rig.llm, client=f.client(clock=rig.mono), clock=rig.mono,
                                    resolver=rig.resolver)
    finally:
        db.close()
    assert len(f.submits) == 2 and len({r.idem_key for r in f.submits}) == 1  # the same call, sent again
    with session_scope() as db:
        row = db.scalar(select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == run_id))
        assert row is not None and row.status in ("running", "error")
        run = db.get(ScrapeRun, run_id)
        assert run is not None and run.status in ("running", "succeeded", "failed")
    assert run_info(run_id)["worker"] == "scraper0"
