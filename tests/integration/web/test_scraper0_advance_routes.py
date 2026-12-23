"""The hosted scraper0 step triggers (SMA-187 Phase 4; api.md -> ## scraper0 backend): ``POST /scraper0/advance`` (the
Runs page poller), ``POST /api/scraper0/tick`` (bearer), the Runs panel's note + poller, and the hosted watch guard.

No network: scraper0 is ``tests/support/fake_scraper0.py`` (in-memory transport)."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from html import unescape

import pytest
from fastapi.testclient import TestClient

from sales0.config import get_settings, reset_settings
from sales0.db.engine import session_scope
from sales0.db.models import LinkedInAccount
from sales0.jobs.runner import reset_runner
from sales0.services import linkedin_accounts
from sales0.web.app import create_app
from sales0.web.routes import worker_api
from tests.integration.web.conftest import make_run
from tests.integration.worker.conftest import BASE, hosted_env, llm  # noqa: F401 - fixtures
from tests.support.fake_scraper0 import SENTINEL_KEY, FakeScraper0, fake_scraper0  # noqa: F401 - fixture
from tests.support.fake_zer0 import FakeZer0, sign_in

TICK = "k" * 40
HX = {"HX-Request": "true"}
EMAIL = "asha@acme.example"


@pytest.fixture
def fake(fake_scraper0: FakeScraper0) -> FakeScraper0:  # noqa: F811 - configured: env (sentinel key), transport, no sleeps
    return fake_scraper0


@pytest.fixture
def hosted_app(db_url: str, hosted_env: FakeZer0, llm, fake: FakeScraper0, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:  # noqa: ANN001, F811
    monkeypatch.setenv("SALES0_SCRAPER0_TICK_TOKEN", TICK)
    reset_settings()
    app = create_app()
    app.dependency_overrides[worker_api.get_llm] = lambda: llm
    with TestClient(app, base_url=BASE) as client:
        client.zer0 = hosted_env  # type: ignore[attr-defined]
        yield client
    reset_runner()


@pytest.fixture
def admin(hosted_app: TestClient) -> TestClient:
    login = sign_in(hosted_app, hosted_app.zer0, get_settings().admin_email, role="admin")  # type: ignore[attr-defined]
    assert login.status_code == 303, login.text
    return hosted_app


def _default_reads_through_scraper0(email: str | None = EMAIL) -> int:
    with session_scope() as db:
        row = linkedin_accounts.ensure_default_account(db)
        row.read_backend = "scraper0"
        row.scraper0_run_as = email
        return row.id


def _default_id() -> int:
    with session_scope() as db:
        return linkedin_accounts.ensure_default_account(db).id


@dataclass(frozen=True)
class _Step:
    run_id: int | None
    task_id: int | None
    did: str


@dataclass(frozen=True)
class _Report:
    steps: list[_Step]
    elapsed_ms: int


def _stub_driver(monkeypatch: pytest.MonkeyPatch, report: _Report) -> list[dict]:
    from sales0.services import scraper0_driver

    calls: list[dict] = []

    def advance_due(db, **kwargs):  # noqa: ANN001, ANN003, ANN202
        calls.append(kwargs)
        return report

    monkeypatch.setattr(scraper0_driver, "advance_due", advance_due)
    return calls


# ---------------------------------------------------------------------- local mode: nothing to drive
def test_local_mode_answers_404_for_both_triggers(db_url: str, monkeypatch: pytest.MonkeyPatch, fake: FakeScraper0) -> None:
    monkeypatch.setenv("SALES0_SCRAPER0_TICK_TOKEN", TICK)
    reset_settings()
    with TestClient(create_app()) as client:
        assert client.post("/scraper0/advance", headers={"Accept": "application/json"}).status_code == 404
        resp = client.post("/api/scraper0/tick", headers={"Authorization": f"Bearer {TICK}"})
        assert resp.status_code == 404 and resp.json()["error"]["code"] == "not_found"
    reset_runner()
    assert fake.requests == []


# ---------------------------------------------------------------------- POST /api/scraper0/tick
def test_tick_is_404_without_a_token(db_url: str, hosted_env: FakeZer0, fake: FakeScraper0, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.delenv("SALES0_SCRAPER0_TICK_TOKEN", raising=False)
    reset_settings()
    with TestClient(create_app(), base_url=BASE) as client:
        resp = client.post("/api/scraper0/tick", headers={"Authorization": f"Bearer {TICK}"})
    reset_runner()
    assert resp.status_code == 404


@pytest.mark.parametrize("header", [None, "Bearer wrong-token", f"Basic {TICK}", f"Bearer {TICK}x"])
def test_tick_refuses_a_wrong_or_missing_token(hosted_app: TestClient, monkeypatch: pytest.MonkeyPatch, header: str | None) -> None:
    calls = _stub_driver(monkeypatch, _Report([], 0))
    resp = hosted_app.post("/api/scraper0/tick", headers={"Authorization": header} if header else {})
    assert resp.status_code == 401 and resp.json()["error"]["code"] == "unauthorized"
    assert calls == []


def test_tick_runs_one_bounded_advance_and_reports_it(hosted_app: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    steps = [_Step(None, None, "claimed"), _Step(7, None, "claimed"), _Step(7, None, "submitted"), _Step(None, 3, "polled"),
             _Step(9, None, "busy")]
    calls = _stub_driver(monkeypatch, _Report(steps, 412))
    resp = hosted_app.post("/api/scraper0/tick", headers={"Authorization": f"Bearer {TICK}"})  # no session cookie
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"ok": True, "data": {"replies_checked": True, "steps": 5, "claimed": 2, "runs": [7, 9], "tasks": [3], "elapsed_ms": 412}}
    assert resp.headers["cache-control"] == "no-store"
    assert calls == [{"budget_s": get_settings().scraper0_step_budget_s}]
    assert SENTINEL_KEY not in resp.text and TICK not in resp.text


def test_tick_with_the_real_driver_and_nothing_due_sends_nothing(hosted_app: TestClient, fake: FakeScraper0) -> None:
    resp = hosted_app.post("/api/scraper0/tick", headers={"Authorization": f"Bearer {TICK}"})
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["claimed"] == 0 and data["runs"] == [] and data["tasks"] == [] and data["elapsed_ms"] >= 0
    assert fake.requests == []


# ---------------------------------------------------------------------- POST /scraper0/advance
def test_advance_needs_a_signed_in_member(hosted_app: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _stub_driver(monkeypatch, _Report([], 0))
    resp = hosted_app.post("/scraper0/advance", headers=HX, follow_redirects=False)
    assert resp.status_code == 401 and resp.headers.get("hx-redirect") == "/login"
    assert calls == []


def test_advance_answers_204_with_the_htmx_event(admin: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _stub_driver(monkeypatch, _Report([_Step(4, None, "polled")], 30))
    resp = admin.post("/scraper0/advance", headers=HX)
    assert resp.status_code == 204 and resp.content == b""
    assert resp.headers["hx-trigger"] == "scraper0-advanced"
    assert calls == [{"budget_s": get_settings().scraper0_step_budget_s}]


def test_advance_claims_a_queued_scraper0_run_through_the_real_driver(admin: TestClient, fake: FakeScraper0) -> None:
    account_id = _default_reads_through_scraper0()
    run_id = make_run("queued", linkedin_account_id=account_id, keywords_planned=0)
    fake.runners(fake.runner(email=EMAIL))
    resp = admin.post("/scraper0/advance", headers=HX)
    assert resp.status_code == 204
    from sales0.db.models import ScrapeRun

    with session_scope() as db:
        run = db.get(ScrapeRun, run_id)
        assert run is not None and run.status != "queued"  # the driver claimed it (and may already have ended it)
    assert set(fake.submitted_actions) <= {"search_posts", "recent_activity", "company_page_text"}
    assert fake.cancels == []


# ---------------------------------------------------------------------- Runs panel
def test_runs_panel_shows_the_note_and_the_poller_for_a_scraper0_run(admin: TestClient) -> None:
    account_id = _default_reads_through_scraper0()
    run_id = make_run("queued", linkedin_account_id=account_id)
    for path in ("/runs", f"/runs/{run_id}/progress"):
        html = unescape(admin.get(path).text)
        assert 'id="scraper0-run-note"' in html, path
        assert f"Reading through scraper0 for {EMAIL}. This page keeps the run going while it is open." in html
        poll_s = get_settings().scraper0_poll_s
        assert (f'<div id="scraper0-advance" hidden hx-preserve="true" hx-post="/scraper0/advance" '
                f'hx-trigger="every {poll_s:g}s" hx-swap="none"></div>') in html, path
        assert "scraper0-advanced from:body" in html
        assert "Waiting for scraper0" in html and 'id="worker-offline-hint"' not in html
        assert SENTINEL_KEY not in html


def test_runs_panel_has_no_poller_for_a_browser_run_or_an_idle_page(admin: TestClient) -> None:
    html = unescape(admin.get("/runs").text)
    assert 'id="scraper0-advance"' not in html and 'id="scraper0-run-note"' not in html
    run_id = make_run("queued", linkedin_account_id=_default_id())
    html = unescape(admin.get(f"/runs/{run_id}/progress").text)
    assert 'id="scraper0-advance"' not in html and "Waiting for the laptop worker" in html


def test_runs_panel_driver_owned_run_without_an_email(admin: TestClient) -> None:
    account_id = _default_reads_through_scraper0(email=None)  # the seeded default account has no owner
    run_id = make_run("running", linkedin_account_id=account_id, worker_name="scraper0", keywords_planned=2)
    html = unescape(admin.get(f"/runs/{run_id}/progress").text)
    assert 'id="scraper0-advance"' in html
    assert "Reading through scraper0 for " in html


def test_runs_panel_omits_the_poller_for_a_read_only_viewer(hosted_app: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """api.md: the /scraper0/advance poller is for editors and admins; a viewer's page never posts it."""
    login = sign_in(hosted_app, hosted_app.zer0, "viewer@acme.example", role="viewer")  # type: ignore[attr-defined]
    assert login.status_code == 303, login.text
    account_id = _default_reads_through_scraper0()
    run_id = make_run("queued", linkedin_account_id=account_id)
    for path in ("/runs", f"/runs/{run_id}/progress"):
        html = unescape(hosted_app.get(path).text)
        assert 'id="scraper0-run-note"' in html, path
        assert "The run goes on while an editor or admin has the Runs page open." in html
        assert 'id="scraper0-advance"' not in html and 'hx-post="/scraper0/advance"' not in html, path
    calls = _stub_driver(monkeypatch, _Report([], 0))
    assert hosted_app.post("/scraper0/advance").status_code == 403  # read-only, and nothing advanced
    assert calls == []


# ---------------------------------------------------------------------- hosted prospect watch guard
class _Scheduler:
    defs = {"profile_watch": object()}

    def __init__(self) -> None:
        self.ran: list[str] = []

    def run_now(self, name: str):  # noqa: ANN201
        from sales0.jobs.scheduler import JobResult

        self.ran.append(name)
        return JobResult("ok", "queued")


def test_hosted_watch_is_refused_for_a_browser_account_and_allowed_for_scraper0(
    admin: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    scheduler = _Scheduler()
    monkeypatch.setattr("sales0.web.routes.schedule.get_scheduler", lambda: scheduler)
    _default_id()
    refused = admin.post("/schedule/profile_watch/run", headers={"Accept": "application/json"}, follow_redirects=False)
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "hosted_mode"
    assert scheduler.ran == []

    _default_reads_through_scraper0()
    allowed = admin.post("/schedule/profile_watch/run", follow_redirects=False)
    assert allowed.status_code == 303 and allowed.headers["location"] == "/schedule"
    assert scheduler.ran == ["profile_watch"]
    with session_scope() as db:
        assert db.get(LinkedInAccount, _default_id()).read_backend == "scraper0"


# ---------------------------------------------------------------------- the header light and the reply check
@pytest.fixture
def _no_light_cache() -> Iterator[None]:
    from sales0.services import scraper0_status

    scraper0_status._light_cache.clear()
    yield
    scraper0_status._light_cache.clear()


def _light(client: TestClient) -> str:
    return unescape(client.get("/_shell/status-light", headers=HX).text)


def test_the_header_shows_the_runner_not_the_laptop_worker(admin: TestClient, fake: FakeScraper0, _no_light_cache: None) -> None:
    assert "Worker offline" in _light(admin)  # read with a browser: the laptop worker is what matters
    _default_reads_through_scraper0()
    fake.runners(FakeScraper0.runner(email=EMAIL))
    before = len(fake.requests)
    page = unescape(admin.get("/runs").text)
    assert "Worker offline" not in page and "LinkedIn runner: checking" in page and ", load" in page
    assert len(fake.requests) == before  # a page never waits for scraper0
    light = _light(admin)
    assert "LinkedIn runner online" in light and "status-light--connected" in light and "every 60s" in light
    assert "LinkedIn runner online" in _light(admin) and len(fake.requests) == before + 1  # remembered for a while
    assert "LinkedIn runner online" in admin.get("/runs").text


@pytest.mark.parametrize(("runners", "label"), [
    ([FakeScraper0.runner(email=EMAIL, status="offline")], "LinkedIn runner offline"),
    ([FakeScraper0.runner(email=EMAIL, session="logged_out")], "LinkedIn runner signed out"),
    ([], "No LinkedIn runner paired"),
])
def test_the_light_says_what_is_wrong(admin: TestClient, fake: FakeScraper0, _no_light_cache: None, runners: list, label: str) -> None:
    _default_reads_through_scraper0()
    fake.runners(*runners)
    assert label in _light(admin)


def test_setup_says_the_laptop_worker_is_not_needed(admin: TestClient, fake: FakeScraper0, _no_light_cache: None) -> None:
    assert "worker-offline-hint" in admin.get("/setup/worker").text
    _default_reads_through_scraper0()
    card = admin.get("/setup/worker").text
    assert "Not used" in card and "worker-not-needed" in card and "worker-offline-hint" not in card


def test_the_tick_checks_replies_and_a_failure_does_not_fail_it(hosted_app: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from sales0.services import replies

    _stub_driver(monkeypatch, _Report(steps=[], elapsed_ms=10))
    budgets: list[float | None] = []

    def check(*, budget_s: float | None = None) -> dict:
        budgets.append(budget_s)
        return {"ran": True}

    monkeypatch.setattr(replies, "check_from_worker", check)
    tick = lambda: hosted_app.post("/api/scraper0/tick", headers={"Authorization": f"Bearer {TICK}"})  # noqa: E731
    assert tick().json()["data"]["replies_checked"] is True and budgets == [15.0]

    def broken(**_kw: object) -> dict:
        raise RuntimeError("Gmail is down")

    monkeypatch.setattr(replies, "check_from_worker", broken)
    resp = tick()
    assert resp.status_code == 200 and resp.json()["data"]["replies_checked"] is False
    _stub_driver(monkeypatch, _Report(steps=[], elapsed_ms=21_000))  # LinkedIn used this minute
    monkeypatch.setattr(replies, "check_from_worker", check)
    assert tick().json()["data"]["replies_checked"] is False and len(budgets) == 1


def test_the_header_no_longer_waits_for_the_worker_to_check_replies(hosted_app: TestClient) -> None:
    from sales0.services import replies

    with session_scope() as db:
        health = replies.poller_health(db)
    assert health.label == "Replies: check is late" and "worker" not in health.detail.lower()
