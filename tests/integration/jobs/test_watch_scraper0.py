"""Local prospect-watch runs on an account that reads through scraper0 (fake scraper0, fake LLM, real SQLite).

The run goes through the real seam (``watch_job._default_factory`` -> ``read_backend.open_searcher`` ->
``Scraper0Searcher.scan_profile`` -> one ``recent_activity`` call per profile). The browser comparison runs the same
posts through the scripted ``WatchSearcher``: both store the same rows and publish the same hits.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from structlog.testing import capture_logs

from sales0.config import get_settings, reset_settings
from sales0.db.engine import session_scope
from sales0.db.models import LinkedinProfile, ScrapeRun, ScrapeRunKeyword, WatchRun
from sales0.jobs import watch_job
from sales0.scraper import permalink, scraper0_backend
from sales0.scraper.scraper0_adapt import scraped_post
from sales0.services import events, linkedin_accounts
from tests.integration.services.helpers import set_session_status
from tests.integration.watch.helpers import WatchSearcher, add_profile
from tests.support.fake_llm import FakeLLMClient
from tests.support.fake_scraper0 import FakeScraper0, fake_scraper0  # noqa: F401

EMAIL = "asha@acme.example"
LI = "https://www.linkedin.com"
REQ = "We are hiring an AI trainer for a 2-day workshop for our managers. DM me."


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, db_url: str) -> Iterator[None]:
    monkeypatch.setattr(scraper0_backend, "SLEEP", lambda _s: None)
    monkeypatch.setattr(permalink, "resolve_short_link", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no HEAD")))
    events.reset()
    yield
    events.reset()


def to_scraper0() -> int:
    with session_scope() as db:
        aid = linkedin_accounts.default_account_id(db)
        linkedin_accounts.set_read_backend(db, aid, "scraper0", EMAIL, settings=get_settings())
        return aid


def oracle() -> FakeLLMClient:
    return FakeLLMClient.with_oracle(lambda text: "genuine" if "hiring" in text else "discard")


def own(fake: FakeScraper0, slug: str, n: int, text: str = REQ) -> dict:
    """A post on ``slug``'s activity page authored by the profile itself."""
    return fake.post(n, author_profile_url=f"{LI}/{slug}/", text=text)


def queue_watch() -> int:
    with session_scope() as db:
        run = ScrapeRun(trigger="manual", mode="live", status="queued", started_at=datetime.now(UTC))
        db.add(run)
        db.flush()
        db.add(WatchRun(run_id=run.id))
        return run.id


def run_watch(factory=None) -> int:
    rid = queue_watch()
    watch_job.execute(rid, llm=oracle(), searcher_factory=factory, sleep=lambda _s: None)
    return rid


def rows(rid: int) -> list[tuple]:
    with session_scope() as db:
        return [(r.keyword_text, r.status, r.posts_seen, r.posts_new, r.posts_relevant, r.error_message)
                for r in db.scalars(select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == rid)
                                    .order_by(ScrapeRunKeyword.id))]


def run_of(rid: int) -> tuple:
    with session_scope() as db:
        r = db.get(ScrapeRun, rid)
        hits = db.get(WatchRun, rid).hits
        return r.status, r.posts_seen, r.posts_new, r.posts_relevant, r.keywords_done, hits, r.error_message


@pytest.mark.parametrize("backend", ["browser", "scraper0"])
def test_a_scraper0_watch_stores_the_same_rows_and_hits_as_the_browser(
    backend: str, fake_scraper0: FakeScraper0,  # noqa: F811
) -> None:
    fake = fake_scraper0
    set_session_status("connected")
    add_profile("in/meera-a", checked_days_ago=30)
    add_profile("company/acme-example", checked_days_ago=20)
    data = {
        "in/meera-a": [own(fake, "in/meera-a", 1), own(fake, "in/meera-a", 2, "Happy Diwali to everyone!"),
                       fake.post(3, author_profile_url=f"{LI}/in/someone-else/", text=REQ)],
        "company/acme-example": [own(fake, "company/acme-example", 4,
                                     "Acme Example is hiring two AI trainers for a corporate batch in Pune.")],
    }
    factory = None
    if backend == "scraper0":
        to_scraper0()
        fake.runners(fake.runner(email=EMAIL))
        fake.queue_job("recent_activity", fake.running(), fake.succeeded(fake.feed(data["in/meera-a"], stop_reason="cap")))
        fake.on_submit("recent_activity", fake.v2_ok(fake.feed(data["company/acme-example"])))
    else:
        factory = WatchSearcher({k: [scraped_post(p) for p in v] for k, v in data.items()})
    with capture_logs() as logs:
        rid = run_watch(factory)
    assert run_of(rid)[:6] == ("succeeded", 3, 3, 2, 2, 2)
    start = next(e for e in logs if e["event"] == "linkedin_session")
    if backend == "scraper0":  # no local browser is opened: name the backend, never the laptop's Chrome
        assert start["backend"] == "scraper0" and not {"browser", "browser_version", "headless"} & start.keys()
    else:
        assert {"browser", "browser_version", "headless"} <= start.keys() and "backend" not in start
    got = rows(rid)
    assert [g[:5] for g in got] == [("watch:in/meera-a", "done", 2, 2, 1), ("watch:company/acme-example", "done", 1, 1, 1)]
    assert got[0][5] == "1 post by others skipped"
    with session_scope() as db:
        hits = {p.slug: p.watch_hits for p in db.scalars(select(LinkedinProfile))}
        assert hits == {"in/meera-a": 1, "company/acme-example": 1}
    if backend == "scraper0":
        assert fake.submitted_actions == ["recent_activity", "recent_activity"]
        inputs = [r.json["input"] for r in fake.submits]
        assert inputs[0]["profile"] == "in/meera-a" and inputs[1]["company"] == "company/acme-example"
        assert all(i["max_posts"] <= 15 for i in inputs) and fake.cancels == []
    else:
        assert fake.requests == []


def test_a_safety_stop_on_a_profile_saves_its_partial_posts_first(fake_scraper0: FakeScraper0) -> None:  # noqa: F811
    fake = fake_scraper0
    add_profile("in/meera-a", checked_days_ago=30)
    add_profile("in/meera-b", checked_days_ago=20)
    to_scraper0()
    fake.runners(fake.runner(email=EMAIL))
    fake.queue_job("recent_activity", fake.failed(
        "site_checkpoint", partial=fake.feed([own(fake, "in/meera-a", 1)]), usage={"page_loads": 1},
        safety={"kind": "checkpoint", "url": f"{LI}/checkpoint/lg/", "cooldown_until": None}))
    rid = run_watch()
    status, seen, new, relevant, done, hits, _ = run_of(rid)
    assert (status, seen, new, relevant, hits) == ("aborted", 1, 1, 1, 1)
    got = rows(rid)
    assert got[0][1] == "error" and got[1][1] == "skipped"
    with session_scope() as db:
        run = db.get(ScrapeRun, rid)
        assert run.abort_reason == "checkpoint" and run.page_loads == 1
        p = db.scalar(select(LinkedinProfile).where(LinkedinProfile.slug == "in/meera-a"))
        assert p.watch_last_status == "stopped" and p.watch_hits == 1 and p.watch_checks == 0


def test_runner_lost_skips_the_breaker_and_page_errors_trip_it(
    fake_scraper0: FakeScraper0, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    monkeypatch.setenv("SALES0_SCRAPE_MAX_CONSECUTIVE_ERRORS", "2")
    reset_settings()
    fake = fake_scraper0
    for i, slug in enumerate(("in/p-a", "in/p-b", "in/p-c", "in/p-d")):
        add_profile(slug, checked_days_ago=40 - i)
    to_scraper0()
    fake.runners(fake.runner(email=EMAIL))
    fake.queue_job("recent_activity", fake.failed("runner_lost", result_null=True))
    fake.queue_job("recent_activity", fake.failed("site_http_error", message="HTTP 500"))
    fake.queue_job("recent_activity", fake.failed("runner_lost", result_null=True))
    fake.queue_job("recent_activity", fake.failed("job_timeout", message="took too long"))
    rid = run_watch()
    got = rows(rid)
    assert [g[1] for g in got] == ["error", "error", "error", "error"]
    assert got[0][5] == "scraper0 runner stopped answering mid-call — retry later"
    assert got[1][5] == "Page error: HTTP 500"
    with session_scope() as db:
        run = db.get(ScrapeRun, rid)
        # two counted page errors (the lost calls do not count) -> the breaker stops as a rate limit
        assert run.status == "aborted" and run.abort_reason == "rate_limited"


def test_runner_offline_fails_the_watch_run_with_the_fix(fake_scraper0: FakeScraper0) -> None:  # noqa: F811
    fake = fake_scraper0
    add_profile("in/meera-a", checked_days_ago=30)
    to_scraper0()
    fake.runners(fake.runner(email=EMAIL, status="offline"))
    rid = run_watch()
    message = f"{EMAIL}'s scraper0 runner is offline — open the scraper0 runner app on that machine"
    status, *_, error = run_of(rid)
    assert status == "failed" and error == message
    assert rows(rid)[0][1] == "skipped" and rows(rid)[0][5] == f"Not checked - {message}"
    assert fake.submits == []


def test_signed_out_runner_fails_the_watch_run_not_logged_in(fake_scraper0: FakeScraper0) -> None:  # noqa: F811
    fake = fake_scraper0
    add_profile("in/meera-a", checked_days_ago=30)
    to_scraper0()
    fake.runners(fake.runner(email=EMAIL, session="expired"))
    rid = run_watch()
    status, *_, error = run_of(rid)
    assert status == "failed" and "press Sign in in the scraper0 runner app" in error
    with session_scope() as db:
        assert db.get(ScrapeRun, rid).current_step == "Run failed - LinkedIn is not signed in on the scraper0 runner"


def test_a_page_budget_on_a_profile_ends_the_watch_on_the_page_cap(fake_scraper0: FakeScraper0) -> None:  # noqa: F811
    fake = fake_scraper0
    add_profile("in/meera-a", checked_days_ago=30)
    add_profile("in/meera-b", checked_days_ago=20)
    to_scraper0()
    fake.runners(fake.runner(email=EMAIL))
    fake.queue_job("recent_activity", fake.failed("page_budget", partial=fake.feed([own(fake, "in/meera-a", 1)]),
                                                  usage={"page_loads": 1}))
    rid = run_watch()
    status, seen, *_ = run_of(rid)
    assert status == "succeeded" and seen == 1
    got = rows(rid)
    assert got[1][1] == "skipped" and got[1][5] == "Not checked - daily page-load limit reached"
    assert fake.submitted_actions == ["recent_activity"]


def test_a_cancelled_visit_keeps_its_partial_posts_and_ends_as_an_admin_stop(
    fake_scraper0: FakeScraper0, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    monkeypatch.setenv("SALES0_SCRAPE_MAX_CONSECUTIVE_ERRORS", "1")  # a counted error would trip the breaker at once
    reset_settings()
    fake = fake_scraper0
    add_profile("in/meera-a", checked_days_ago=30)
    add_profile("in/meera-b", checked_days_ago=20)
    aid = to_scraper0()
    fake.runners(fake.runner(email=EMAIL))
    fake.queue_job("recent_activity", fake.running(),
                   fake.cancelled(partial=fake.feed([own(fake, "in/meera-a", 1)])))
    rid = run_watch()
    status, seen, new, relevant, _done, hits, error = run_of(rid)
    assert (status, seen, new, relevant, hits, error) == ("aborted", 1, 1, 1, 1, "Stopped by an admin.")
    got = rows(rid)
    assert got[0][1] == "skipped" and got[0][5] == "Stopped by an admin."
    assert got[1][1] == "skipped"
    with session_scope() as db:
        run = db.get(ScrapeRun, rid)
        assert run.abort_reason is None and run.errors_count == 0
        from sales0.services import runs

        assert runs.safety_cooldown_until(db, account_id=aid) is None
        p = db.scalar(select(LinkedinProfile).where(LinkedinProfile.slug == "in/meera-a"))
        assert p.watch_last_status == "stopped" and p.watch_hits == 1 and p.watch_checks == 0
    assert fake.cancels == [] and len(fake.submits) == 1
