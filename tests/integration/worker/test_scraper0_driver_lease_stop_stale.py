"""Hosted scraper0 step driver: lease contention, a redeploy mid-call, Stop with a job in flight, and the stale rule.

Every step is leased (a conditional UPDATE on ``scraper0_run_state.lease_until``), so two tabs / instances never step
the same run at once; all state lives in the database, so a new process (new session, new client) continues a run
from its state row. The only ``POST /v1/jobs/{id}/cancel`` sales0 sends is the one of an admin Stop.
"""

# ruff: noqa: F811  (the ``rig`` / ``fake_scraper0`` fixtures are imported from the discovery driver tests)

from __future__ import annotations

import time
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from sales0.db.engine import get_sessionmaker, session_scope
from sales0.db.models import ScrapeRun, ScrapeRunKeyword, Scraper0RunState
from sales0.services import scraper0_driver, worker_service
from tests.integration.worker.test_scraper0_driver_discovery import (  # noqa: F401
    Rig,
    counters,
    fake_scraper0,
    queue_run,
    rig,
    run_info,
    run_status,
    seed_keywords,
)


def state(run_id: int) -> Scraper0RunState:
    with session_scope() as db:
        st = db.get(Scraper0RunState, run_id)
        assert st is not None
        db.expunge(st)
        return st


def to_inflight(rig: Rig) -> tuple[int, str]:
    """A claimed run whose first search_posts job is in flight (submitted, still running)."""
    seed_keywords("hiring ai trainer", "ai workshop")
    f = rig.fake
    job = f.queue_job("search_posts", f.running())
    run_id = queue_run()
    rig.advance()
    st = state(run_id)
    assert (st.phase, st.job_id) == ("poll", job)
    return run_id, job


# ---------------------------------------------------------------------- lease
def test_a_step_on_a_leased_run_is_busy_and_makes_no_request(rig: Rig) -> None:
    run_id, _ = to_inflight(rig)
    before = len(rig.fake.requests)
    rig.now += timedelta(seconds=10)
    with session_scope() as db:
        db.execute(update(Scraper0RunState).where(Scraper0RunState.run_id == run_id)
                   .values(lease_until=rig.now + timedelta(seconds=25)))
    report = rig.advance()
    assert [s.did for s in report.steps] == ["busy"]
    assert len(rig.fake.requests) == before
    # the lease expires: the next step goes ahead
    rig.now += timedelta(seconds=30)
    assert [s.did for s in rig.advance().steps][0] == "polled"


def test_two_instances_stepping_at_once_only_one_gets_the_step(rig: Rig) -> None:
    run_id, _ = to_inflight(rig)
    rig.now += timedelta(seconds=10)
    maker = get_sessionmaker()
    first, second = maker(), maker()
    try:
        # instance 1 holds the lease (mid-step) while instance 2 asks for a step
        assert scraper0_driver._take_lease(first, run_id, rig.now, 30) is True  # noqa: SLF001
        other = scraper0_driver.advance_run(second, run_id, deadline=time.monotonic() + 20, now=rig.now,
                                            client=rig.fake.client())
        assert other.did == "busy"
        scraper0_driver._release_lease(first, run_id)  # noqa: SLF001
    finally:
        first.close()
        second.close()
    assert state(run_id).lease_until is None


def test_claim_run_is_race_safe_the_loser_gets_none(rig: Rig) -> None:
    seed_keywords("hiring ai trainer")
    run_id = queue_run()
    with session_scope() as db:
        won = worker_service.claim_run(db, run_id, worker_name="scraper0", now=rig.now)
        assert won is not None and won.status == "running"
    with session_scope() as db:
        assert worker_service.claim_run(db, run_id, worker_name="scraper0", now=rig.now) is None
        assert db.scalar(select(ScrapeRunKeyword.id).where(ScrapeRunKeyword.run_id == run_id)) is not None
        rows = db.scalars(select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == run_id)).all()
        assert len(rows) == 1  # planned once


# ---------------------------------------------------------------------- redeploy
def test_a_redeploy_mid_call_continues_from_the_state_row_with_the_same_job(rig: Rig) -> None:
    run_id, job = to_inflight(rig)
    f = rig.fake
    f.job(job, f.succeeded(f.feed(posts=[f.post(1)])))
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[f.post(2)])))
    # "a new process": a fresh session and a fresh client for every later step; nothing carried in memory
    for _ in range(60):
        rig.now += timedelta(seconds=31)
        db = get_sessionmaker()()
        try:
            scraper0_driver.advance_due(db, now=rig.now, llm=rig.llm, client=f.client(), clock=rig.mono,
                                        resolver=rig.resolver)
        finally:
            db.close()
        if run_status(run_id) != "running":
            break
    assert run_status(run_id) == "succeeded"
    assert f.polls.count(job) >= 2  # the same job id was followed after the "restart"
    assert f.submitted_actions == ["search_posts", "search_posts"]
    assert counters(run_id)["new"] == 2


# ---------------------------------------------------------------------- Stop
def test_stop_with_a_job_in_flight_sends_exactly_one_cancel_keeps_the_partial_and_ends_stopped(rig: Rig) -> None:
    run_id, job = to_inflight(rig)
    f = rig.fake
    f.on_cancel(job, f.cancelled(partial=f.feed(posts=[f.post(7)])))
    with session_scope() as db:
        assert "Stop requested" in worker_service.cancel_run(db, run_id)
    assert rig.drive(run_id) == "aborted"
    assert f.cancels == [job]  # once, for the run's own job, and no other cancel
    info = run_info(run_id)
    assert info["msg"] == "Stopped by an admin."
    assert info["abort_reason"] is None  # no cool-down
    c = counters(run_id)
    assert c["new"] == 1 and c["relevant"] == 1  # the partial posts were saved and triaged
    assert f.submitted_actions == ["search_posts"]  # no further keyword was searched


def test_stop_between_calls_ends_the_run_without_any_cancel(rig: Rig) -> None:
    seed_keywords("hiring ai trainer", "ai workshop")
    f = rig.fake
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[f.post(1)])))
    run_id = queue_run()
    for _ in range(10):  # until the first keyword is finished and the run waits for its pause
        rig.advance()
        rig.now += timedelta(seconds=2)
        with session_scope() as db:
            done = db.scalar(select(ScrapeRunKeyword.status).where(ScrapeRunKeyword.keyword_text == "hiring ai trainer"))
        if done == "done":
            break
    with session_scope() as db:
        worker_service.cancel_run(db, run_id)
    assert rig.drive(run_id) == "aborted"
    assert f.cancels == []
    assert run_info(run_id)["msg"] == "Stopped by an admin."
    assert counters(run_id)["rows"]["ai workshop"][0] == "skipped"


# ---------------------------------------------------------------------- stale
def test_a_run_nobody_steps_for_the_stale_window_is_ended_lost_without_a_cancel(rig: Rig) -> None:
    run_id, _ = to_inflight(rig)
    from sales0.config import get_settings

    settings = get_settings()
    # the laptop rule (SALES0_WORKER_STALE_S) never applies to a driver-owned run
    assert settings.worker_stale_s < settings.scraper0_stale_s
    with session_scope() as db:
        assert worker_service.reap_stale(db, rig.now + timedelta(seconds=settings.worker_stale_s + 5)) == 0
    assert run_status(run_id) == "running"
    later = rig.now + timedelta(seconds=settings.scraper0_stale_s + 5)
    with session_scope() as db:
        assert worker_service.reap_stale(db, later) == 1
    info = run_info(run_id)
    assert info["status"] == "aborted" and info["msg"] == worker_service.SCRAPER0_LOST_MESSAGE
    assert info["abort_reason"] is None
    with session_scope() as db:
        rows = db.scalars(select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == run_id)).all()
        assert {r.status for r in rows} == {"skipped"}
    # a later step finds nothing to do and never cancels the orphaned job
    rig.now = later + timedelta(seconds=5)
    rig.advance()
    assert rig.fake.cancels == []


def test_a_crashing_step_is_logged_releases_its_lease_and_never_raises(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    run_id, _ = to_inflight(rig)

    def boom(self) -> str:  # noqa: ANN001
        raise RuntimeError("synthetic step failure")

    monkeypatch.setattr(scraper0_driver._Unit, "_poll", boom)  # noqa: SLF001
    rig.now += timedelta(seconds=10)
    report = rig.advance()
    assert [s.did for s in report.steps] == ["error"]
    assert state(run_id).lease_until is None
    with session_scope() as db:
        assert db.get(ScrapeRun, run_id).status == "running"
