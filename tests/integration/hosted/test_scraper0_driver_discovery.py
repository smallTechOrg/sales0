"""Hosted scraper0 step driver, discovery runs (SMA-187 Phase 4; architecture.md -> Hosted step driver).

A hosted discovery run on a scraper0 account is driven ONLY by ``scraper0_driver.advance_due`` steps (no thread, no
tests of ``hosted_runs``) against the in-memory fake scraper0, with a fake clock for ``now`` and a fake monotonic clock that the
fake's requests advance (latency). Dedupe and triage are the production path (FakeLLM behind ``discovery_job._Run``).
The same fake answers read by the LOCAL path (``discovery_job.execute`` with a ``Scraper0Searcher``) store the same
counters. No test touches the network, LinkedIn, ``lnkd.in`` (the resolver is injected) or a real scraper0.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select

from sales0.clock import ensure_utc, utcnow
from sales0.config import get_settings
from sales0.db.engine import session_scope
from sales0.db.models import Enquiry, LinkedInAccount, ScrapeRun, ScrapeRunKeyword, Scraper0RunState, SeenPost
from sales0.services import events, keywords, linkedin_accounts, runs, scraper0_driver
from tests.support.fake_llm import FakeLLMClient, enquiry_text_from_request, triage_answer
from tests.support.fake_scraper0 import SENTINEL_KEY, FakeScraper0, fake_scraper0  # noqa: F401

EMAIL = "asha@acme.example"
PERMALINK = "https://www.linkedin.com/feed/update/urn:li:activity:7300000000000099{n:03d}/"
READ_ACTIONS = {"search_posts", "recent_activity", "company_page_text"}


# ---------------------------------------------------------------------- shared helpers (the other driver tests import them)
class Mono:
    """A fake ``time.monotonic``: every fake scraper0 request costs ``latency`` seconds."""

    def __init__(self, latency: float = 1.5) -> None:
        self.t = 1000.0
        self.latency = latency

    def __call__(self) -> float:
        return self.t

    def tick(self, _request: object = None) -> None:
        self.t += self.latency


@dataclass
class Rig:
    fake: FakeScraper0
    mono: Mono
    llm: FakeLLMClient
    now: datetime = field(default_factory=lambda: utcnow().replace(microsecond=0))
    resolved: list[str] = field(default_factory=list)
    reports: list[scraper0_driver.AdvanceReport] = field(default_factory=list)

    def resolver(self, link: str) -> str:
        self.resolved.append(link)
        code = int(link.rsplit("fAk3", 1)[1])
        return PERMALINK.format(n=code)

    def advance(self, **kwargs) -> scraper0_driver.AdvanceReport:  # noqa: ANN003
        with session_scope() as db:
            report = scraper0_driver.advance_due(
                db, now=self.now, llm=self.llm, clock=self.mono, resolver=self.resolver, **kwargs
            )
        self.reports.append(report)
        return report

    def drive(self, run_id: int, *, max_calls: int = 120, step_s: float = 31) -> str:
        """Call ``advance_due`` (moving the clock on) until the run is no longer active."""
        for _ in range(max_calls):
            self.advance()
            status = run_status(run_id)
            if status not in ("queued", "running"):
                return status
            self.now += timedelta(seconds=step_s)
        raise AssertionError(f"run {run_id} still {run_status(run_id)} after {max_calls} advance calls")


def triage_by_text(req) -> dict:  # noqa: ANN001 - FakeLLM responder
    """Genuine unless the post says it is noise (``(post 3)`` / ``noise``)."""
    text = enquiry_text_from_request(req)
    if "(post 3)" in text or "noise" in text:
        return triage_answer(verdict="discard", priority="low", offering_id=None, company=None)
    return triage_answer()


@pytest.fixture
def rig(hosted_env, db_url: str, fake_scraper0: FakeScraper0, monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:  # noqa: ANN001, F811
    """Hosted mode, a scraper0 default account (``asha@acme.example``), one pass per keyword."""
    monkeypatch.setenv("SALES0_SCRAPE_VARIANTS", "false")
    monkeypatch.setenv("SALES0_SCRAPE_DATE_FILTERS", "past-week")
    from sales0.config import reset_settings

    reset_settings()
    events.reset()
    mono = Mono()
    fake_scraper0.on_request = mono.tick
    fake_scraper0.runners(fake_scraper0.runner(email=EMAIL))
    with session_scope() as db:
        account = linkedin_accounts.ensure_default_account(db)
        linkedin_accounts.set_read_backend(db, account.id, "scraper0", EMAIL)
    yield Rig(fake=fake_scraper0, mono=mono, llm=FakeLLMClient(responder=triage_by_text))
    events.reset()


def seed_keywords(*texts: str) -> None:
    with session_scope() as db:
        for t in texts:
            keywords.add_keyword(db, t)


def queue_run() -> int:
    with session_scope() as db:
        return runs.start_run(db).id


def run_status(run_id: int) -> str:
    with session_scope() as db:
        run = db.get(ScrapeRun, run_id)
        assert run is not None
        return run.status


def counters(run_id: int) -> dict:
    with session_scope() as db:
        r = db.get(ScrapeRun, run_id)
        assert r is not None
        rows = {
            k.keyword_text: (k.status, k.posts_seen, k.posts_new, k.posts_dupe, k.posts_relevant, k.permalinks_found)
            for k in db.scalars(select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == run_id))
        }
        return {
            "status": r.status, "abort_reason": r.abort_reason, "seen": r.posts_seen, "new": r.posts_new,
            "dupe": r.posts_dupe, "relevant": r.posts_relevant, "skipped_ai": r.posts_skipped_ai,
            "links": r.permalinks_found, "planned": r.keywords_planned, "done": r.keywords_done,
            "loads": r.page_loads, "rows": rows,
            "seen_posts": db.scalar(select(func.count(SeenPost.id))),
            "enquiries": db.scalar(select(func.count(Enquiry.id))),
            "post_links": sorted(u for u in db.scalars(select(SeenPost.post_url)) if u and "/feed/update/" in u),
        }


def run_info(run_id: int) -> dict:
    with session_scope() as db:
        r = db.get(ScrapeRun, run_id)
        assert r is not None
        return {"status": r.status, "msg": r.error_message, "step": r.current_step, "worker": r.worker_name,
                "abort_reason": r.abort_reason, "loads": r.page_loads}


def assert_wire_hygiene(fake: FakeScraper0, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]) -> None:
    """Only the three read actions were submitted, every request carried the key, the key was never logged."""
    assert set(fake.submitted_actions) <= READ_ACTIONS
    assert all(r.key_present and r.key_ok for r in fake.requests)
    out = capsys.readouterr()
    assert SENTINEL_KEY not in caplog.text
    assert SENTINEL_KEY not in out.out and SENTINEL_KEY not in out.err


def assert_steps_within_budget(rig: Rig) -> None:
    budget_ms = get_settings().scraper0_step_budget_s * 1000
    assert rig.reports and all(r.elapsed_ms <= budget_ms for r in rig.reports), [r.elapsed_ms for r in rig.reports]


def script_two_keywords(fake: FakeScraper0) -> tuple[str, str]:
    """'hiring ai trainer': posts 1 and 2 (2 has a copied lnkd.in link); 'ai workshop': post 1 again + post 3 (noise,
    also with a short link that must never be resolved)."""
    first = fake.queue_job(
        "search_posts", fake.running(),
        fake.succeeded(fake.feed(posts=[fake.post(1), fake.post(2, short_link=True)])),
    )
    second = fake.queue_job(
        "search_posts", fake.queued(), fake.running(),
        fake.succeeded(fake.feed(posts=[fake.post(1), fake.post(3, short_link=True)])),
    )
    return first, second


EXPECTED = {
    "status": "succeeded", "abort_reason": None, "seen": 4, "new": 3, "dupe": 1, "relevant": 2, "skipped_ai": 1,
    "links": 1, "planned": 2, "done": 2, "loads": 2,
    "rows": {
        "hiring ai trainer": ("done", 2, 2, 0, 2, 1),
        "ai workshop": ("done", 2, 1, 1, 0, 0),
    },
    "seen_posts": 3, "enquiries": 2, "post_links": sorted([
        PERMALINK.format(n=2),
        "https://www.linkedin.com/feed/update/urn:li:activity:7300000000000000001/",
    ]),
}


def run_local(rig: Rig, run_id: int) -> None:
    """The same run through the LOCAL path: discovery_job on the JobRunner's code with a Scraper0Searcher."""
    from sales0.jobs import discovery_job
    from sales0.scraper.scraper0_backend import Scraper0Searcher
    from sales0.scraper.scraper0_client import Scraper0Target

    with session_scope() as db:
        aid = linkedin_accounts.default_account_id(db)

    def factory(settings):  # noqa: ANN001, ANN202
        return Scraper0Searcher(settings, Scraper0Target(account_id=aid, run_as=EMAIL), client=rig.fake.client(),
                                sleep=lambda _s: None, resolver=rig.resolver)

    discovery_job.execute(run_id, llm=rig.llm, searcher_factory=factory, sleep=lambda _s: None)


# ---------------------------------------------------------------------- the happy path, hosted == local
@pytest.mark.parametrize("path", ["hosted", "local"])
def test_a_discovery_run_through_steps_stores_what_the_local_path_stores(
    rig: Rig, path: str, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)
    seed_keywords("hiring ai trainer", "ai workshop")
    first, second = script_two_keywords(rig.fake)
    run_id = queue_run()
    if path == "hosted":
        assert rig.drive(run_id) == "succeeded"
        assert_steps_within_budget(rig)
        info = run_info(run_id)
        assert info["worker"] == "scraper0"
        assert "Run finished" in (info["step"] or "")
        with session_scope() as db:
            assert db.get(Scraper0RunState, run_id).phase == "done"
        dids = [s.did for r in rig.reports for s in r.steps]
        assert dids[0] == "claimed" and dids.count("completed") == 1
    else:
        run_local(rig, run_id)

    assert counters(run_id) == EXPECTED
    # one search_posts call per planned pass (2 keywords x 1 pass), the mapped inputs
    assert rig.fake.submitted_actions == ["search_posts", "search_posts"]
    inputs = [r.json for r in rig.fake.submits]
    assert [i["input"]["keywords"] for i in inputs] == ["hiring ai trainer", "ai workshop"]
    assert all(i["input"]["sort"] == "date_posted" and i["input"]["max_posts"] <= 80 for i in inputs)
    assert all(i["run_as"] == EMAIL and i["timeout_s"] == 0 for i in inputs)
    assert set(rig.fake.polls) == {first, second}
    # only the genuine post's short link was resolved; the noise post's never
    assert rig.resolved == ["https://lnkd.in/p/fAk3002"]
    assert rig.fake.cancels == []
    assert_wire_hygiene(rig.fake, caplog, capsys)


def test_a_second_hosted_run_over_the_same_posts_is_all_already_seen(rig: Rig) -> None:
    seed_keywords("hiring ai trainer", "ai workshop")
    script_two_keywords(rig.fake)
    assert rig.drive(queue_run()) == "succeeded"
    script_two_keywords(rig.fake)
    rig.now += timedelta(minutes=5)
    second = queue_run()
    assert rig.drive(second) == "succeeded"
    c = counters(second)
    assert (c["seen"], c["new"], c["dupe"], c["seen_posts"]) == (4, 0, 4, 3)


def test_passes_of_one_keyword_merge_by_source_ref_and_sum_their_counters(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SALES0_SCRAPE_DATE_FILTERS", "past-week,past-month")
    from sales0.config import reset_settings

    reset_settings()
    seed_keywords("hiring ai trainer")
    f = rig.fake
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[f.post(1), f.post(2)], scrolls=2, expanded=1)))
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[f.post(2), f.post(4)], scrolls=5, expanded=2)))
    run_id = queue_run()
    assert rig.drive(run_id) == "succeeded"
    c = counters(run_id)
    assert c["rows"]["hiring ai trainer"][:3] == ("done", 3, 3)  # post 2 counted once (first sighting wins)
    assert c["loads"] == 2
    assert [r.json["input"]["date_posted"] for r in f.submits] == ["past-week", "past-month"]
    with session_scope() as db:
        row = db.scalar(select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == run_id))
        assert row.scrolls == 7


# ---------------------------------------------------------------------- stops keep the partial posts
def test_a_safety_stop_saves_and_triages_the_partial_posts_then_aborts_and_stores_the_pause(rig: Rig) -> None:
    seed_keywords("hiring ai trainer", "ai workshop")
    f = rig.fake
    until = (rig.now + timedelta(hours=2)).isoformat()
    f.queue_job("search_posts", f.running(), f.failed(
        "site_captcha", partial=f.feed(posts=[f.post(5)]), usage={"page_loads": 1},
        safety={"kind": "captcha", "url": "https://www.linkedin.com/checkpoint/challenge/x", "cooldown_until": until},
    ))
    run_id = queue_run()
    assert rig.drive(run_id) == "aborted"
    c = counters(run_id)
    assert c["abort_reason"] == "captcha"
    assert (c["new"], c["relevant"], c["enquiries"]) == (1, 1, 1)
    assert c["rows"]["hiring ai trainer"][0] == "error"
    assert c["rows"]["ai workshop"][0] == "skipped"
    with session_scope() as db:
        account = linkedin_accounts.get_account(db, linkedin_accounts.default_account_id(db))
        assert ensure_utc(account.scraper0_cooldown_until) == datetime.fromisoformat(until)
        assert account.status == "needs_attention"
        elig = runs.run_eligibility(db, now=rig.now + timedelta(minutes=1))
        assert elig.reason_code == "safety_cooldown"
    assert rig.fake.cancels == []


def test_a_polled_page_budget_ends_the_keyword_page_budget_and_the_run_daily_page_load_limit(rig: Rig) -> None:
    seed_keywords("hiring ai trainer", "ai workshop")
    f = rig.fake
    f.queue_job("search_posts", f.failed("page_budget", partial=f.feed(posts=[f.post(6)]), usage={"page_loads": 1}))
    run_id = queue_run()
    assert rig.drive(run_id) == "succeeded"
    info = run_info(run_id)
    assert (info["step"] or "").startswith("Daily page-load limit reached")
    c = counters(run_id)
    assert c["new"] == 1  # the partial post was kept
    assert c["rows"]["ai workshop"][0] == "skipped"
    assert f.submitted_actions == ["search_posts"]


def test_a_cancelled_or_lost_runner_is_a_keyword_error_and_the_run_goes_on(rig: Rig) -> None:
    seed_keywords("hiring ai trainer", "ai workshop")
    f = rig.fake
    f.queue_job("search_posts", f.failed("runner_lost", result_null=True))
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[f.post(1)])))
    run_id = queue_run()
    assert rig.drive(run_id) == "succeeded"
    with session_scope() as db:
        rows = {r.keyword_text: r for r in db.scalars(select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == run_id))}
        assert rows["hiring ai trainer"].status == "error"
        assert "stopped answering" in rows["hiring ai trainer"].error_message
        assert rows["ai workshop"].status == "done"


def test_page_errors_in_a_row_trip_the_breaker_as_a_rate_limit(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SALES0_SCRAPE_MAX_CONSECUTIVE_ERRORS", "2")
    from sales0.config import reset_settings

    reset_settings()
    seed_keywords("k one", "k two", "k three")
    f = rig.fake
    f.queue_job("search_posts", f.failed("site_http_error", message="HTTP 500 on search"))
    f.queue_job("search_posts", f.failed("site_http_error", message="HTTP 500 on search"))
    run_id = queue_run()
    assert rig.drive(run_id) == "aborted"
    c = counters(run_id)
    assert c["abort_reason"] == "rate_limited"
    assert [c["rows"][k][0] for k in ("k one", "k two", "k three")] == ["error", "error", "skipped"]
    with session_scope() as db:
        first = db.scalar(select(ScrapeRunKeyword).where(ScrapeRunKeyword.keyword_text == "k one"))
        assert first.error_message == "Page error: HTTP 500 on search"


# ---------------------------------------------------------------------- the account cannot be served
@pytest.mark.parametrize(
    ("runner", "expected"),
    [
        ({"status": "offline"}, "runner is offline"),
        ({"email": "someone@else.example"}, "no scraper0 runner is paired for asha@acme.example"),
    ],
)
def test_the_preflight_fails_the_run_with_the_fix_named_and_never_reads(rig: Rig, runner: dict, expected: str) -> None:
    rig.fake.runners(rig.fake.runner(**runner))
    seed_keywords("hiring ai trainer")
    run_id = queue_run()
    assert rig.drive(run_id) == "failed"
    info = run_info(run_id)
    assert expected in (info["msg"] or "")
    assert rig.fake.submitted_actions == []
    c = counters(run_id)
    assert c["rows"]["hiring ai trainer"][0] == "skipped"


def test_signed_out_runner_marks_the_account_not_connected_with_the_login_instruction(rig: Rig) -> None:
    rig.fake.runners(rig.fake.runner(session="expired"))
    seed_keywords("hiring ai trainer")
    run_id = queue_run()
    assert rig.drive(run_id) == "failed"
    assert "Sign in in the scraper0 runner app" in (run_info(run_id)["msg"] or "")
    with session_scope() as db:
        assert linkedin_accounts.get_account(db, linkedin_accounts.default_account_id(db)).status == "not_connected"


def test_an_interval_429_waits_and_sends_the_same_call_again_and_a_second_busy_fails_the_run(rig: Rig) -> None:
    seed_keywords("hiring ai trainer", "ai workshop")
    f = rig.fake
    f.on_submit("search_posts", f.v2_error(429, "runner_rate_limited", limit="interval", retry_after_s=12))
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[f.post(1)])))
    f.on_submit("search_posts", f.v2_error(503, "runner_busy"), f.v2_error(503, "runner_busy"))
    run_id = queue_run()
    assert rig.drive(run_id) == "failed"
    assert run_info(run_id)["msg"] == f"another scraper0 call for {EMAIL} is still running"
    assert f.submitted_actions == ["search_posts"] * 4
    c = counters(run_id)
    assert c["rows"]["hiring ai trainer"][0] == "done" and c["new"] == 1


def test_unreachable_scraper0_fails_the_run_with_the_host_named(rig: Rig) -> None:
    import httpx

    seed_keywords("hiring ai trainer")
    run_id = queue_run()
    rig.fake.fail_next(*([httpx.ConnectError] * 10))
    assert rig.drive(run_id) == "failed"
    assert "did not answer" in (run_info(run_id)["msg"] or "")


def test_local_mode_advances_nothing(db_url: str, fake_scraper0: FakeScraper0) -> None:  # noqa: F811
    with session_scope() as db:
        report = scraper0_driver.advance_due(db)
    assert report.steps == [] and fake_scraper0.requests == []


def test_a_run_queued_before_its_account_left_scraper0_is_ended_with_the_reason(rig: Rig) -> None:
    seed_keywords("hiring ai trainer")
    run_id = queue_run()
    with session_scope() as db:
        db.get(LinkedInAccount, linkedin_accounts.default_account_id(db)).read_backend = "browser"  # as after a restore
    rig.advance()
    assert run_status(run_id) == "aborted"
    with session_scope() as db:
        assert db.get(ScrapeRun, run_id).error_message == linkedin_accounts.SCRAPER0_REQUIRED
    assert rig.fake.requests == []
