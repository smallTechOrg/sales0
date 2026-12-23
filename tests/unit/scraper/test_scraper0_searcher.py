"""``Scraper0Searcher`` against the in-memory fake scraper0 (no socket, no LinkedIn, no real scraper0).

Pins the LinkedInSearcher surface the jobs use: the pre-flight, one ``search_posts`` call per planned pass with the
mapped inputs, the merge by ``source_ref``, the page-load count and budget, the reactions mapped onto the jobs'
errors (partial posts carried), the breaker, short-link resolution without any scraper0 call, ``scan_profile`` and
``read_company_page``.
"""

from __future__ import annotations

import logging
import random
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from structlog.testing import capture_logs

from sales0.config import get_settings, reset_settings
from sales0.scraper import scraper0_backend
from sales0.scraper.errors import (
    AccountSafetyStop,
    BackendUnavailable,
    CancelledRead,
    RunnerLost,
    ScrapeError,
    SessionMissing,
)
from sales0.scraper.scraper0_backend import Scraper0Searcher
from sales0.scraper.scraper0_client import ALLOWED_ACTIONS, Scraper0Target
from tests.support.fake_scraper0 import SENTINEL_KEY, FakeScraper0

EMAIL = "asha@acme.example"
LI = "https://www.linkedin.com"


@pytest.fixture(autouse=True)
def _two_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Variants off: exactly the two baseline passes (past-week, past-month), sort latest."""
    monkeypatch.setenv("SALES0_SCRAPE_VARIANTS", "false")
    monkeypatch.setenv("SALES0_SCRAPE_DATE_FILTERS", "past-week,past-month")
    monkeypatch.setenv("SALES0_SCRAPE_MAX_POSTS_PER_KEYWORD", "5")
    monkeypatch.setenv("SALES0_SCRAPE_PERMALINK_MAX_PER_KEYWORD", "15")
    monkeypatch.setenv("SALES0_SCRAPER0_POLL_S", "3")
    reset_settings()
    yield
    reset_settings()


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make(fake: FakeScraper0, *, runner: dict | None = None, target: Scraper0Target | None = None,
         budget: int | None = None, resolver=None, cooldowns: list | None = None, clock: Clock | None = None,
         **kw) -> tuple[Scraper0Searcher, Clock]:
    clock = clock or Clock()
    fake.runners(runner if runner is not None else fake.runner(email=EMAIL))
    searcher = Scraper0Searcher(
        get_settings(), target if target is not None else Scraper0Target(1, EMAIL), client=fake.client(),
        page_load_budget=budget, sleep=clock.sleep, clock=clock, resolver=resolver,
        on_cooldown=(lambda until, kind: cooldowns.append((until, kind))) if cooldowns is not None else None,
        rng=random.Random(7), **kw,
    )
    return searcher, clock


def only_reads(fake: FakeScraper0) -> None:
    assert set(fake.submitted_actions) <= ALLOWED_ACTIONS
    assert all(r.key_ok for r in fake.requests)
    assert fake.cancels == []  # a local searcher never cancels


# ---------------------------------------------------------------- happy path


def test_scan_sends_one_search_posts_per_pass_with_mapped_inputs_and_merges_by_source_ref() -> None:
    fake = FakeScraper0()
    p1, p2, p3 = fake.post(1), fake.post(2), fake.post(3)
    fake.on_submit("search_posts", fake.v2_ok(fake.feed([p1, p2], scrolls=2, expanded=1), usage={"page_loads": 1}))
    fake.queue_job("search_posts", fake.running(), fake.succeeded(fake.feed([p2, p3], scrolls=4, expanded=2,
                                                                            stop_reason="deadline")))
    searcher, clock = make(fake)
    with searcher as s:
        assert s.session is not None and s.session.logged_in and s.session.url == "scraper0:Asha's laptop"
        result = s.scan("hiring ai trainer", 80)
    assert [p.source_ref for p in result.posts] == [p1["source_ref"], p2["source_ref"], p3["source_ref"]]
    assert result.keyword == "hiring ai trainer"
    assert (result.passes, result.scrolls, result.expanded, result.page_loads) == (2, 6, 3, 2)
    assert result.stop_reason == "max_scrolls"  # scraper0's deadline reads as max_scrolls
    assert searcher.page_loads == 2
    inputs = [r.json for r in fake.submits]
    assert [i["input"]["date_posted"] for i in inputs] == ["past-week", "past-month"]
    assert {i["input"]["sort"] for i in inputs} == {"date_posted"}  # latest -> date_posted
    assert [i["input"]["max_posts"] for i in inputs] == [5, 7]  # cap, then cap + merged so far
    assert all(i["run_as"] == EMAIL and i["timeout_s"] == 0 for i in inputs)
    assert clock.sleeps == [3.0, 3.0]  # two polls of the queued job, SALES0_SCRAPER0_POLL_S apart
    only_reads(fake)


def test_a_full_first_pass_sends_no_second_call_and_ends_cap() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_ok(fake.feed([fake.post(n) for n in range(1, 6)])))
    searcher, _ = make(fake)
    with searcher as s:
        result = s.scan("hiring ai trainer", 80)
    assert len(fake.submits) == 1 and result.stop_reason == "cap" and len(result.posts) == 5


def test_a_later_pass_never_asks_for_more_than_80_posts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SALES0_SCRAPE_MAX_POSTS_PER_KEYWORD", "78")
    reset_settings()
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_ok(fake.feed([fake.post(n) for n in range(1, 11)])),
                   fake.v2_ok(fake.feed([])))
    searcher, _ = make(fake)
    with searcher as s:
        s.scan("hiring ai trainer", 78)
    assert [r.json["input"]["max_posts"] for r in fake.submits] == [78, 80]


def test_drift_on_a_pass_sends_no_further_pass() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_ok(fake.feed([], cards_found=9, drift_warning=True)))
    searcher, _ = make(fake)
    with searcher as s:
        result = s.scan("hiring ai trainer", 5)
    assert len(fake.submits) == 1 and result.stop_reason == "drift" and result.drift_warning


# ---------------------------------------------------------------- page-load budget


def test_page_load_budget_stops_before_the_next_pass() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_ok(fake.feed([fake.post(1)])))
    searcher, _ = make(fake, budget=1)
    with searcher as s:
        result = s.scan("hiring ai trainer", 5)
    assert len(fake.submits) == 1 and result.stop_reason == "page_budget" and len(result.posts) == 1


def test_runner_page_loads_used_up_at_preflight_scans_without_any_call() -> None:
    fake = FakeScraper0()
    searcher, _ = make(fake, runner=fake.runner(email=EMAIL, page_loads_today=2000, page_loads_cap=2000))
    with searcher as s:
        result = s.scan("hiring ai trainer", 5)
    assert fake.submits == [] and result.stop_reason == "page_budget" and result.posts == []


@pytest.mark.parametrize("limit", ["page_loads", "daily"])
def test_a_429_page_budget_ends_the_keyword_page_budget_keeping_partial_posts(limit: str) -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_error(429, "runner_rate_limited", limit=limit, retry_after_s=3600,
                                                 partial={"output": fake.feed([fake.post(4)])}))
    searcher, _ = make(fake)
    with searcher as s:
        result = s.scan("hiring ai trainer", 5)
    assert result.stop_reason == "page_budget" and [p.source_ref for p in result.posts] == [fake.post(4)["source_ref"]]
    assert len(fake.submits) == 1


def test_a_polled_page_budget_keeps_the_partial_and_counts_usage() -> None:
    fake = FakeScraper0()
    fake.queue_job("search_posts", fake.failed("page_budget", partial=fake.feed([fake.post(5)]),
                                               usage={"page_loads": 1}))
    searcher, _ = make(fake)
    with searcher as s:
        result = s.scan("hiring ai trainer", 5)
    assert result.stop_reason == "page_budget" and len(result.posts) == 1 and searcher.page_loads == 1


# ---------------------------------------------------------------- waits and retries


def test_interval_429_waits_retry_after_plus_jitter_then_sends_the_same_call() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_error(429, "runner_rate_limited", limit="interval", retry_after_s=12),
                   fake.v2_ok(fake.feed([fake.post(1)])), fake.v2_ok(fake.feed([])))
    searcher, clock = make(fake)
    with searcher as s:
        s.scan("hiring ai trainer", 5)
    assert len(clock.sleeps) == 1 and 12 <= clock.sleeps[0] <= 14
    first, second = fake.submits[0].json, fake.submits[1].json
    assert first == second  # the very same call again
    assert searcher.page_loads == 2  # the refused call cost nothing


def test_interval_429_without_retry_after_s_uses_the_header() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts",
                   fake.v2_error(429, "runner_rate_limited", limit="interval", headers={"Retry-After": "25"},
                                 absent=("retry_after_s",)),
                   fake.v2_ok(fake.feed([fake.post(1)])), fake.v2_ok(fake.feed([])))
    searcher, clock = make(fake)
    with searcher as s:
        s.scan("hiring ai trainer", 5)
    assert 25 <= clock.sleeps[0] <= 27


def test_six_interval_429s_in_a_row_are_a_keyword_page_error() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", *[fake.v2_error(429, "runner_rate_limited", limit="interval", retry_after_s=20)] * 6)
    searcher, clock = make(fake)
    with searcher as s, pytest.raises(ScrapeError) as exc:
        s.scan("hiring ai trainer", 5)
    assert "less than 20 s apart" in str(exc.value) and not isinstance(exc.value, RunnerLost)
    assert len(fake.submits) == 6 and len(clock.sleeps) == 5


def test_runner_busy_waits_30s_and_retries_once_then_the_run_fails() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_error(503, "runner_busy"), fake.v2_error(503, "runner_busy"))
    searcher, clock = make(fake)
    with searcher as s, pytest.raises(BackendUnavailable) as exc:
        s.scan("hiring ai trainer", 5)
    assert exc.value.message == f"another scraper0 call for {EMAIL} is still running"
    assert clock.sleeps == [30.0] and len(fake.submits) == 2


def test_runner_busy_once_then_ok_goes_on() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_error(503, "runner_busy"), fake.v2_ok(fake.feed([fake.post(1)])),
                   fake.v2_ok(fake.feed([])))
    searcher, clock = make(fake)
    with searcher as s:
        assert len(s.scan("hiring ai trainer", 5).posts) == 1
    assert clock.sleeps == [30.0]


def test_a_job_that_never_finishes_is_a_page_error_and_is_never_cancelled() -> None:
    fake = FakeScraper0()
    fake.queue_job("search_posts", fake.running())  # the last answer repeats: running forever
    searcher, clock = make(fake)
    with searcher as s, pytest.raises(ScrapeError) as exc:
        s._scan_keyword("hiring ai trainer", 5)
    assert str(exc.value) == "scraper0 job did not finish"
    assert sum(clock.sleeps) >= 1065 and fake.cancels == []


# ---------------------------------------------------------------- stops


def test_a_polled_safety_stop_carries_the_partial_posts_and_stores_scraper0s_pause() -> None:
    fake = FakeScraper0()
    until = (datetime.now(UTC) + timedelta(minutes=30)).replace(microsecond=0)
    fake.on_submit("search_posts", fake.v2_ok(fake.feed([fake.post(1)])))
    fake.queue_job("search_posts", fake.failed(
        "site_captcha", partial=fake.feed([fake.post(1), fake.post(2)]), usage={"page_loads": 1},
        safety={"kind": "captcha", "url": f"{LI}/checkpoint/challenge/", "cooldown_until": until.isoformat()}))
    cooldowns: list = []
    searcher, _ = make(fake, cooldowns=cooldowns)
    with searcher as s, pytest.raises(AccountSafetyStop) as exc:
        s.scan("hiring ai trainer", 5)
    stop = exc.value
    assert stop.kind == "captcha" and stop.url == f"{LI}/checkpoint/challenge/"
    assert stop.partial is not None and [p.source_ref for p in stop.partial.posts] == [
        fake.post(1)["source_ref"], fake.post(2)["source_ref"]]
    assert cooldowns and cooldowns[0][0] == until
    assert searcher.page_loads == 2


@pytest.mark.parametrize("absent", [True, False])
def test_a_v2_503_safety_stop_with_usage_partial_safety_absent_or_null(absent: bool) -> None:
    fake = FakeScraper0()
    keys = ("safety", "partial", "usage")
    answer = fake.v2_error(503, "site_rate_limited", absent=keys if absent else ())
    fake.on_submit("search_posts", answer)
    searcher, _ = make(fake)
    with searcher as s, pytest.raises(AccountSafetyStop) as exc:
        s.scan("hiring ai trainer", 5)
    assert exc.value.kind == "rate_limited" and exc.value.url == "https://www.linkedin.com/"
    assert exc.value.partial is not None and exc.value.partial.posts == []


def test_runner_needs_login_is_a_logout_safety_stop() -> None:
    fake = FakeScraper0()
    fake.queue_job("search_posts", fake.failed("runner_needs_login", null=("safety", "partial", "usage")))
    searcher, _ = make(fake)
    with searcher as s, pytest.raises(AccountSafetyStop) as exc:
        s.scan("hiring ai trainer", 5)
    assert exc.value.kind == "logout"


def test_runner_session_missing_mid_run_is_not_logged_in_with_the_login_instruction() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_error(503, "runner_session_missing"))
    searcher, _ = make(fake)
    with searcher as s, pytest.raises(SessionMissing) as exc:
        s.scan("hiring ai trainer", 5)
    assert "press Sign in in the scraper0 runner app" in exc.value.message and EMAIL in exc.value.message


@pytest.mark.parametrize(
    ("code", "status", "needle"),
    [
        ("runner_offline", 503, "runner is offline"),
        ("runner_outdated", 503, "keep it open so it updates itself"),
        ("runner_not_found", 404, "no scraper0 runner is paired"),
        ("action_not_available", 404, "no locked version of search_posts"),
    ],
)
def test_unavailable_answers_end_the_run_with_the_fix_named(code: str, status: int, needle: str) -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_error(status, code))
    searcher, _ = make(fake)
    with searcher as s, pytest.raises(BackendUnavailable) as exc:
        s.scan("hiring ai trainer", 5)
    assert needle in exc.value.message and exc.value.code == code


def test_invalid_input_is_reported_as_a_sales0_bug() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_error(422, "invalid_input", "keywords: too long"))
    searcher, _ = make(fake)
    with searcher as s, pytest.raises(BackendUnavailable) as exc:
        s.scan("hiring ai trainer", 5)
    assert exc.value.message.startswith("sales0 sent scraper0 an input it refused") and "report this" in exc.value.message


def test_invalid_input_logs_the_code_and_field_name_never_the_message() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_error(422, "invalid_input", "keywords: 'secret phrase xyz' is too long"))
    searcher, _ = make(fake)
    with capture_logs() as logs, searcher as s, pytest.raises(BackendUnavailable):
        s.scan("hiring ai trainer", 5)
    lines = [e for e in logs if e.get("event") == "scraper0_invalid_input"]
    assert lines and all(e.get("field") == "keywords" and "message" not in e for e in lines)
    assert "secret phrase xyz" not in repr(logs)


@pytest.mark.parametrize(
    ("code", "error"),
    [("site_rate_limited", AccountSafetyStop), ("runner_needs_login", AccountSafetyStop),
     ("runner_session_missing", SessionMissing)],
)
def test_a_refused_submit_without_a_job_counts_no_page_load(code: str, error: type[Exception]) -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_error(503, code))  # job_id / usage null: answered at once, nothing opened
    searcher, _ = make(fake)
    with searcher as s, pytest.raises(error):
        s.scan("hiring ai trainer", 5)
    assert searcher.page_loads == 0


def test_a_refused_submit_reporting_usage_counts_what_usage_says() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_error(503, "site_captcha", usage={"page_loads": 2}))
    searcher, _ = make(fake)
    with searcher as s, pytest.raises(AccountSafetyStop):
        s.scan("hiring ai trainer", 5)
    assert searcher.page_loads == 2


def test_a_v2_safety_answer_of_a_job_that_ran_still_counts_one_page_load() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_error(503, "site_rate_limited", job_id="job_held01"))
    searcher, _ = make(fake)
    with searcher as s, pytest.raises(AccountSafetyStop):
        s.scan("hiring ai trainer", 5)
    assert searcher.page_loads == 1


def test_a_polled_safety_stop_without_usage_still_counts_the_runners_navigation() -> None:
    fake = FakeScraper0()
    fake.queue_job("search_posts", fake.failed("site_captcha", null=("usage", "partial", "safety")))
    searcher, _ = make(fake)
    with searcher as s, pytest.raises(AccountSafetyStop):
        s.scan("hiring ai trainer", 5)
    assert searcher.page_loads == 1


def test_a_cooldown_429_stores_the_pause_and_fails_the_run() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_error(429, "runner_rate_limited", limit="cooldown", retry_after_s=600,
                                                 cooldown_kind="captcha"))
    cooldowns: list = []
    searcher, _ = make(fake, cooldowns=cooldowns)
    with searcher as s, pytest.raises(BackendUnavailable) as exc:
        s.scan("hiring ai trainer", 5)
    assert exc.value.cooldown_until is not None and cooldowns[0] == (exc.value.cooldown_until, "captcha")
    assert "is pausing" in exc.value.message and "(captcha)" in exc.value.message


def test_runner_lost_is_a_keyword_error_the_breaker_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SALES0_SCRAPE_MAX_CONSECUTIVE_ERRORS", "2")
    reset_settings()
    fake = FakeScraper0()
    for _ in range(3):
        fake.queue_job("search_posts", fake.failed("runner_lost", result_null=True))
    searcher, _ = make(fake)
    with searcher as s:
        for _ in range(3):
            with pytest.raises(RunnerLost) as exc:
                s.scan("hiring ai trainer", 5)
            assert str(exc.value) == "scraper0 runner stopped answering mid-call — retry later"
    assert searcher.page_loads == 0  # data.result null: the server recorded it, nothing was opened


def test_page_errors_trip_the_consecutive_error_breaker_with_the_partial(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SALES0_SCRAPE_MAX_CONSECUTIVE_ERRORS", "2")
    reset_settings()
    fake = FakeScraper0()
    fake.queue_job("search_posts", fake.failed("site_http_error", message="HTTP 500 on search"))
    fake.queue_job("search_posts", fake.failed("job_timeout", partial=fake.feed([fake.post(9)])))
    searcher, _ = make(fake)
    with searcher as s:
        with pytest.raises(ScrapeError) as first:
            s.scan("hiring ai trainer", 5)
        assert str(first.value) == "HTTP 500 on search" and first.value.partial is not None
        with pytest.raises(AccountSafetyStop) as stop:
            s.scan("ai workshop", 5)
    assert stop.value.kind == "rate_limited" and stop.value.partial is not None
    assert [p.source_ref for p in stop.value.partial.posts] == [fake.post(9)["source_ref"]]


def test_an_ok_scan_resets_the_breaker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SALES0_SCRAPE_MAX_CONSECUTIVE_ERRORS", "2")
    reset_settings()
    fake = FakeScraper0()
    fake.queue_job("search_posts", fake.failed("site_http_error"))
    fake.on_submit("search_posts", fake.v2_ok(fake.feed([fake.post(1)])), fake.v2_ok(fake.feed([])))
    fake.queue_job("search_posts", fake.failed("site_http_error"))
    searcher, _ = make(fake)
    with searcher as s:
        with pytest.raises(ScrapeError):
            s.scan("a", 5)
        s.scan("b", 5)
        with pytest.raises(ScrapeError) as exc:
            s.scan("c", 5)
    assert not isinstance(exc.value, AccountSafetyStop)


def test_a_cancelled_job_is_a_cancelled_read_with_its_partial() -> None:
    fake = FakeScraper0()
    fake.queue_job("search_posts", fake.cancelled(partial=fake.feed([fake.post(3)])))
    searcher, _ = make(fake)
    with searcher as s, pytest.raises(CancelledRead) as exc:
        s.scan("hiring ai trainer", 5)
    assert isinstance(exc.value, ScrapeError) and exc.value.breaker_exempt is True
    assert str(exc.value) == "Stopped by an admin." and len(exc.value.partial.posts) == 1


def test_cancelled_reads_never_count_toward_the_breaker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SALES0_SCRAPE_MAX_CONSECUTIVE_ERRORS", "2")
    reset_settings()
    fake = FakeScraper0()
    fake.on_submit("search_posts", *[fake.v2_error(422, "action_failed", reason="cancelled") for _ in range(4)])
    searcher, _ = make(fake)
    with searcher as s:
        for kw in ("a", "b", "c"):
            with pytest.raises(CancelledRead):  # never AccountSafetyStop
                s.scan(kw, 5)


def test_a_v2_cancelled_answer_is_a_cancelled_read() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_error(422, "action_failed", reason="cancelled",
                                                 partial={"output": fake.feed([fake.post(2)])}))
    searcher, _ = make(fake)
    with searcher as s, pytest.raises(CancelledRead) as exc:
        s.scan("hiring ai trainer", 5)
    assert [p.source_ref for p in exc.value.partial.posts] == [fake.post(2)["source_ref"]]


# ---------------------------------------------------------------- pre-flight


def test_preflight_without_an_email_refuses_before_any_request() -> None:
    fake = FakeScraper0()
    searcher = Scraper0Searcher(get_settings(), None, client=fake.client())
    with pytest.raises(BackendUnavailable) as exc:
        searcher.__enter__()
    assert "scraper0 email" in exc.value.message and fake.requests == []


@pytest.mark.parametrize("target", [None, Scraper0Target(1, "")])
def test_preflight_without_an_email_closes_the_http_client(target: Scraper0Target | None) -> None:
    fake = FakeScraper0()
    client = fake.client()
    closed: list[bool] = []
    real_close = client.close
    client.close = lambda: (closed.append(True), real_close())  # type: ignore[method-assign]
    searcher = Scraper0Searcher(get_settings(), target, client=client)
    with pytest.raises(BackendUnavailable):
        searcher.__enter__()
    assert closed == [True] and not searcher.is_open


@pytest.mark.parametrize(
    ("runner", "error", "needle"),
    [
        ({"email": "someone@else.example"}, BackendUnavailable, "no scraper0 runner is paired for asha@acme.example"),
        ({"status": "offline"}, BackendUnavailable, "asha@acme.example's scraper0 runner is offline"),
        ({"session": "expired"}, SessionMissing, "press Sign in in the scraper0 runner app"),
        ({"session": None}, SessionMissing, "asha@acme.example's machine"),
    ],
)
def test_preflight_rows(runner: dict, error: type[Exception], needle: str) -> None:
    fake = FakeScraper0()
    searcher, _ = make(fake, runner=fake.runner(**({"email": EMAIL} | runner)))
    with pytest.raises(error) as exc:
        searcher.__enter__()
    assert needle in exc.value.message
    assert fake.submits == [] and not searcher.is_open


def test_preflight_pause_is_stored_and_refuses() -> None:
    fake = FakeScraper0()
    until = (datetime.now(UTC) + timedelta(minutes=20)).replace(microsecond=0)
    cooldowns: list = []
    searcher, _ = make(fake, runner=fake.runner(email=EMAIL, cooldown={"kind": "checkpoint", "until": until.isoformat()}),
                       cooldowns=cooldowns)
    with pytest.raises(BackendUnavailable) as exc:
        searcher.__enter__()
    assert exc.value.cooldown_until == until and cooldowns == [(until, "checkpoint")]
    assert "(checkpoint)" in exc.value.message


def test_preflight_key_refused_and_unreachable() -> None:
    fake = FakeScraper0()
    fake.refuse_key = True
    searcher, _ = make(fake)
    with pytest.raises(BackendUnavailable) as exc:
        searcher.__enter__()
    assert exc.value.message == "scraper0 refused SALES0_SCRAPER0_API_KEY"

    fake2 = FakeScraper0()
    fake2.fail_next(*[httpx.ConnectError] * 10)
    searcher2, _ = make(fake2)
    with pytest.raises(BackendUnavailable) as exc2:
        searcher2.__enter__()
    assert "did not answer" in exc2.value.message and SENTINEL_KEY not in exc2.value.message


def test_leaving_the_context_closes_and_never_cancels() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_ok(fake.feed([fake.post(1)])), fake.v2_ok(fake.feed([])))
    searcher, _ = make(fake)
    with searcher as s:
        s.scan("x", 5)
    assert not searcher.is_open and fake.cancels == []
    with pytest.raises(ScrapeError):
        searcher.scan("x", 5)


# ---------------------------------------------------------------- permalinks


def test_capture_links_resolves_only_the_asked_short_links_without_any_scraper0_call() -> None:
    fake = FakeScraper0()
    a, b, c = fake.post(1, short_link=True), fake.post(2, short_link=True), fake.post(3)
    fake.on_submit("search_posts", fake.v2_ok(fake.feed([a, b, c])), fake.v2_ok(fake.feed([])))
    resolved: list[str] = []

    def resolver(link: str) -> str:
        resolved.append(link)
        return f"{LI}/posts/meera-iyer-1_hiring-ai-trainer-AbCd?rcm=ACoAAB&utm_source=share"

    searcher, _ = make(fake, resolver=resolver)
    with searcher as s:
        s.scan("hiring ai trainer", 5)
        before = len(fake.requests)
        captured = s.capture_links([a["source_ref"], c["source_ref"]])
    assert len(fake.requests) == before  # no scraper0 call, no page load
    assert resolved == [a["raw_card"]["copied_url"]]  # b was not asked for; c has no short link
    url = captured.links[a["source_ref"]]
    assert "rcm=" not in url and "?" not in url and url.startswith(f"{LI}/posts/")
    assert (captured.attempts, captured.found) == (1, 1)


def test_an_unresolved_short_link_is_a_miss() -> None:
    fake = FakeScraper0()
    a = fake.post(1, short_link=True)
    fake.on_submit("search_posts", fake.v2_ok(fake.feed([a])), fake.v2_ok(fake.feed([])))
    searcher, _ = make(fake, resolver=lambda link: link)  # unresolved: the short link itself comes back
    with searcher as s:
        s.scan("hiring ai trainer", 5)
        captured = s.capture_links([a["source_ref"]])
    assert captured.links == {} and captured.attempts == 1


def test_search_applies_the_resolved_links() -> None:
    fake = FakeScraper0()
    a = fake.post(1, short_link=True)
    fake.on_submit("search_posts", fake.v2_ok(fake.feed([a])), fake.v2_ok(fake.feed([])))
    urn = "urn:li:activity:7399999999999999999"
    searcher, _ = make(fake, resolver=lambda link: f"{LI}/feed/update/{urn}/?rcm=x")
    with searcher as s:
        result = s.search("hiring ai trainer", 5)
    assert result.posts[0].source_ref == urn and result.posts[0].url == f"{LI}/feed/update/{urn}/"
    assert result.posts[0].link_kind == "post"


# ---------------------------------------------------------------- watch and company page


def test_scan_profile_is_one_recent_activity_call_clamped_to_15() -> None:
    fake = FakeScraper0()
    fake.queue_job("recent_activity", fake.running(), fake.succeeded(fake.feed([fake.post(1)], stop_reason="cap")))
    searcher, _ = make(fake)
    with searcher as s:
        result = s.scan_profile("in/meera-iyer-1", 40)
    assert result.keyword == "watch:in/meera-iyer-1" and len(result.posts) == 1
    (sub,) = fake.submits
    assert sub.action == "recent_activity"
    assert sub.json["input"]["profile"] == "in/meera-iyer-1" and sub.json["input"]["max_posts"] == 15
    assert "company" not in sub.json["input"]


def test_scan_profile_company_slug_and_page_budget() -> None:
    fake = FakeScraper0()
    fake.on_submit("recent_activity", fake.v2_error(429, "runner_rate_limited", limit="page_loads", retry_after_s=60))
    searcher, _ = make(fake)
    with searcher as s:
        result = s.scan_profile("company/acme-example", 5)
    assert fake.submits[0].json["input"]["company"] == "company/acme-example"
    assert result.stop_reason == "page_budget" and result.posts == []


def test_scan_profile_with_the_runner_budget_used_up_at_preflight_makes_no_call() -> None:
    fake = FakeScraper0()
    searcher, _ = make(fake, runner=fake.runner(email=EMAIL, page_loads_today=2000, page_loads_cap=2000))
    with searcher as s:
        result = s.scan_profile("in/meera-iyer-1", 5)
    assert fake.submits == [] and result.stop_reason == "page_budget" and result.posts == []
    assert result.keyword == "watch:in/meera-iyer-1" and searcher.page_loads == 0


def test_scan_profile_bad_slug_is_a_value_error_before_any_call() -> None:
    fake = FakeScraper0()
    searcher, _ = make(fake)
    with searcher as s, pytest.raises(ValueError):
        s.scan_profile("school/x", 5)
    assert fake.submits == []


def test_read_company_page_and_empty_text() -> None:
    fake = FakeScraper0()
    fake.queue_job("company_page_text", fake.succeeded(fake.company_text()))
    fake.queue_job("company_page_text", fake.succeeded(fake.company_text(text="   ")))
    searcher, _ = make(fake)
    with searcher as s:
        page = s.read_company_page("company/acme-example")
        assert page.text.startswith("Acme Example") and searcher.page_loads == 1
        with pytest.raises(ScrapeError) as exc:
            s.read_company_page("company/acme-example")
    assert "had no readable text" in str(exc.value)
    assert [r.json["input"] for r in fake.submits] == [{"company": "company/acme-example"}] * 2


# ---------------------------------------------------------------- hygiene


def test_the_key_and_the_email_never_reach_a_log_line(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_error(503, "runner_busy"), fake.v2_ok(fake.feed([fake.post(1)])),
                   fake.v2_ok(fake.feed([])))
    with capture_logs() as logs:
        searcher, _ = make(fake)
        with searcher as s:
            s.scan("hiring ai trainer", 5)
    text = repr(logs) + caplog.text
    assert SENTINEL_KEY not in text and EMAIL not in text
    assert any(e.get("event") == "scraper0_read" for e in logs)
    only_reads(fake)


def test_module_sleep_seam_is_used_when_no_sleep_is_given(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(scraper0_backend, "SLEEP", slept.append)
    fake = FakeScraper0()
    fake.runners(fake.runner(email=EMAIL))
    fake.queue_job("search_posts", fake.running(), fake.succeeded(fake.feed([fake.post(1)])))
    fake.on_submit("search_posts", fake.v2_ok(fake.feed([])))
    with Scraper0Searcher(get_settings(), Scraper0Target(1, EMAIL), client=fake.client()) as s:
        s.scan("x", 5)
    assert slept == [3.0, 3.0]


# ---------------------------------------------------------------- review fixes (SMA-187 Phase 4 fix pass)
def test_a_page_error_message_that_already_says_page_error_is_never_doubled() -> None:
    """The jobs prefix "Page error: " to a ScrapeError, so the searcher's message never carries it itself."""
    fake = FakeScraper0()
    fake.queue_job("search_posts", fake.failed("site_http_error", message="Page error: HTTP 500 on search"))
    fake.on_submit("search_posts", fake.v2_error(422, "action_failed", "page error: plan step 2 failed", reason="plan_failed"))
    searcher, _ = make(fake)
    with searcher as s:
        with pytest.raises(ScrapeError) as polled:
            s.scan("hiring ai trainer", 5)
        with pytest.raises(ScrapeError) as sync:
            s.scan("ai workshop", 5)
    assert str(polled.value) == "HTTP 500 on search"
    assert str(sync.value) == "plan step 2 failed"
    assert f"Page error: {polled.value}" == "Page error: HTTP 500 on search"  # what discovery_job / watch_job store


def test_a_cooldown_429_without_retry_after_s_stores_safety_cooldown_until() -> None:
    until = (datetime.now(UTC) + timedelta(minutes=25)).replace(microsecond=0)
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_error(429, "runner_rate_limited", limit="cooldown", cooldown_kind="captcha",
                                                 safety={"kind": "captcha", "url": None,
                                                         "cooldown_until": until.isoformat()}))
    cooldowns: list = []
    searcher, clock = make(fake, cooldowns=cooldowns)
    with searcher as s, pytest.raises(BackendUnavailable) as exc:
        s.scan("hiring ai trainer", 5)
    assert exc.value.cooldown_until == until and cooldowns == [(until, "captcha")]
    assert "is pausing" in exc.value.message and "later" not in exc.value.message
    assert clock.sleeps == []  # a pause is never waited out


def test_a_cooldown_429_with_only_the_retry_after_header_stores_the_pause() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.v2_error(429, "runner_rate_limited", limit="cooldown", cooldown_kind="checkpoint",
                                                 headers={"Retry-After": "600"}))
    cooldowns: list = []
    searcher, _ = make(fake, cooldowns=cooldowns)
    with searcher as s, pytest.raises(BackendUnavailable) as exc:
        s.scan("hiring ai trainer", 5)
    assert exc.value.cooldown_until is not None and cooldowns[0] == (exc.value.cooldown_until, "checkpoint")
    left = (exc.value.cooldown_until - datetime.now(UTC)).total_seconds()
    assert 590 <= left <= 600


@pytest.mark.parametrize("status", [400, 404, 418])
def test_an_error_answer_without_a_scraper0_code_ends_the_run_as_unreachable(status: int) -> None:
    from tests.support.fake_scraper0 import Answer

    fake = FakeScraper0()
    fake.on_submit("search_posts", Answer(status, {"detail": "upstream says no"}, {}))
    searcher, clock = make(fake)
    with searcher as s, pytest.raises(BackendUnavailable) as exc:
        s.scan("hiring ai trainer", 5)
    assert exc.value.code == "unreachable"
    assert exc.value.message == f"scraper0 at 127.0.0.1:5999 did not answer (HTTP {status})"  # fake BASE_URL's host
    assert len(fake.submitted_actions) == 1 and clock.sleeps == []  # one call, no keyword-level retry


@pytest.mark.parametrize("limit", [None, "hourly"])
def test_a_429_with_an_unknown_limit_is_a_keyword_error_not_an_interval_wait(limit: str | None) -> None:
    fake = FakeScraper0()
    extra = {"limit": limit} if limit is not None else {}
    fake.on_submit("search_posts", fake.v2_error(429, "runner_rate_limited", "slow down", retry_after_s=5, **extra))
    searcher, clock = make(fake)
    with searcher as s, pytest.raises(ScrapeError) as exc:
        s.scan("hiring ai trainer", 5)
    assert not isinstance(exc.value, RunnerLost) and str(exc.value) == "slow down"
    assert len(fake.submitted_actions) == 1 and clock.sleeps == []  # never resent after a wait
