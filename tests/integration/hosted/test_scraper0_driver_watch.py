"""Hosted scraper0 step driver, prospect-watch runs (SMA-187 Phase 4).

Hosted mode gains prospect watch for scraper0 accounts: ``tracked_profiles.start_watch_run`` only queues the run and
the step driver claims it and reads one ``recent_activity`` per due profile. The same fake answers through the LOCAL
path (``watch_job.execute`` with a ``Scraper0Searcher``) publish the same hits and store the same counters.
"""

# ruff: noqa: F811  (the ``rig`` / ``fake_scraper0`` fixtures are imported from the discovery driver tests)

from __future__ import annotations

import logging

import pytest
from sqlalchemy import select

from sales0.db.engine import session_scope
from sales0.db.models import LinkedInAccount, LinkedinProfile, ScrapeRun, ScrapeRunKeyword, WatchRun
from sales0.errors import DomainError
from sales0.services import events, linkedin_accounts, tracked_profiles
from tests.integration.watch.helpers import add_profile
from tests.integration.hosted.test_scraper0_driver_discovery import (  # noqa: F401
    EMAIL,
    Rig,
    assert_steps_within_budget,
    assert_wire_hygiene,
    fake_scraper0,
    rig,
    run_info,
)

SLUG_A, SLUG_B = "in/meera-iyer-1", "in/meera-iyer-2"


def start_watch() -> int:
    with session_scope() as db:
        return tracked_profiles.start_watch_run(db).id


def watch_counters(run_id: int) -> dict:
    with session_scope() as db:
        r = db.get(ScrapeRun, run_id)
        assert r is not None
        rows = {
            k.keyword_text: (k.status, k.posts_seen, k.posts_new, k.posts_relevant)
            for k in db.scalars(select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == run_id))
        }
        profiles = {
            p.slug: (p.watch_checks, p.watch_hits, p.watch_last_status)
            for p in db.scalars(select(LinkedinProfile).where(LinkedinProfile.slug.in_((SLUG_A, SLUG_B))))
        }
        return {
            "status": r.status, "abort_reason": r.abort_reason, "seen": r.posts_seen, "new": r.posts_new,
            "relevant": r.posts_relevant, "done": r.keywords_done, "loads": r.page_loads, "rows": rows,
            "hits": db.get(WatchRun, run_id).hits, "profiles": profiles,
        }


def script_two_profiles(rig: Rig) -> None:
    f = rig.fake
    # profile A: its own post 1 (genuine) and a repost by someone else (not the profile's: skipped)
    other = f.post(9, author_profile_url="https://www.linkedin.com/in/someone-else")
    f.queue_job("recent_activity", f.running(), f.succeeded(f.feed(posts=[f.post(1), other])))
    # profile B: its own post 2 (genuine)
    f.queue_job("recent_activity", f.succeeded(f.feed(posts=[f.post(2)])))


EXPECTED = {
    "status": "succeeded", "abort_reason": None, "seen": 2, "new": 2, "relevant": 2, "done": 2, "loads": 2,
    "rows": {f"watch:{SLUG_A}": ("done", 1, 1, 1), f"watch:{SLUG_B}": ("done", 1, 1, 1)},
    "hits": 2,
    "profiles": {SLUG_A: (1, 1, "ok"), SLUG_B: (1, 1, "ok")},
}


@pytest.mark.parametrize("path", ["hosted", "local"])
def test_a_watch_run_through_steps_publishes_the_same_hits_as_the_local_watch(
    rig: Rig, path: str, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]  # noqa: F811
) -> None:
    caplog.set_level(logging.DEBUG)
    add_profile(SLUG_A)
    add_profile(SLUG_B)
    script_two_profiles(rig)
    hits: list[events.TrackedProfileHit] = []
    events.subscribe(events.TrackedProfileHit, lambda _db, event: hits.append(event))
    if path == "hosted":
        run_id = start_watch()
        assert run_info(run_id)["step"] == "Queued — reading through scraper0"
        assert rig.drive(run_id) == "succeeded"
        assert_steps_within_budget(rig)
        assert run_info(run_id)["worker"] == "scraper0"
        assert (run_info(run_id)["step"] or "").startswith("Watch finished")
    else:
        from sales0.jobs import watch_job
        from sales0.scraper.scraper0_backend import Scraper0Searcher
        from sales0.scraper.scraper0_client import Scraper0Target

        with session_scope() as db:
            run_id = _queue_watch_row(db)
            aid = linkedin_accounts.default_account_id(db)

        def factory(settings):  # noqa: ANN001, ANN202
            return Scraper0Searcher(settings, Scraper0Target(account_id=aid, run_as=EMAIL), client=rig.fake.client(),
                                    sleep=lambda _s: None)

        watch_job.execute(run_id, llm=rig.llm, searcher_factory=factory, sleep=lambda _s: None)

    assert watch_counters(run_id) == EXPECTED
    assert len(hits) == 2
    assert rig.fake.submitted_actions == ["recent_activity", "recent_activity"]
    inputs = [r.json["input"] for r in rig.fake.submits]
    assert [i["profile"] for i in inputs] == [SLUG_A, SLUG_B]
    assert all(1 <= i["max_posts"] <= 15 for i in inputs)
    assert rig.fake.cancels == []
    assert_wire_hygiene(rig.fake, caplog, capsys)


def _queue_watch_row(db) -> int:  # noqa: ANN001
    """A queued watch run row, as ``start_watch_run`` writes it (the local path then runs it synchronously)."""
    from sales0.clock import utcnow

    run = ScrapeRun(trigger="manual", mode="live", status="queued", started_at=utcnow(),
                    linkedin_account_id=linkedin_accounts.default_account_id(db))
    db.add(run)
    db.flush()
    db.add(WatchRun(run_id=run.id, origin="manual"))
    db.flush()
    return run.id


def test_a_hosted_browser_account_watch_stays_refused(rig: Rig) -> None:
    add_profile(SLUG_A)
    with session_scope() as db:
        db.get(LinkedInAccount, linkedin_accounts.default_account_id(db)).read_backend = "browser"
        db.flush()
        with pytest.raises(DomainError) as exc:
            tracked_profiles.start_watch_run(db)
    assert exc.value.code == "hosted_mode"


def test_a_watch_safety_stop_ingests_the_partial_then_stops_the_profile(rig: Rig) -> None:
    add_profile(SLUG_A)
    add_profile(SLUG_B)
    f = rig.fake
    f.queue_job("recent_activity", f.failed("site_checkpoint", partial=f.feed(posts=[f.post(1)]),
                                            safety={"kind": "checkpoint", "url": "https://www.linkedin.com/checkpoint/x"}))
    run_id = start_watch()
    assert rig.drive(run_id) == "aborted"
    c = watch_counters(run_id)
    assert c["abort_reason"] == "checkpoint"
    assert (c["new"], c["relevant"], c["hits"]) == (1, 1, 1)
    assert c["rows"][f"watch:{SLUG_A}"][0] == "error"
    assert c["rows"][f"watch:{SLUG_B}"][0] == "skipped"
    assert c["profiles"][SLUG_A] == (0, 1, "stopped")  # a stop is not a check; the partial's hit counts
    assert f.submitted_actions == ["recent_activity"]


def test_a_profile_page_error_and_a_lost_runner_end_that_profile_and_the_watch_goes_on(rig: Rig) -> None:
    add_profile(SLUG_A)
    add_profile(SLUG_B)
    f = rig.fake
    f.queue_job("recent_activity", f.failed("runner_lost", result_null=True))
    f.queue_job("recent_activity", f.failed("site_http_error", message="HTTP 502"))
    run_id = start_watch()
    assert rig.drive(run_id) == "succeeded"
    with session_scope() as db:
        rows = {r.keyword_text: r for r in db.scalars(select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == run_id))}
        assert rows[f"watch:{SLUG_A}"].status == "error"
        assert "stopped answering" in rows[f"watch:{SLUG_A}"].error_message
        assert rows[f"watch:{SLUG_B}"].error_message == "Page error: HTTP 502"


def test_a_profile_page_error_that_already_says_page_error_is_not_doubled(rig: Rig) -> None:
    add_profile(SLUG_A)
    f = rig.fake
    f.queue_job("recent_activity", f.failed("site_http_error", message="page error: Page error: HTTP 502"))
    run_id = start_watch()
    rig.drive(run_id)
    with session_scope() as db:
        row = db.scalar(select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == run_id))
        assert row is not None and row.error_message == "Page error: HTTP 502"


def test_an_untracked_profile_is_skipped_without_a_call(rig: Rig) -> None:
    a = add_profile(SLUG_A)
    add_profile(SLUG_B)
    f = rig.fake
    f.queue_job("recent_activity", f.succeeded(f.feed(posts=[f.post(2)])))
    run_id = start_watch()
    rig.advance(budget_s=2)  # claimed (both profiles planned) + the runner pre-flight; no profile begun yet
    with session_scope() as db:
        db.get(LinkedinProfile, a).tracked = False
    assert rig.drive(run_id) == "succeeded"
    assert [r.json["input"]["profile"] for r in f.submits] == [SLUG_B]
    assert watch_counters(run_id)["rows"][f"watch:{SLUG_A}"][0] == "skipped"


def test_nothing_due_ends_the_claimed_watch_at_once(rig: Rig) -> None:
    add_profile(SLUG_A, checked_days_ago=0)  # just checked: not due
    with session_scope() as db:
        with pytest.raises(DomainError) as exc:
            tracked_profiles.start_watch_run(db)
    assert exc.value.code == "nothing_due"
    assert rig.fake.requests == []
