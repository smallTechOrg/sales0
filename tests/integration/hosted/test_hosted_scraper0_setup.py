"""Hosted Setup: each LinkedIn account is read through a person's scraper0 runner (SMA-187). The hosted app has no browser,
so there is no other choice, and the in-process browser actions are not shown.
No network: scraper0 is an in-memory httpx.MockTransport behind read_backend._transport."""

from __future__ import annotations

import re

import httpx
import pytest
from fastapi.testclient import TestClient

from sales0.config import get_settings, reset_settings
from sales0.services import linkedin_accounts, read_backend
from sales0.db.engine import session_scope
from tests.support.fake_zer0 import sign_in

KEY = "s0k_SENTINEL_never_render_me_0123456789"
EMAIL = "priya@acme.example"
HX = {"HX-Request": "true"}


def _runners(request: httpx.Request) -> httpx.Response:
    if request.method == "GET" and request.url.path == "/v1/runners":
        return httpx.Response(200, json={"ok": True, "data": [{
            "id": "run_1", "name": "Priya's Mac", "status": "online", "busy": False, "agent_version": "0.1.0",
            "account": {"email": EMAIL}, "sessions": {"linkedin-com": {"state": "ok"}},
            "pacing": {"linkedin-com": {"page_loads_today": 3, "page_loads_cap": 2000, "cooldown": None}},
            "last_seen_at": "2026-12-23T08:00:00+00:00",
        }]})
    return httpx.Response(404, json={"ok": False, "error": {"code": "not_found", "message": "unexpected"}})


@pytest.fixture
def scraper0_on(monkeypatch: pytest.MonkeyPatch, hosted_env) -> None:  # noqa: ANN001 - FakeZer0
    monkeypatch.setenv("SALES0_SCRAPER0_BASE_URL", "https://scraper0.example.test")
    monkeypatch.setenv("SALES0_SCRAPER0_API_KEY", KEY)
    monkeypatch.setenv("SALES0_SCRAPER0_MAX_RETRIES", "0")
    reset_settings()
    monkeypatch.setattr(read_backend, "_transport", httpx.MockTransport(_runners))


def _account_id() -> int:
    with session_scope() as db:
        accounts = linkedin_accounts.list_accounts(db)
        assert accounts, "hosted app has a default LinkedIn account"
        return accounts[0].id


def _admin(hosted: TestClient) -> TestClient:
    sign_in(hosted, hosted.zer0, get_settings().admin_email, role="admin")
    return hosted


def test_hosted_without_scraper0_says_what_is_missing(hosted: TestClient) -> None:
    html = _admin(hosted).get("/setup").text
    assert 'id="linkedin-accounts"' in html and "no scraper0 runner chosen" in html
    assert 'id="linkedin-card"' not in html and "laptop worker" not in html.lower()


def test_hosted_moves_an_account_to_scraper0_and_checks_it(scraper0_on: None, hosted: TestClient) -> None:
    html = _admin(hosted).get("/setup").text
    card = html[html.index('id="linkedin-accounts"'):]
    card = card[: card.index("</section>")]
    assert "https://scraper0.example.test/app/runners" in card  # where to install the runner app
    assert "Read through scraper0" in card and "<select" not in card  # no backend to choose between
    # browser-only actions are not offered when hosted
    assert 'id="paste-cookie"' not in html and "Add a LinkedIn account" not in html
    assert not re.search(r">Re-check |>Connect ", card)
    assert KEY not in html

    account_id = _account_id()
    resp = hosted.post(f"/setup/linkedin/accounts/{account_id}/reads",
                       data={"read_backend": "scraper0", "scraper0_run_as": EMAIL}, headers=HX)
    assert resp.status_code == 200, resp.text
    assert f"scraper0 runner of {EMAIL}" in resp.text and "Switch back" not in resp.text
    assert f'id="scraper0-check-{account_id}"' in resp.text

    check = hosted.post(f"/setup/linkedin/accounts/{account_id}/scraper0-check", headers=HX)
    assert check.status_code == 200, check.text
    assert 'data-state="ok"' in check.text


def test_hosted_refuses_to_move_an_account_to_a_browser_it_does_not_have(scraper0_on: None, hosted: TestClient) -> None:
    _admin(hosted)
    account_id = _account_id()
    with session_scope() as db:
        linkedin_accounts.set_read_backend(db, account_id, "scraper0", EMAIL)
    back = hosted.post(f"/setup/linkedin/accounts/{account_id}/reads", data={"read_backend": "browser"},
                       headers={"Accept": "application/json"})
    assert back.status_code == 409, back.text
    with session_scope() as db:
        assert linkedin_accounts.read_backend_of(db, account_id) == "scraper0"


def test_hosted_runs_says_whose_runner_reads_or_what_is_missing(scraper0_on: None, hosted: TestClient) -> None:
    before = _admin(hosted).get("/runs").text
    assert 'id="scraper0-idle-note"' not in before and "laptop worker" not in before.lower()
    account_id = _account_id()
    with session_scope() as db:
        linkedin_accounts.set_read_backend(db, account_id, "scraper0", EMAIL)
    after = hosted.get("/runs").text
    assert 'id="scraper0-idle-note"' in after and f"(for {EMAIL})" in after
