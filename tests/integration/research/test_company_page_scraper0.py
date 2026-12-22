"""Research's LinkedIn company page read through scraper0 (``company_page_text``), local and hosted (SMA-187 Phase 4).

A fake scraper0 on an in-memory transport stands in for scraper0 and the person's runner (no socket, no LinkedIn);
everything else - queueing, the throttle + lease, the hand-out gates, the pre-flight, the reaction mapping onto the
task outcomes, the account bookkeeping and the daily counters - is production code."""

from __future__ import annotations

import time
from collections.abc import Iterator
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from sales0.clock import ensure_utc, utcnow
from sales0.config import get_settings, reset_settings
from sales0.db.engine import session_scope
from sales0.db.models import LinkedInAccount, ScrapeRun, WorkerTask
from sales0.services import linkedin_accounts, runs
from sales0.services.crm.actor import Actor
from sales0.services.research import linkedin_page
from tests.integration.research.conftest import HX, make_prospect
from tests.support.fake_scraper0 import SENTINEL_KEY, FakeScraper0, fake_scraper0  # noqa: F401 - fixture

LI = "https://www.linkedin.com/company/acme-logistics/"
EMAIL = "asha@acme.example"
READ_ACTIONS = {"search_posts", "recent_activity", "company_page_text"}


@pytest.fixture(params=["local", "hosted"])
def mode(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Both modes run the same task path (no thread, no laptop worker): the page view / tick follow the job."""
    if request.param == "hosted":
        monkeypatch.setenv("SALES0_MODE", "hosted")
        monkeypatch.setenv("SALES0_SECRET_KEY", "s" * 32)
        monkeypatch.setenv("SALES0_PUBLIC_URL", "https://sales0.example.test")
    reset_settings()
    yield request.param
    reset_settings()


@pytest.fixture
def fake(db_url: str, fake_scraper0: FakeScraper0, mode: str) -> Iterator[FakeScraper0]:  # noqa: F811
    fake_scraper0.runners(fake_scraper0.runner(email=EMAIL))
    with session_scope() as db:
        linkedin_accounts.set_read_backend(db, linkedin_accounts.default_account_id(db), "scraper0", EMAIL)
    yield fake_scraper0
    # every suite: only the three read actions, the key only in its header, never a cancel
    assert set(fake_scraper0.submitted_actions) <= READ_ACTIONS
    assert all(r.key_ok for r in fake_scraper0.requests) and fake_scraper0.cancels == []


def queue(pid: int, now: datetime) -> tuple[int | None, str]:
    with session_scope() as db:
        task, note = linkedin_page.queue_for_prospect(db, pid, None, LI, actor=Actor("Ann"), now=now)
        return (task.id if task else None), note


def task(tid: int) -> WorkerTask:
    with session_scope() as db:
        row = db.get(WorkerTask, tid)
        db.expunge(row)
        return row


def status(pid: int, now: datetime) -> linkedin_page.PageStatus:
    with session_scope() as db:
        return linkedin_page.status_for(db, pid, LI, now=now)


def account() -> LinkedInAccount:
    with session_scope() as db:
        row = db.get(LinkedInAccount, linkedin_accounts.default_account_id(db))
        db.expunge(row)
        return row


# ---------------------------------------------------------------------------------------------- happy path
def test_research_reads_the_company_page_through_scraper0_and_stores_its_text(fake: FakeScraper0) -> None:
    t0 = utcnow()
    job = fake.queue_job("company_page_text", fake.running(), fake.succeeded(fake.company_text(
        title="Acme Logistics | LinkedIn", url=LI, text="Acme Logistics\nCold-chain freight\nPosts: we opened Mumbai")))
    pid = make_prospect(website=None)
    with capture_logs() as logs:
        tid, note = queue(pid, t0)
        assert tid is not None and "being read through scraper0" in note
        row = task(tid)
        assert (row.status, row.read_backend, row.worker_name, row.scraper0_job_id, row.page_loads) == (
            "claimed", "scraper0", "scraper0", job, 1)
        # the submit: the pre-flight first, then exactly one company_page_text with the stored slug, as the person
        assert [(r.method, r.path) for r in fake.requests] == [
            ("GET", "/v1/runners"), ("POST", "/v2/sites/linkedin-com/actions/company_page_text/read")]
        sent = fake.submits[0].json
        assert sent["input"] == {"company": "company/acme-logistics"} and sent["run_as"] == EMAIL and sent["timeout_s"] == 0

        same = status(pid, t0)  # not due yet (poll interval): no request, the scraper0 wording
        assert (same.state, same.detail) == ("claimed", "being read through scraper0") and fake.polls == []
        assert status(pid, t0 + timedelta(seconds=2)).state == "claimed" and fake.polls == [job]  # still running
        done = status(pid, t0 + timedelta(seconds=4))
    assert done.state == "fetched" and done.fetched_at is not None and fake.polls == [job, job]
    row = task(tid)
    assert (row.status, row.outcome, row.result_title, row.result_url, row.page_loads) == (
        "done", "done", "Acme Logistics | LinkedIn", LI, 1)
    assert "we opened Mumbai" in row.result_text and row.scraper0_next_poll_at is None
    with session_scope() as db:
        assert runs.page_loads_today(db) == 1  # the same daily counter as discovery / the watch
        assert linkedin_page.latest_text(db, pid).id == tid
        assert linkedin_page.pending_scraper0_tasks(db) == []
    assert account().status == "connected"
    assert SENTINEL_KEY not in repr(logs) and EMAIL not in repr(logs)
    with session_scope() as db:  # a finished task: one more step makes no request
        assert linkedin_page.advance_scraper0_task(db, tid, now=t0 + timedelta(seconds=60)) == "done"
    assert len(fake.requests) == 4


@pytest.mark.parametrize("mode", ["local"], indirect=True)  # the hosted page needs the Zer0 sign-in (covered by F's web tests)
def test_the_research_button_on_the_prospect_page_submits_and_the_page_follows_the_job(fake: FakeScraper0, web: TestClient) -> None:
    job = fake.queue_job("company_page_text", fake.running(), fake.succeeded(fake.company_text(url=LI)))
    pid = make_prospect(website=None)
    resp = web.post(f"/pipeline/prospects/{pid}/research", headers=HX)
    assert resp.status_code == 200, resp.text
    assert fake.submitted_actions == ["company_page_text"]
    assert SENTINEL_KEY not in resp.text
    with session_scope() as db:
        (tid,) = linkedin_page.pending_scraper0_tasks(db)
        db.get(WorkerTask, tid).scraper0_next_poll_at = utcnow() - timedelta(seconds=1)  # the poll interval has passed
    html = web.get(f"/pipeline/prospects/{pid}").text  # this view polls once: still running
    assert 'data-state="claimed"' in html and "being read through scraper0" in html and fake.polls == [job]
    with session_scope() as db:
        db.get(WorkerTask, tid).scraper0_next_poll_at = utcnow() - timedelta(seconds=1)
    html = web.get(f"/pipeline/prospects/{pid}").text
    assert 'data-state="fetched"' in html and SENTINEL_KEY not in html
    assert task(tid).result_text.startswith("Acme Example")


# ---------------------------------------------------------------------------------------------- outcomes
def test_a_safety_stop_pauses_the_account_stores_scraper0s_pause_and_refuses_the_next_task(fake: FakeScraper0) -> None:
    t0 = utcnow()
    until = (t0 + timedelta(minutes=90)).replace(microsecond=0)
    fake.queue_job("company_page_text", fake.failed(
        "site_checkpoint", safety={"kind": "checkpoint", "url": LI, "cooldown_until": until.isoformat()},
        usage={"page_loads": 1}))
    pid = make_prospect(website=None)
    first, _ = queue(pid, t0)
    status(pid, t0 + timedelta(seconds=2))
    row = task(first)
    assert (row.status, row.outcome, row.page_loads) == ("failed", "safety_stop", 1)
    assert "scraper0" in row.error and "cool-down" in row.error
    acc = account()
    assert acc.status == "needs_attention" and acc.safety_state == "checkpoint"
    assert acc.scraper0_cooldown_until is not None and abs((acc.scraper0_cooldown_until - until).total_seconds()) < 1
    with session_scope() as db:
        assert runs.safety_cooldown_until(db, t0 + timedelta(seconds=3)) is not None
    sent = len(fake.submits)
    second, note = queue(pid, t0 + timedelta(seconds=5))  # refused by the cool-down: scraper0 is never asked
    assert task(second).status == "failed" and task(second).outcome == "refused" and "could not be read" in note
    assert len(fake.submits) == sent


@pytest.mark.parametrize("where", ["preflight", "polled"])
def test_not_logged_in_marks_the_account_not_connected_with_the_scraper0_login_instruction(fake: FakeScraper0, where: str) -> None:
    t0 = utcnow()
    if where == "preflight":
        fake.runners(fake.runner(email=EMAIL, session="expired"))
    else:
        fake.queue_job("company_page_text", fake.failed("runner_session_missing", absent=("usage", "partial", "safety")))
    pid = make_prospect(website=None)
    tid, _ = queue(pid, t0)
    status(pid, t0 + timedelta(seconds=2))
    row = task(tid)
    assert (row.status, row.outcome) == ("failed", "session_missing")
    assert "scraper0 agent login linkedin-com" in row.error and EMAIL in row.error
    acc = account()
    assert acc.status == "not_connected" and "scraper0 agent login linkedin-com" in (acc.last_error or "")
    assert fake.submitted_actions == ([] if where == "preflight" else ["company_page_text"])
    with session_scope() as db:
        assert runs.safety_cooldown_until(db, t0 + timedelta(seconds=3)) is None  # no cool-down for a login


@pytest.mark.parametrize(("runner_kw", "words"), [
    ({"status": "offline"}, "runner is offline"),
    ({"email": "someone-else@acme.example"}, "no scraper0 runner is paired"),
])
def test_an_offline_or_unpaired_runner_fails_the_task_before_any_read(fake: FakeScraper0, runner_kw: dict, words: str) -> None:
    fake.runners(fake.runner(**{"email": EMAIL, **runner_kw}))
    pid = make_prospect(website=None)
    tid, note = queue(pid, utcnow())
    row = task(tid)
    assert (row.status, row.outcome, row.page_loads) == ("failed", "open_failed", 0) and words in row.error
    assert words in note and fake.submitted_actions == []
    assert account().status != "needs_attention"


def test_a_page_error_fails_the_task_without_a_cool_down(fake: FakeScraper0) -> None:
    t0 = utcnow()
    fake.queue_job("company_page_text", fake.failed("site_http_error", message="HTTP 404 on the company page",
                                                    usage={"page_loads": 1}))
    pid = make_prospect(website=None)
    tid, _ = queue(pid, t0)
    st = status(pid, t0 + timedelta(seconds=2))
    row = task(tid)
    assert (row.status, row.outcome, row.page_loads) == ("failed", "page_error", 1) and "HTTP 404" in row.error
    assert st.state == "failed" and "HTTP 404" in st.detail
    with session_scope() as db:
        assert runs.safety_cooldown_until(db, t0 + timedelta(seconds=3)) is None


# ---------------------------------------------------------------------------------------------- edges
def test_a_lost_runner_with_no_result_counts_no_page_load(fake: FakeScraper0) -> None:
    t0 = utcnow()
    fake.queue_job("company_page_text", fake.failed("runner_lost", result_null=True))
    pid = make_prospect(website=None)
    tid, _ = queue(pid, t0)
    status(pid, t0 + timedelta(seconds=2))
    row = task(tid)
    assert (row.status, row.outcome, row.page_loads) == ("failed", "page_error", 0)
    assert "stopped answering" in row.error


def test_empty_page_text_is_failed_as_empty(fake: FakeScraper0) -> None:
    t0 = utcnow()
    fake.queue_job("company_page_text", fake.succeeded(fake.company_text(text="  ")))
    pid = make_prospect(website=None)
    tid, _ = queue(pid, t0)
    status(pid, t0 + timedelta(seconds=2))
    row = task(tid)
    assert (row.status, row.outcome, row.result_text) == ("failed", "empty", None) and "no readable text" in row.error


def test_the_throttle_lease_makes_one_request_per_poll_interval(fake: FakeScraper0) -> None:
    t0 = utcnow()
    job = fake.queue_job("company_page_text", fake.running())
    pid = make_prospect(website=None)
    tid, _ = queue(pid, t0)
    with session_scope() as db:
        assert linkedin_page.advance_scraper0_task(db, tid, now=t0) == "busy"  # not due: no request
        assert linkedin_page.advance_scraper0_task(db, tid, now=t0 + timedelta(seconds=1)) == "polled"
        assert linkedin_page.advance_scraper0_task(db, tid, now=t0 + timedelta(seconds=1)) == "busy"  # leased
        assert linkedin_page.pending_scraper0_tasks(db) == [tid]
    assert fake.polls == [job]


def test_a_queued_task_waits_while_a_run_is_in_progress_then_is_submitted(fake: FakeScraper0) -> None:
    t0 = utcnow()
    with session_scope() as db:
        run = ScrapeRun(trigger="manual", mode="live", status="running", started_at=t0, heartbeat_at=t0)
        db.add(run)
        db.flush()
        rid = run.id
    job = fake.queue_job("company_page_text", fake.succeeded(fake.company_text(url=LI)))
    pid = make_prospect(website=None)
    tid, note = queue(pid, t0)
    assert task(tid).status == "queued" and "waits for the current read" in note and fake.requests == []
    assert status(pid, t0).detail.startswith("pending")
    with session_scope() as db:
        db.get(ScrapeRun, rid).status = "succeeded"
    with session_scope() as db:
        assert linkedin_page.advance_scraper0_task(db, tid, now=t0 + timedelta(seconds=2)) == "submitted"
        assert linkedin_page.advance_scraper0_task(db, tid, now=t0 + timedelta(seconds=4)) == "done"
    assert fake.polls == [job] and task(tid).status == "done"


def test_scraper0s_20_second_interval_refusal_waits_and_sends_the_same_call_again(fake: FakeScraper0) -> None:
    t0 = utcnow()
    fake.on_submit("company_page_text", fake.v2_error(429, "runner_rate_limited", limit="interval", retry_after_s=12))
    job = fake.queue_job("company_page_text", fake.succeeded(fake.company_text(url=LI)))
    pid = make_prospect(website=None)
    tid, _ = queue(pid, t0)
    row = task(tid)
    assert row.status == "queued" and row.scraper0_next_poll_at is not None
    with session_scope() as db:
        assert linkedin_page.advance_scraper0_task(db, tid, now=t0 + timedelta(seconds=5)) == "busy"  # before retry_after
        assert linkedin_page.advance_scraper0_task(db, tid, now=t0 + timedelta(seconds=13)) == "submitted"
    assert fake.submitted_actions == ["company_page_text", "company_page_text"] and task(tid).scraper0_job_id == job


def test_runner_busy_is_retried_once_then_fails_the_task(fake: FakeScraper0) -> None:
    t0 = utcnow()
    for _ in range(2):
        fake.on_submit("company_page_text", fake.v2_error(503, "runner_busy"))
    pid = make_prospect(website=None)
    tid, _ = queue(pid, t0)
    assert task(tid).status == "queued"
    with session_scope() as db:
        assert linkedin_page.advance_scraper0_task(db, tid, now=t0 + timedelta(seconds=31)) == "failed"
    row = task(tid)
    assert (row.status, row.outcome) == ("failed", "open_failed") and "still running" in row.error


def test_an_unreachable_scraper0_while_following_a_job_keeps_the_task_for_the_next_poll(fake: FakeScraper0) -> None:
    t0 = utcnow()
    job = fake.queue_job("company_page_text", fake.succeeded(fake.company_text(url=LI)))
    pid = make_prospect(website=None)
    tid, _ = queue(pid, t0)
    fake.fail_next(*([httpx.ConnectError] * 5))
    with session_scope() as db:
        assert linkedin_page.advance_scraper0_task(db, tid, now=t0 + timedelta(seconds=2)) == "waiting"
    assert task(tid).status == "claimed"
    with session_scope() as db:
        assert linkedin_page.advance_scraper0_task(db, tid, now=t0 + timedelta(seconds=4)) == "done"
    assert fake.polls[-1] == job


def test_the_laptop_worker_never_claims_a_scraper0_task(fake: FakeScraper0) -> None:
    fake.queue_job("company_page_text", fake.running())
    pid = make_prospect(website=None)
    tid, _ = queue(pid, utcnow())
    with session_scope() as db:
        db.get(WorkerTask, tid).status = "queued"  # even a still-queued one
    with session_scope() as db:
        assert linkedin_page.claim_next(db, "laptop") is None
    assert task(tid).status == "queued"


def test_a_stale_scraper0_task_is_ended_with_scraper0_wording(fake: FakeScraper0) -> None:
    t0 = utcnow()
    fake.queue_job("company_page_text", fake.running())
    pid = make_prospect(website=None)
    tid, _ = queue(pid, t0)
    st = status(pid, t0 + timedelta(hours=1))
    assert st.state == "failed" and "scraper0 did not finish" in st.detail
    assert task(tid).outcome == "lost" and fake.cancels == []


# ---------------------------------------------------------------------------------------------- errors
def test_not_configured_scraper0_refuses_to_queue_and_says_why(fake: FakeScraper0, monkeypatch: pytest.MonkeyPatch) -> None:
    # an empty env var falls back to .env (env_ignore_empty), so the module's settings are replaced instead
    unconfigured = get_settings().model_copy(update={"scraper0_base_url": None, "scraper0_api_key": None})
    assert not unconfigured.scraper0_configured
    monkeypatch.setattr(linkedin_page, "get_settings", lambda: unconfigured)
    pid = make_prospect(website=None)
    tid, note = queue(pid, utcnow())
    assert tid is None and "scraper0, which is not configured" in note
    st = status(pid, utcnow())
    assert st.state == "unavailable" and "SALES0_SCRAPER0_BASE_URL" in st.detail
    assert fake.requests == []


def test_a_refused_api_key_fails_the_task_with_the_key_named_never_its_value(fake: FakeScraper0) -> None:
    fake.refuse_key = True
    pid = make_prospect(website=None)
    with capture_logs() as logs:
        tid, note = queue(pid, utcnow())
    row = task(tid)
    assert (row.status, row.outcome) == ("failed", "open_failed") and "SALES0_SCRAPER0_API_KEY" in row.error
    assert SENTINEL_KEY not in (row.error + note + repr(logs))
    fake.refuse_key = False


def test_no_scraper0_email_fails_the_task_before_any_request(fake: FakeScraper0) -> None:
    with session_scope() as db:
        db.get(LinkedInAccount, linkedin_accounts.default_account_id(db)).scraper0_run_as = None  # no owner either
    pid = make_prospect(website=None)
    tid, _ = queue(pid, utcnow())
    row = task(tid)
    assert (row.status, row.outcome) == ("failed", "open_failed") and "scraper0 email" in row.error
    assert fake.requests == []


def test_a_browser_account_never_touches_scraper0(db_url: str, fake_scraper0: FakeScraper0, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setenv("SALES0_WORKER_TOKEN", "t" * 40)
    reset_settings()
    pid = make_prospect(website=None)
    tid, note = queue(pid, utcnow())
    row = task(tid)
    assert (row.status, row.read_backend) == ("queued", None) and "laptop worker" in note
    assert status(pid, utcnow()).detail.startswith("pending - the laptop worker")
    with session_scope() as db:
        assert linkedin_page.pending_scraper0_tasks(db) == []
    assert fake_scraper0.requests == []


# ---------------------------------------------------------------------------------------------- audit fixes (Slice E)
def test_a_second_prospect_waits_while_another_company_page_call_of_the_account_is_in_flight(fake: FakeScraper0) -> None:
    t0 = utcnow()
    first_job = fake.queue_job("company_page_text", fake.running())
    second_job = fake.queue_job("company_page_text", fake.succeeded(fake.company_text(url=LI)))
    first_pid = make_prospect(website=None)
    second_pid = make_prospect(name="Ravi Shah", company="Borealis Freight", website=None)
    assert first_pid != second_pid
    first, _ = queue(first_pid, t0)
    second, note = queue(second_pid, t0)  # bulk research: queued at once, but never a second call in flight
    assert task(first).status == "claimed" and task(second).status == "queued"
    assert "waits for the current read" in note and fake.submitted_actions == ["company_page_text"]
    with session_scope() as db:
        assert linkedin_page.advance_scraper0_task(db, second, now=t0 + timedelta(seconds=2)) == "waiting"
        assert linkedin_page.advance_scraper0_task(db, first, now=t0 + timedelta(seconds=2)) == "polled"
    assert fake.submitted_actions == ["company_page_text"] and fake.polls == [first_job]
    assert task(second).claimed_at is None and task(second).scraper0_next_poll_at is not None
    with session_scope() as db:  # the first one ends: the second is submitted on its next step
        db.get(WorkerTask, first).status = "done"
    with session_scope() as db:
        assert linkedin_page.advance_scraper0_task(db, second, now=t0 + timedelta(seconds=4)) == "submitted"
    assert fake.submitted_actions == ["company_page_text"] * 2 and task(second).scraper0_job_id == second_job


def test_every_scraper0_request_of_a_step_carries_the_step_deadline(fake: FakeScraper0, monkeypatch: pytest.MonkeyPatch) -> None:
    from sales0.scraper.scraper0_client import Scraper0Client

    seen: list[tuple[str, float | None]] = []
    for name in ("find_runner", "submit", "job"):
        real = getattr(Scraper0Client, name)

        def spy(self, *args, _real=real, _name=name, deadline=None, **kw):  # noqa: ANN001, ANN202
            seen.append((_name, deadline))
            return _real(self, *args, deadline=deadline, **kw)

        monkeypatch.setattr(Scraper0Client, name, spy)
    fake.queue_job("company_page_text", fake.running())
    t0 = utcnow()
    before = time.monotonic()
    tid, _ = queue(make_prospect(website=None), t0)  # default deadline: now + SALES0_SCRAPER0_STEP_BUDGET_S
    with session_scope() as db:
        assert linkedin_page.advance_scraper0_task(db, tid, now=t0 + timedelta(seconds=2), deadline=before + 3.5) == "polled"
    budget = get_settings().scraper0_step_budget_s
    assert [n for n, _ in seen] == ["find_runner", "submit", "job"]
    assert all(d is not None for _, d in seen)
    assert before + budget - 1 <= seen[0][1] <= time.monotonic() + budget and seen[1][1] == seen[0][1]
    assert seen[2][1] == before + 3.5


def test_a_passed_deadline_sends_no_request_and_keeps_a_claimed_task(fake: FakeScraper0) -> None:
    t0 = utcnow()
    fake.queue_job("company_page_text", fake.running())
    tid, _ = queue(make_prospect(website=None), t0)
    sent = len(fake.requests)
    with session_scope() as db:
        assert linkedin_page.advance_scraper0_task(db, tid, now=t0 + timedelta(seconds=2), deadline=time.monotonic() - 1) == "waiting"
    assert len(fake.requests) == sent and task(tid).status == "claimed"


def test_the_lease_covers_the_step_budget_while_a_request_is_in_flight(fake: FakeScraper0) -> None:
    t0 = utcnow()
    fake.queue_job("company_page_text", fake.running())
    tid, _ = queue(make_prospect(website=None), t0)
    step_at = t0 + timedelta(seconds=2)
    leased: list[datetime | None] = []
    racing: list[str] = []

    def during_request(request: httpx.Request) -> None:  # another instance / tab tries the same task mid-request
        leased.append(task(tid).scraper0_next_poll_at)
        with session_scope() as other:
            racing.append(linkedin_page.advance_scraper0_task(other, tid, now=step_at + timedelta(seconds=5)))

    fake.on_request = during_request
    with session_scope() as db:
        assert linkedin_page.advance_scraper0_task(db, tid, now=step_at) == "polled"
    fake.on_request = None
    budget = get_settings().scraper0_step_budget_s
    assert racing == ["busy"] and len(fake.polls) == 1
    assert ensure_utc(leased[0]) >= step_at + timedelta(seconds=budget)
    after = ensure_utc(task(tid).scraper0_next_poll_at)  # released: the normal poll interval again
    assert after == step_at + timedelta(seconds=get_settings().scraper0_poll_s)


def test_the_interval_refusal_is_retried_at_most_five_times_then_fails_unclaimed(fake: FakeScraper0) -> None:
    t0 = utcnow()
    for _ in range(6):
        fake.on_submit("company_page_text", fake.v2_error(429, "runner_rate_limited", limit="interval", retry_after_s=20))
    tid, _ = queue(make_prospect(website=None), t0)
    at = t0
    for n in range(2, 6):
        at += timedelta(seconds=21)
        with session_scope() as db:
            assert linkedin_page.advance_scraper0_task(db, tid, now=at) == "waiting"
        assert task(tid).status == "queued" and task(tid).outcome == f"interval_{n}"
    with session_scope() as db:
        assert linkedin_page.advance_scraper0_task(db, tid, now=at + timedelta(seconds=21)) == "failed"
    row = task(tid)
    assert len(fake.submits) == 6 and (row.status, row.outcome, row.claimed_at, row.page_loads) == ("failed", "open_failed", None, 0)
    with session_scope() as db:
        assert linkedin_page.tasks_today(db, row.linkedin_account_id) == (0, 0)


def test_runner_needs_login_is_a_logout_stop_with_the_scraper0_login_fix(fake: FakeScraper0) -> None:
    t0 = utcnow()
    fake.queue_job("company_page_text", fake.failed("runner_needs_login", safety={"kind": "logout", "url": LI}))
    pid = make_prospect(website=None)
    tid, _ = queue(pid, t0)
    status(pid, t0 + timedelta(seconds=2))
    row = task(tid)
    fix = f"run `uv run scraper0 agent login linkedin-com` on {EMAIL}'s machine"
    assert (row.status, row.outcome) == ("failed", "safety_stop") and fix in row.error
    acc = account()
    assert acc.status == "needs_attention" and acc.safety_state == "logout"
    assert fix in (acc.last_error or "") and fix in (acc.last_stop_reason or "")


@pytest.mark.parametrize(("answer", "outcome", "words"), [
    ("busy", "open_failed", "still running"),
    ("cooldown", "refused", "is pausing"),
    ("daily", "open_failed", "Daily page-load limit"),
    ("unavailable", "open_failed", "runner is offline"),
])
def test_a_final_refusal_at_submit_never_counts_as_a_handed_out_task(fake: FakeScraper0, answer: str, outcome: str, words: str) -> None:
    t0 = utcnow()
    refusal = {
        "busy": fake.v2_error(503, "runner_busy"),
        "cooldown": fake.v2_error(429, "runner_rate_limited", limit="cooldown", cooldown_kind="captcha", retry_after_s=1800),
        "daily": fake.v2_error(429, "runner_rate_limited", limit="daily"),
        "unavailable": fake.v2_error(503, "runner_offline"),
    }[answer]
    if answer == "busy":
        fake.on_submit("company_page_text", refusal)  # the first busy waits; the second one is final
    fake.on_submit("company_page_text", refusal)
    tid, _ = queue(make_prospect(website=None), t0)
    if answer == "busy":
        with session_scope() as db:
            assert linkedin_page.advance_scraper0_task(db, tid, now=t0 + timedelta(seconds=31)) == "failed"
    row = task(tid)
    assert (row.status, row.outcome, row.claimed_at, row.page_loads) == ("failed", outcome, None, 0) and words in row.error
    with session_scope() as db:
        assert linkedin_page.tasks_today(db, row.linkedin_account_id) == (0, 0)
        assert runs.page_loads_today(db) == 0
        cooled = runs.safety_cooldown_until(db, t0 + timedelta(seconds=1))
    acc = account()
    if answer == "cooldown":  # the pause is stored on the account and refuses the next task before any request
        assert acc.scraper0_cooldown_until is not None and cooled is not None
        sent = len(fake.requests)
        nxt, _ = queue(make_prospect(name="Ravi Shah", company="Borealis Freight", website=None), t0 + timedelta(seconds=5))
        assert task(nxt).outcome == "refused" and len(fake.requests) == sent
    else:
        assert acc.scraper0_cooldown_until is None and cooled is None


def test_scraper0s_pause_at_the_pre_flight_refuses_the_task_and_is_stored(fake: FakeScraper0) -> None:
    t0 = utcnow()
    until = (t0 + timedelta(minutes=40)).replace(microsecond=0)
    fake.runners(fake.runner(email=EMAIL, cooldown={"kind": "checkpoint", "until": until.isoformat()}))
    tid, note = queue(make_prospect(website=None), t0)
    row = task(tid)
    assert (row.status, row.outcome, row.claimed_at) == ("failed", "refused", None)
    assert "is pausing" in row.error and "checkpoint" in row.error and "could not be read" in note
    assert fake.submitted_actions == []
    acc = account()
    assert acc.scraper0_cooldown_until is not None and abs((ensure_utc(acc.scraper0_cooldown_until) - until).total_seconds()) < 1
    with session_scope() as db:
        assert runs.safety_cooldown_until(db, t0 + timedelta(seconds=1)) is not None


def test_scraper0s_daily_page_load_cap_at_the_pre_flight_fails_the_task_before_any_read(fake: FakeScraper0) -> None:
    fake.runners(fake.runner(email=EMAIL, page_loads_today=150, page_loads_cap=150))
    tid, note = queue(make_prospect(website=None), utcnow())
    row = task(tid)
    assert (row.status, row.outcome, row.claimed_at, row.page_loads) == ("failed", "open_failed", None, 0)
    assert "daily page-load limit" in row.error and EMAIL in row.error and fake.submitted_actions == []
    assert account().status != "needs_attention"
