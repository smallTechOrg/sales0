"""Hosted Setup: the LinkedIn accounts card appears beside the laptop worker card once scraper0 is configured, so an
admin can switch an account to its scraper0 runner (SMA-187). The in-process browser actions stay hidden when hosted.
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


def test_hosted_without_scraper0_shows_only_the_worker_card(hosted: TestClient) -> None:
    sign_in(hosted, hosted.zer0, get_settings().admin_email, role="admin")
    html = hosted.get("/setup").text
    assert 'id="worker-card"' in html
    assert 'id="linkedin-accounts"' not in html


def test_hosted_with_scraper0_switches_an_account_and_checks_it(scraper0_on: None, hosted: TestClient) -> None:
    sign_in(hosted, hosted.zer0, get_settings().admin_email, role="admin")
    html = hosted.get("/setup").text
    assert 'id="worker-card"' in html and 'id="linkedin-accounts"' in html
    assert "Reads through" in html and ">Laptop worker</option>" in html
    # browser-only actions are not offered when hosted
    assert 'id="paste-cookie"' not in html and "Add a LinkedIn account" not in html
    card = html[html.index('id="linkedin-accounts"'):]
    card = card[: card.index("</section>")]
    assert not re.search(r">Re-check |>Connect ", card)
    assert KEY not in html

    account_id = _account_id()
    resp = hosted.post(f"/setup/linkedin/accounts/{account_id}/reads",
                       data={"read_backend": "scraper0", "scraper0_run_as": EMAIL}, headers=HX)
    assert resp.status_code == 200, resp.text
    assert f"scraper0 runner of {EMAIL}" in resp.text
    assert f'id="scraper0-check-{account_id}"' in resp.text

    check = hosted.post(f"/setup/linkedin/accounts/{account_id}/scraper0-check", headers=HX)
    assert check.status_code == 200, check.text
    assert 'data-state="ok"' in check.text

    back = hosted.post(f"/setup/linkedin/accounts/{account_id}/reads", data={"read_backend": "browser"}, headers=HX)
    assert back.status_code == 200 and "reads LinkedIn with this app's browser again" in back.text.replace("&#39;", "'")


def test_hosted_runs_idle_copy_follows_the_default_accounts_backend(scraper0_on: None, hosted: TestClient) -> None:
    """Idle Runs panel: the laptop worker copy (and its offline hint) while the default account reads through the
    worker; the scraper0 runner copy once it reads through scraper0."""
    sign_in(hosted, hosted.zer0, get_settings().admin_email, role="admin")
    before = hosted.get("/runs").text
    assert "the laptop worker (<code>sales0 worker</code>)" in before
    assert 'id="scraper0-idle-note"' not in before

    account_id = _account_id()
    resp = hosted.post(f"/setup/linkedin/accounts/{account_id}/reads",
                       data={"read_backend": "scraper0", "scraper0_run_as": EMAIL}, headers=HX)
    assert resp.status_code == 200, resp.text
    after = hosted.get("/runs").text
    assert 'id="scraper0-idle-note"' in after and f"(for {EMAIL})" in after
    assert "laptop worker (<code>sales0 worker</code>)" not in after
    assert 'id="worker-offline-hint"' not in after
