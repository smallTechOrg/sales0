"""Local discovery runs on an account that reads through scraper0 (fake scraper0 transport, fake LLM, real SQLite).

The run goes through the real seam (``discovery_job._default_searcher_factory`` -> ``read_backend.open_searcher`` ->
``Scraper0Searcher``); no test opens a socket to scraper0, LinkedIn or ``lnkd.in`` (the short-link resolver is
replaced). The browser comparison runs the same posts through the scripted ``FakeSearcher``: both backends store the
same seen_posts, enquiries and counters.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from structlog.testing import capture_logs

from sales0.config import get_settings, reset_settings
from sales0.db.engine import session_scope
from sales0.db.models import Enquiry, LinkedInAccount, ScrapeRun, ScrapeRunKeyword, SeenPost
from sales0.jobs import discovery_job
from sales0.scraper import permalink, scraper0_backend
from sales0.scraper.scraper0_adapt import scraped_post
from sales0.scraper.scraper0_client import ALLOWED_ACTIONS
from sales0.services import keywords, linkedin_accounts, runs
from tests.integration.jobs.helpers import FakeSearcher
from tests.integration.services.helpers import set_session_status
from tests.support.fake_llm import FakeLLMClient, triage_answer
from tests.support.fake_scraper0 import SENTINEL_KEY, FakeScraper0, fake_scraper0  # noqa: F401

EMAIL = "asha@acme.example"
LI = "https://www.linkedin.com"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, db_url: str) -> None:
    monkeypatch.setenv("SALES0_SCRAPE_VARIANTS", "false")
    monkeypatch.setenv("SALES0_SCRAPE_DATE_FILTERS", "past-week")  # one pass per keyword
    monkeypatch.setenv("SALES0_SCRAPE_MAX_POSTS_PER_KEYWORD", "10")
    reset_settings()
    monkeypatch.setattr(scraper0_backend, "SLEEP", lambda _s: None)
    monkeypatch.setattr(permalink, "resolve_short_link", _never_resolve)


def _never_resolve(link: str, *a, **k) -> str:  # pragma: no cover - a test that needs one installs its own
    raise AssertionError("no lnkd.in request in tests")


def to_scraper0() -> int:
    with session_scope() as db:
        aid = linkedin_accounts.default_account_id(db)
        linkedin_accounts.set_read_backend(db, aid, "scraper0", EMAIL, settings=get_settings())
        return aid


def setup(*texts: str) -> None:
    set_session_status("connected")
    with session_scope() as db:
        for t in texts:
            keywords.add_keyword(db, t)


def queue_run() -> int:
    with session_scope() as db:
        run = ScrapeRun(trigger="manual", mode="live", status="queued", started_at=datetime.now(UTC))
        db.add(run)
        db.flush()
        return run.id


def run_job(llm: FakeLLMClient | None = None, factory=None) -> int:
    rid = queue_run()
    discovery_job.execute(rid, llm=llm or FakeLLMClient(responder=lambda r: triage_answer()), searcher_factory=factory,
                          sleep=lambda _s: None)
    return rid


def snapshot(rid: int) -> dict:
    with session_scope() as db:
        r = db.get(ScrapeRun, rid)
        rows = db.scalars(select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == rid).order_by(ScrapeRunKeyword.id))
        return {
            "status": r.status,
            "run": (r.posts_seen, r.posts_new, r.posts_dupe, r.posts_relevant, r.posts_skipped_ai, r.enquiries_triaged,
                    r.keywords_done, r.errors_count),
            "keywords": [(k.keyword_text, k.status, k.posts_seen, k.posts_new, k.posts_dupe, k.posts_relevant)
                         for k in rows],
            "seen_refs": sorted(db.scalars(select(SeenPost.source_ref))),
            "enquiries": db.scalar(select(func.count(Enquiry.id))),
            "step": r.current_step,
        }


def rec(r: ScrapeRunKeyword) -> tuple:
    return (r.keyword_text, r.status, r.error_message)


def keyword_rows(rid: int) -> list[tuple]:
    with session_scope() as db:
        return [rec(k) for k in db.scalars(select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == rid)
                                           .order_by(ScrapeRunKeyword.id))]


def corpus(fake: FakeScraper0) -> dict[str, list[dict]]:
    return {"hiring ai trainer": [fake.post(1), fake.post(2), fake.post(3)],
            "ai workshop": [fake.post(2), fake.post(4)]}


EXPECTED_RUN = (5, 4, 1, 4, 0, 4, 2, 0)


@pytest.mark.parametrize("backend", ["browser", "scraper0"])
def test_a_scraper0_run_stores_the_same_rows_as_the_browser_over_the_same_posts(
    backend: str, fake_scraper0: FakeScraper0, caplog: pytest.LogCaptureFixture,  # noqa: F811
) -> None:
    caplog.set_level(logging.DEBUG)
    fake = fake_scraper0
    setup("hiring ai trainer", "ai workshop")
    data = corpus(fake)
    factory = None
    if backend == "scraper0":
        to_scraper0()
        fake.runners(fake.runner(email=EMAIL))
        fake.on_submit("search_posts", fake.v2_ok(fake.feed(data["hiring ai trainer"])))
        fake.queue_job("search_posts", fake.running(), fake.succeeded(fake.feed(data["ai workshop"])))
    else:
        factory = FakeSearcher({k: [scraped_post(p) for p in v] for k, v in data.items()})
    with capture_logs() as logs:
        rid = run_job(factory=factory)
    snap = snapshot(rid)
    assert snap["status"] == "succeeded"
    assert snap["run"] == EXPECTED_RUN
    assert snap["keywords"] == [("hiring ai trainer", "done", 3, 3, 0, 3), ("ai workshop", "done", 2, 1, 1, 1)]
    assert snap["seen_refs"] == sorted({p["source_ref"] for v in data.values() for p in v})
    assert snap["enquiries"] == 4
    assert snap["step"].startswith("Run finished — scanned 5 · new 4 · relevant 4")
    with session_scope() as db:
        run = db.get(ScrapeRun, rid)
        assert run.page_loads == (2 if backend == "scraper0" else 0)
    if backend == "scraper0":
        assert fake.submitted_actions == ["search_posts", "search_posts"]
        assert [r.json["input"]["keywords"] for r in fake.submits] == ["hiring ai trainer", "ai workshop"]
        assert all(r.json["input"]["sort"] == "date_posted" and r.json["input"]["max_posts"] <= 80 for r in fake.submits)
        assert set(fake.submitted_actions) <= ALLOWED_ACTIONS and fake.cancels == []
        assert SENTINEL_KEY not in repr(logs) + caplog.text and EMAIL not in repr(logs)
    else:
        assert fake.requests == []  # a browser account never calls scraper0
    # run log fields: a scraper0 run names its backend and none of the local browser's fields
    start = next(e for e in logs if e["event"] == "linkedin_session")
    run_line = next(e for e in logs if e["event"] == "scrape_run")
    local = {"browser", "browser_version", "headless"}
    if backend == "scraper0":
        assert start["backend"] == run_line["backend"] == "scraper0"
        assert not local & start.keys() and "browser" not in run_line
        assert start["action"] == "run_start" and start["result"] == "connected"
    else:
        assert local <= start.keys() and start["headless"] is True and "browser" in run_line
        assert "backend" not in start and "backend" not in run_line  # browser runs unchanged


def test_a_second_run_sees_the_same_posts_as_already_seen(fake_scraper0: FakeScraper0) -> None:  # noqa: F811
    fake = fake_scraper0
    setup("hiring ai trainer")
    to_scraper0()
    fake.runners(fake.runner(email=EMAIL))
    posts = [fake.post(1), fake.post(2)]
    fake.on_submit("search_posts", fake.v2_ok(fake.feed(posts)), fake.v2_ok(fake.feed(posts)))
    llm = FakeLLMClient(responder=lambda r: triage_answer())
    run_job(llm)
    second = snapshot(run_job(llm))
    assert second["run"][:3] == (2, 0, 2) and len(llm.requests) == 2  # no re-triage of a dupe


def test_a_safety_stop_saves_and_triages_the_partial_then_aborts_and_stores_the_pause(
    fake_scraper0: FakeScraper0, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    fake = fake_scraper0
    setup("hiring ai trainer", "ai workshop")
    aid = to_scraper0()
    fake.runners(fake.runner(email=EMAIL))
    until = (datetime.now(UTC) + timedelta(hours=2)).replace(microsecond=0)
    fake.queue_job("search_posts", fake.running(), fake.failed(
        "site_captcha", partial=fake.feed([fake.post(1), fake.post(2)]), usage={"page_loads": 1},
        safety={"kind": "captcha", "url": f"{LI}/checkpoint/challenge/", "cooldown_until": until.isoformat()}))
    rid = run_job()
    snap = snapshot(rid)
    assert snap["status"] == "aborted"
    assert snap["run"][:4] == (2, 2, 0, 2) and snap["enquiries"] == 2  # partial posts saved and triaged
    rows = keyword_rows(rid)
    assert rows[0][1] == "error" and rows[1][1] == "skipped"
    with session_scope() as db:
        run = db.get(ScrapeRun, rid)
        assert run.abort_reason == "captcha" and run.page_loads == 1
        account = db.get(LinkedInAccount, aid)
        stored = account.scraper0_cooldown_until
        assert stored is not None and stored.replace(tzinfo=UTC) == until
        assert account.status == "needs_attention"
        assert "press Sign in in the scraper0 runner app" in (run.error_message or "")
        el = runs.run_eligibility(db, account_id=aid)
        assert el.reason_code == "safety_cooldown"
    assert fake.submitted_actions == ["search_posts"]


def test_a_polled_page_budget_keeps_the_partial_and_ends_like_the_daily_page_load_cap(
    fake_scraper0: FakeScraper0,  # noqa: F811
) -> None:
    fake = fake_scraper0
    setup("hiring ai trainer", "ai workshop")
    to_scraper0()
    fake.runners(fake.runner(email=EMAIL))
    fake.queue_job("search_posts", fake.failed("page_budget", partial=fake.feed([fake.post(1)]),
                                               usage={"page_loads": 1}))
    rid = run_job()
    snap = snapshot(rid)
    assert snap["status"] == "succeeded" and snap["run"][0] == 1
    assert snap["step"].startswith("Daily page-load limit reached")
    rows = keyword_rows(rid)
    assert rows[0][1] in ("done", "warning")
    assert rows[1] == ("ai workshop", "skipped", "Not searched — daily page-load limit reached")
    assert fake.submitted_actions == ["search_posts"]


def test_runner_offline_at_preflight_fails_the_run_with_the_fix_and_skips_every_keyword(
    fake_scraper0: FakeScraper0,  # noqa: F811
) -> None:
    fake = fake_scraper0
    setup("hiring ai trainer", "ai workshop")
    aid = to_scraper0()
    fake.runners(fake.runner(email=EMAIL, status="offline"))
    rid = run_job()
    message = f"{EMAIL}'s scraper0 runner is offline — open the scraper0 runner app on that machine"
    with session_scope() as db:
        run = db.get(ScrapeRun, rid)
        assert run.status == "failed" and run.error_message == message and run.abort_reason is None
        assert run.current_step == f"Run failed — {message}"
        assert db.get(LinkedInAccount, aid).scraper0_cooldown_until is None
    assert {r[1:] for r in keyword_rows(rid)} == {("skipped", f"Not searched — {message}")}
    assert fake.submits == []


def test_scraper0_not_configured_fails_the_run(fake_scraper0: FakeScraper0, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    setup("hiring ai trainer")
    to_scraper0()
    monkeypatch.delenv("SALES0_SCRAPER0_API_KEY")
    reset_settings()
    rid = run_job()
    with session_scope() as db:
        run = db.get(ScrapeRun, rid)
        assert run.status == "failed"
        assert run.error_message == "scraper0 is not configured (SALES0_SCRAPER0_BASE_URL, SALES0_SCRAPER0_API_KEY)"
    assert fake_scraper0.requests == []


def test_signed_out_runner_is_not_logged_in_with_the_runner_login_instruction(
    fake_scraper0: FakeScraper0,  # noqa: F811
) -> None:
    fake = fake_scraper0
    setup("hiring ai trainer")
    aid = to_scraper0()
    fake.runners(fake.runner(email=EMAIL, session="expired"))
    with capture_logs() as logs:
        rid = run_job()
    start = next(e for e in logs if e["event"] == "linkedin_session")
    assert (start["result"], start["backend"]) == ("not_connected", "scraper0")
    assert not {"browser", "browser_version", "headless"} & start.keys()
    with session_scope() as db:
        run = db.get(ScrapeRun, rid)
        assert run.status == "failed" and run.abort_reason is None
        assert "press Sign in in the scraper0 runner app" in run.error_message and EMAIL in run.error_message
        assert "Connect LinkedIn" not in run.error_message
        assert run.current_step == "Run failed — LinkedIn is not signed in on the scraper0 runner"
        assert db.get(LinkedInAccount, aid).status == "not_connected"
    assert keyword_rows(rid)[0][1:] == ("skipped", discovery_job.NOT_LOGGED_IN_SKIP)


def test_mid_run_cooldown_fails_the_run_and_refuses_the_next_start(fake_scraper0: FakeScraper0) -> None:  # noqa: F811
    fake = fake_scraper0
    setup("hiring ai trainer", "ai workshop")
    aid = to_scraper0()
    fake.runners(fake.runner(email=EMAIL))
    fake.on_submit("search_posts", fake.v2_ok(fake.feed([fake.post(1)])),
                   fake.v2_error(429, "runner_rate_limited", limit="cooldown", retry_after_s=1800, cooldown_kind="captcha"))
    rid = run_job()
    with session_scope() as db:
        run = db.get(ScrapeRun, rid)
        assert run.status == "failed" and "is pausing" in run.error_message and run.posts_seen == 1
        assert db.get(LinkedInAccount, aid).scraper0_cooldown_until is not None
        assert runs.run_eligibility(db, account_id=aid).reason_code == "safety_cooldown"
    rows = keyword_rows(rid)
    assert rows[0][1] == "done" and rows[1][1] == "skipped" and rows[1][2].startswith("Not searched — scraper0 is pausing")


def test_runner_lost_is_a_keyword_error_and_the_run_goes_on(
    fake_scraper0: FakeScraper0, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    monkeypatch.setenv("SALES0_SCRAPE_MAX_CONSECUTIVE_ERRORS", "1")  # the breaker would trip on any counted error
    reset_settings()
    fake = fake_scraper0
    setup("hiring ai trainer", "ai workshop")
    to_scraper0()
    fake.runners(fake.runner(email=EMAIL))
    fake.queue_job("search_posts", fake.failed("runner_lost", result_null=True))
    fake.on_submit("search_posts", fake.v2_ok(fake.feed([fake.post(4)])))
    rid = run_job()
    snap = snapshot(rid)
    assert snap["status"] == "succeeded"
    rows = keyword_rows(rid)
    assert rows[0] == ("hiring ai trainer", "error", "scraper0 runner stopped answering mid-call — retry later")
    assert rows[1][1] == "done"


def test_a_page_error_keeps_its_partial_posts_and_names_the_page_error(fake_scraper0: FakeScraper0) -> None:  # noqa: F811
    fake = fake_scraper0
    setup("hiring ai trainer")
    to_scraper0()
    fake.runners(fake.runner(email=EMAIL))
    fake.queue_job("search_posts", fake.failed("site_http_error", message="LinkedIn answered HTTP 500",
                                               partial=fake.feed([fake.post(7)])))
    rid = run_job()
    snap = snapshot(rid)
    assert snap["status"] == "succeeded" and snap["run"][0] == 1 and snap["enquiries"] == 1
    assert keyword_rows(rid)[0] == ("hiring ai trainer", "error", "Page error: LinkedIn answered HTTP 500")


def test_only_genuine_posts_get_their_short_link_resolved_and_attached(
    fake_scraper0: FakeScraper0, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    fake = fake_scraper0
    setup("hiring ai trainer")
    to_scraper0()
    fake.runners(fake.runner(email=EMAIL))
    good, bad = fake.post(1, short_link=True), fake.post(2, short_link=True)
    bad["text"] = "Not a requirement: I am an AI trainer open to work (post 2)."
    fake.on_submit("search_posts", fake.v2_ok(fake.feed([good, bad])))
    resolved: list[str] = []
    urn = "urn:li:activity:7311111111111111111"

    def resolver(link: str, *a, **k) -> str:
        resolved.append(link)
        return f"{LI}/feed/update/{urn}/?rcm=ACoAAB"

    monkeypatch.setattr(permalink, "resolve_short_link", resolver)
    llm = FakeLLMClient.with_oracle(lambda text: "discard" if "open to work" in text else "genuine")
    rid = run_job(llm)
    assert resolved == [good["raw_card"]["copied_url"]]  # the non-genuine post's link is never resolved
    with session_scope() as db:
        run = db.get(ScrapeRun, rid)
        assert run.posts_relevant == 1 and run.permalinks_found == 1
        sp = db.scalar(select(SeenPost).where(SeenPost.source_ref.in_([good["source_ref"], urn])))
        assert sp is not None and sp.post_url == f"{LI}/feed/update/{urn}/"
        assert db.scalar(select(func.count(SeenPost.id)).where(SeenPost.post_url.like("%rcm=%"))) == 0


def test_a_cancelled_read_keeps_its_partial_posts_counts_no_error_and_ends_as_an_admin_stop(
    fake_scraper0: FakeScraper0, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """Capability reaction table, "cancelled" row: partial posts kept (and their copied links resolved), no error
    counted toward the breaker, the run ends "Stopped by an admin." aborted with no cool-down."""
    fake = fake_scraper0
    setup("hiring ai trainer", "ai workshop")
    aid = to_scraper0()
    fake.runners(fake.runner(email=EMAIL))
    linked = fake.post(1, short_link=True)
    fake.queue_job("search_posts", fake.running(), fake.cancelled(partial=fake.feed([linked, fake.post(2)])))
    urn = "urn:li:activity:7322222222222222222"
    monkeypatch.setattr(permalink, "resolve_short_link", lambda link, *a, **k: f"{LI}/feed/update/{urn}/?rcm=X")
    rid = run_job()
    snap = snapshot(rid)
    assert snap["status"] == "aborted"
    assert snap["run"][:4] == (2, 2, 0, 2) and snap["enquiries"] == 2  # partial posts saved and triaged
    assert snap["run"][7] == 0  # errors_count: a cancel is no error
    assert keyword_rows(rid) == [
        ("hiring ai trainer", "skipped", "Stopped by an admin."),
        ("ai workshop", "skipped", "Not searched - run ended"),
    ]
    with session_scope() as db:
        run = db.get(ScrapeRun, rid)
        assert run.error_message == "Stopped by an admin." and run.abort_reason is None
        assert run.permalinks_found == 1  # the partial post's copied link became its permalink
        sp = db.scalar(select(SeenPost).where(SeenPost.post_url == f"{LI}/feed/update/{urn}/"))
        assert sp is not None
        assert runs.safety_cooldown_until(db, account_id=aid) is None  # no cool-down
        assert runs.run_eligibility(db, account_id=aid).reason_code != "safety_cooldown"
        account = db.get(LinkedInAccount, aid)
        assert account.status != "needs_attention"
    assert fake.submitted_actions == ["search_posts"] and fake.cancels == []


def test_a_page_error_partial_gets_its_copied_links_resolved(
    fake_scraper0: FakeScraper0, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    fake = fake_scraper0
    setup("hiring ai trainer")
    to_scraper0()
    fake.runners(fake.runner(email=EMAIL))
    linked = fake.post(3, short_link=True)
    fake.queue_job("search_posts", fake.failed("site_http_error", message="HTTP 500", partial=fake.feed([linked])))
    urn = "urn:li:activity:7333333333333333333"
    resolved: list[str] = []

    def resolver(link: str, *a, **k) -> str:
        resolved.append(link)
        return f"{LI}/feed/update/{urn}/"

    monkeypatch.setattr(permalink, "resolve_short_link", resolver)
    rid = run_job()
    assert resolved == [linked["raw_card"]["copied_url"]]
    with session_scope() as db:
        run = db.get(ScrapeRun, rid)
        assert run.permalinks_found == 1 and run.errors_count == 1
        assert db.scalar(select(SeenPost).where(SeenPost.post_url == f"{LI}/feed/update/{urn}/")) is not None
