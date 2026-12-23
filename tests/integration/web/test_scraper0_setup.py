"""Setup -> LinkedIn accounts: the scraper0 row (SMA-187 Phase 4; capabilities/scraper0-backend.md -> Settings and UI).

"Reads through" + scraper0 email + Save, the not-configured note, Check scraper0 in every state, and the secret
rules: the API key is never rendered and Check scraper0 sends only ``GET /v1/runners`` (never a read action).
No network: scraper0 is an in-memory ``httpx.MockTransport`` behind ``read_backend._transport``."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from html import unescape
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from sales0.clock import utcnow
from sales0.config import get_settings, reset_settings
from sales0.db.engine import session_scope
from sales0.db.models import LinkedInAccount
from sales0.jobs.runner import reset_runner
from sales0.services import linkedin_accounts, read_backend
from sales0.web.app import create_app

HX = {"HX-Request": "true"}
JSON = {"Accept": "application/json"}  # DomainErrors answer {"ok": false, "error": {"code"}} with their status
SENTINEL_KEY = "s0k_SENTINEL_never_render_me_0123456789"
BASE_URL = "http://127.0.0.1:5999"
EMAIL = "priya@acme.example"


@dataclass
class FakeRunners:
    """``GET /v1/runners`` only; every request recorded (method, path, whether the key header matched)."""

    runners: list[dict[str, Any]] = field(default_factory=list)
    status: int = 200
    fail: Callable[[httpx.Request], None] | None = None
    requests: list[dict[str, Any]] = field(default_factory=list)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(
            {"method": request.method, "path": request.url.path, "key_ok": request.headers.get("x-api-key") == SENTINEL_KEY}
        )
        if self.fail is not None:
            self.fail(request)
        if request.method == "GET" and request.url.path == "/v1/runners":
            if self.status != 200:
                return httpx.Response(self.status, json={"ok": False, "error": {"code": "unauthorized", "message": "no"}})
            return httpx.Response(200, json={"ok": True, "data": self.runners})
        return httpx.Response(404, json={"ok": False, "error": {"code": "not_found", "message": "unexpected"}})


def runner(email: str = EMAIL, *, status: str = "online", session: str = "ok", loads: int = 123,
           cooldown: dict[str, str] | None = None, name: str = "Priya's Mac") -> dict[str, Any]:
    return {
        "id": "run_1", "name": name, "status": status, "busy": False, "agent_version": "0.4.0",
        "account": {"email": email},
        "sessions": {"linkedin-com": {"state": session}},
        "pacing": {"linkedin-com": {"page_loads_today": loads, "page_loads_cap": 2000, "cooldown": cooldown}},
        "last_seen_at": utcnow().isoformat(),
    }


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeRunners:
    fake = FakeRunners()
    monkeypatch.setattr(read_backend, "_transport", httpx.MockTransport(fake.handler))
    return fake


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SALES0_SCRAPER0_BASE_URL", BASE_URL)
    monkeypatch.setenv("SALES0_SCRAPER0_API_KEY", SENTINEL_KEY)
    monkeypatch.setenv("SALES0_SCRAPER0_MAX_RETRIES", "0")  # an unreachable scraper0 answers at once (no backoff sleeps)
    reset_settings()


@pytest.fixture
def app_client(db_url: str) -> Iterator[TestClient]:
    with TestClient(create_app()) as c:
        yield c
    reset_runner()


OWNER_EMAIL = "owner@acme.example"


def _new_account(label: str = "Priya", *, owner: bool = True) -> int:
    """A Chrome-window account; ``owner`` = owned by a member whose email is OWNER_EMAIL."""
    from sqlalchemy import select

    from sales0.db.models import TeamMember

    with session_scope() as db:
        linkedin_accounts.ensure_default_account(db)
        owner_id = None
        if owner:
            member = db.scalar(select(TeamMember).where(TeamMember.email == OWNER_EMAIL))
            if member is None:
                member = TeamMember(name="Owner", email=OWNER_EMAIL, role="member")
                db.add(member)
                db.flush()
            owner_id = member.id
        return linkedin_accounts.add_account(db, label, owner_member_id=owner_id, backend="folder").id


def _row(account_id: int) -> LinkedInAccount:
    with session_scope() as db:
        row = db.get(LinkedInAccount, account_id)
        assert row is not None
        db.expunge(row)
        return row


def _card(client: TestClient) -> str:
    resp = client.get("/setup/linkedin/accounts")
    assert resp.status_code == 200, resp.text
    return unescape(resp.text)


def _li(html: str, account_id: int) -> str:
    match = re.search(rf'<li class="row" id="linkedin-account-{account_id}".*?</li>', html, re.S)
    assert match, f"row {account_id} missing"
    return match.group(0)


def _switch(client: TestClient, account_id: int, backend: str, email: str = "", *, headers: dict[str, str] = HX) -> httpx.Response:
    data = {"read_backend": backend, "scraper0_run_as": email}
    return client.post(f"/setup/linkedin/accounts/{account_id}/reads", data=data, headers=headers)


def _check(client: TestClient, account_id: int) -> tuple[str, str]:
    resp = client.post(f"/setup/linkedin/accounts/{account_id}/scraper0-check", headers=HX)
    assert resp.status_code == 200, resp.text
    html = unescape(resp.text)
    state = re.search(rf'id="scraper0-status-{account_id}"[^>]*data-state="([a-z_]+)"', html)
    assert state, html
    return state.group(1), html


# ---------------------------------------------------------------------- not configured
def test_not_configured_shows_the_note_and_refuses_scraper0(app_client: TestClient, fake: FakeRunners) -> None:
    account_id = _new_account()
    row = _li(_card(app_client), account_id)
    assert f'id="scraper0-off-{account_id}"' in row
    assert "scraper0 not configured (SALES0_SCRAPER0_BASE_URL, SALES0_SCRAPER0_API_KEY)" in row
    assert f'id="reads-{account_id}"' not in row and "Check scraper0" not in row
    assert "Connect Priya" in row  # browser actions unchanged

    resp = _switch(app_client, account_id, "scraper0", EMAIL, headers=JSON)
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "scraper0_not_configured"
    assert _row(account_id).read_backend == "browser"
    state, html = _check(app_client, account_id)
    assert state == "not_configured" and "scraper0 not configured" in html
    assert fake.requests == []  # nothing was sent anywhere


# ---------------------------------------------------------------------- switching
def test_switch_to_scraper0_and_back_keeps_the_browser_session(app_client: TestClient, configured: None, fake: FakeRunners) -> None:
    account_id = _new_account()
    profile_dir = _row(account_id).profile_dirname
    assert profile_dir  # the Chrome-window account's profile folder
    before = _li(_card(app_client), account_id)
    assert f'<select class="select" id="reads-{account_id}" name="read_backend">' in before
    assert '<option value="browser" selected>' in before and f'id="reads-email-{account_id}"' in before
    assert f'id="scraper0-off-{account_id}"' not in before

    resp = _switch(app_client, account_id, "scraper0", "  Priya@ACME.example ")
    assert resp.status_code == 200, resp.text
    html = unescape(resp.text)
    assert "now reads LinkedIn through the scraper0 runner of priya@acme.example" in html  # the toast
    row = _li(html, account_id)
    assert '<option value="scraper0" selected>' in row
    assert 'value="priya@acme.example"' in row and "scraper0 runner of priya@acme.example" in row
    assert f'id="scraper0-check-{account_id}"' in row and f'id="scraper0-status-{account_id}"' in row
    assert "Connect Priya" not in row and "Re-check Priya" not in row  # browser actions hidden
    cookie_select = html.split('id="cookie-account"', 1)[1].split("</select>", 1)[0]
    assert f'value="{account_id}"' not in cookie_select
    stored = _row(account_id)
    assert (stored.read_backend, stored.scraper0_run_as) == ("scraper0", "priya@acme.example")
    assert stored.profile_dirname == profile_dir  # nothing erased by the switch

    back = _switch(app_client, account_id, "browser")
    assert back.status_code == 200
    row = _li(unescape(back.text), account_id)
    assert "reads LinkedIn with this app's browser again" in unescape(back.text)
    assert '<option value="browser" selected>' in row and "Connect Priya" in row and "Check scraper0" not in row
    stored = _row(account_id)
    assert stored.read_backend == "browser" and stored.profile_dirname == profile_dir
    assert SENTINEL_KEY not in before + html + back.text
    assert fake.requests == []  # a switch never calls scraper0


def test_owner_email_is_the_default_and_the_placeholder(app_client: TestClient, configured: None, fake: FakeRunners) -> None:
    account_id = _new_account()
    assert _switch(app_client, account_id, "scraper0").status_code == 200  # no explicit email: the owner's is used
    row = _li(_card(app_client), account_id)
    assert f'placeholder="{OWNER_EMAIL}"' in row and f'id="reads-email-{account_id}"' in row
    assert f"scraper0 runner of {OWNER_EMAIL}" in row
    with session_scope() as db:
        assert linkedin_accounts.scraper0_run_as(db, account_id) == OWNER_EMAIL
    assert _row(account_id).scraper0_run_as is None


@pytest.mark.parametrize(
    ("backend", "email", "code"),
    [("chrome", "", "read_backend_invalid"), ("scraper0", "not-an-email", "field_invalid"), ("", "", "read_backend_invalid")],
)
def test_invalid_reads_form_is_refused(app_client: TestClient, configured: None, backend: str, email: str, code: str) -> None:
    account_id = _new_account()
    resp = _switch(app_client, account_id, backend, email, headers=JSON)
    assert resp.status_code == 400 and resp.json()["error"]["code"] == code
    assert _row(account_id).read_backend == "browser"


def test_scraper0_without_any_email_is_refused(app_client: TestClient, configured: None) -> None:
    account_id = _new_account("Nobody", owner=False)
    resp = _switch(app_client, account_id, "scraper0", headers=JSON)
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "scraper0_email_missing"  # api.md: a state precondition, like scraper0_not_configured
    toast = _switch(app_client, account_id, "scraper0")  # htmx: the message as a toast, the card untouched
    assert "Set the scraper0 email" in unescape(toast.text)
    assert _row(account_id).read_backend == "browser"


def test_default_account_on_scraper0_hides_connect_and_recheck_on_the_connection_card(
    app_client: TestClient, configured: None, fake: FakeRunners
) -> None:
    """ui.md: for a scraper0 row Connect / Re-check are not rendered. The default account's buttons live on the
    LinkedIn connection card, so that card hides them too (page render, status poll) and points at Check scraper0."""
    with session_scope() as db:
        default_id = linkedin_accounts.ensure_default_account(db).id
    before = unescape(app_client.get("/setup").text)
    assert 'id="connect-linkedin"' in before and 'id="check-linkedin"' in before
    assert 'id="linkedin-card-scraper0"' not in before

    assert _switch(app_client, default_id, "scraper0", EMAIL).status_code == 200
    page = unescape(app_client.get("/setup").text)
    card = page.split('id="linkedin-card"', 1)[1].split("</section>", 1)[0]
    assert 'id="connect-linkedin"' not in card and 'id="check-linkedin"' not in card
    assert 'id="linkedin-card-scraper0"' in card and f"scraper0 runner of {EMAIL}" in card
    assert f'id="scraper0-check-{default_id}"' in page  # the replacement action, on the default's accounts row
    polled = unescape(app_client.get("/setup/linkedin/status").text)
    assert 'id="connect-linkedin"' not in polled and 'id="linkedin-card-scraper0"' in polled
    assert SENTINEL_KEY not in page + polled

    assert _switch(app_client, default_id, "browser").status_code == 200
    again = unescape(app_client.get("/setup/linkedin/status").text)
    assert 'id="connect-linkedin"' in again and 'id="check-linkedin"' in again and "linkedin-card-scraper0" not in again
    assert fake.requests == []


# ---------------------------------------------------------------------- Check scraper0
def _scraper0_account(client: TestClient) -> int:
    account_id = _new_account()
    assert _switch(client, account_id, "scraper0", EMAIL).status_code == 200
    return account_id


def test_check_ok_marks_connected_and_shows_the_runner_line(app_client: TestClient, configured: None, fake: FakeRunners) -> None:
    account_id = _scraper0_account(app_client)
    fake.runners = [runner("other@acme.example", name="Other"), runner(EMAIL.upper())]
    state, html = _check(app_client, account_id)
    assert state == "ok"
    assert "Runner 'Priya's Mac' online · LinkedIn signed in · 123 / 2000 page loads today" in html
    assert "badge--genuine" in html
    assert _row(account_id).status == "connected"
    assert [(r["method"], r["path"]) for r in fake.requests] == [("GET", "/v1/runners")]  # never a read action
    assert all(r["key_ok"] for r in fake.requests)
    assert SENTINEL_KEY not in html


def test_check_paused_stores_the_pause_and_a_later_clear_check_clears_only_it(
    app_client: TestClient, configured: None, fake: FakeRunners
) -> None:
    account_id = _scraper0_account(app_client)
    own_cooldown = utcnow() + timedelta(minutes=45)
    with session_scope() as db:
        db.get(LinkedInAccount, account_id).cooldown_until = own_cooldown  # sales0's own cool-down
    until = (utcnow() + timedelta(minutes=30)).replace(microsecond=0)
    fake.runners = [runner(cooldown={"kind": "captcha", "until": until.isoformat()})]
    state, html = _check(app_client, account_id)
    assert state == "paused" and "badge--warn" in html
    assert re.search(r"LinkedIn signed in · 123 / 2000 page loads today · paused until \d\d:\d\d( tomorrow)? \(captcha\)", html), html
    stored = _row(account_id)
    assert stored.scraper0_cooldown_kind == "captcha" and stored.scraper0_cooldown_until is not None
    assert abs((stored.scraper0_cooldown_until.replace(tzinfo=until.tzinfo) - until).total_seconds()) < 1
    assert f'id="scraper0-pause-{account_id}"' in _li(_card(app_client), account_id)

    fake.runners = [runner()]
    assert _check(app_client, account_id)[0] == "ok"
    stored = _row(account_id)
    assert stored.scraper0_cooldown_until is None and stored.scraper0_cooldown_kind is None
    assert stored.cooldown_until is not None  # sales0's own cool-down is never cleared by a check


@pytest.mark.parametrize(
    ("runners", "state", "needle", "badge"),
    [
        ([runner(status="offline")], "offline", "Runner 'Priya's Mac' offline - open the scraper0 runner app", "badge--discard"),
        ([], "not_paired", "No scraper0 runner is paired for priya@acme.example", "badge--discard"),
        ([runner("someone@else.example")], "not_paired", "pair the scraper0 runner app", "badge--discard"),
    ],
)
def test_check_offline_and_not_paired(
    app_client: TestClient, configured: None, fake: FakeRunners, runners: list, state: str, needle: str, badge: str
) -> None:
    account_id = _scraper0_account(app_client)
    status_before = _row(account_id).status
    fake.runners = runners
    got, html = _check(app_client, account_id)
    assert got == state and needle in html and badge in html
    assert _row(account_id).status == status_before


def test_check_signed_out_marks_not_connected_with_the_login_command(
    app_client: TestClient, configured: None, fake: FakeRunners
) -> None:
    account_id = _scraper0_account(app_client)
    with session_scope() as db:
        linkedin_accounts.mark_connected(db, account_id)
    fake.runners = [runner(session="expired")]
    state, html = _check(app_client, account_id)
    assert state == "signed_out" and "badge--warn" in html
    assert "LinkedIn signed out - press Sign in in the scraper0 runner app on priya@acme.example's machine" in html
    stored = _row(account_id)
    assert stored.status == "not_connected" and "Sign in in the scraper0 runner app" in (stored.last_error or "")


def test_check_unreachable_and_refused_key(app_client: TestClient, configured: None, fake: FakeRunners) -> None:
    account_id = _scraper0_account(app_client)

    def down(_request: httpx.Request) -> None:
        raise httpx.ConnectError("connection refused")

    fake.fail = down
    state, html = _check(app_client, account_id)
    assert state == "unreachable" and "did not answer" in html and "badge--discard" in html

    fake.fail, fake.status = None, 401
    state, html = _check(app_client, account_id)
    assert state == "unreachable" and "scraper0 refused SALES0_SCRAPER0_API_KEY" in html
    assert SENTINEL_KEY not in html


def test_check_without_an_email(app_client: TestClient, configured: None, fake: FakeRunners) -> None:
    account_id = _new_account("Nobody", owner=False)
    with session_scope() as db:  # a scraper0 account whose email went away (e.g. its owner lost theirs)
        db.get(LinkedInAccount, account_id).read_backend = "scraper0"
    state, html = _check(app_client, account_id)
    assert state == "no_email" and "Set the scraper0 email" in html
    assert fake.requests == []


def test_check_on_a_browser_account_is_refused_and_sends_nothing(
    app_client: TestClient, configured: None, fake: FakeRunners
) -> None:
    account_id = _new_account()
    resp = app_client.post(f"/setup/linkedin/accounts/{account_id}/scraper0-check", headers=JSON)
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "account_reads_through_browser"
    toast = app_client.post(f"/setup/linkedin/accounts/{account_id}/scraper0-check", headers=HX)
    assert "switch Reads through to scraper0 first" in unescape(toast.text)  # htmx: the error toast
    assert _row(account_id).status != "connected"
    assert fake.requests == []


def test_check_on_a_disabled_scraper0_account_is_refused_and_sends_nothing(
    app_client: TestClient, configured: None, fake: FakeRunners
) -> None:
    account_id = _scraper0_account(app_client)
    with session_scope() as db:
        linkedin_accounts.disable_account(db, account_id)
    resp = app_client.post(f"/setup/linkedin/accounts/{account_id}/scraper0-check", headers=JSON)
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "account_disabled"
    assert fake.requests == []


@pytest.mark.parametrize("path", ["/setup/linkedin/connect", "/setup/linkedin/check"])
def test_connection_card_connect_and_recheck_are_refused_server_side_for_a_scraper0_default(
    app_client: TestClient, configured: None, fake: FakeRunners, path: str
) -> None:
    """The card hides the two buttons for a scraper0 default account; a hand-made POST is refused too (409)."""
    from sales0.jobs.runner import get_runner

    with session_scope() as db:
        default_id = linkedin_accounts.ensure_default_account(db).id
    assert _switch(app_client, default_id, "scraper0", EMAIL).status_code == 200
    resp = app_client.post(path, headers=JSON)
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "account_reads_through_scraper0"
    toast = app_client.post(path, headers=HX)
    assert "use Check scraper0" in unescape(toast.text)  # htmx: the error toast
    assert get_runner().busy() is None  # no Connect / Re-check job was started
    assert fake.requests == []


def test_check_unknown_account_is_404(app_client: TestClient, configured: None, fake: FakeRunners) -> None:
    resp = app_client.post("/setup/linkedin/accounts/999999/scraper0-check", headers=JSON)
    assert resp.status_code == 404
    assert fake.requests == []


def test_setup_page_never_renders_the_key(app_client: TestClient, configured: None, fake: FakeRunners) -> None:
    account_id = _scraper0_account(app_client)
    page = app_client.get("/setup")
    assert page.status_code == 200
    assert f'id="scraper0-check-{account_id}"' in page.text
    assert SENTINEL_KEY not in page.text
    assert get_settings().scraper0_api_key_value == SENTINEL_KEY  # the sentinel really was configured


# ---------------------------------------------------------------------- never stuck / no cookie on scraper0
def _force_scraper0(account_id: int, email: str = EMAIL) -> None:
    """Put a row on scraper0 directly (as if scraper0 was configured when it switched, then removed)."""
    with session_scope() as db:
        row = db.get(LinkedInAccount, account_id)
        assert row is not None
        row.read_backend, row.scraper0_run_as = "scraper0", email


def test_unconfigured_scraper0_account_can_still_switch_back_to_the_browser(
    app_client: TestClient, fake: FakeRunners
) -> None:
    """scraper0 config removed after the switch: the row offers "Switch back to this app's browser" and it works;
    switching TO scraper0 stays unavailable (no select, refused server-side)."""
    assert not get_settings().scraper0_configured
    account_id = _new_account()
    _force_scraper0(account_id)
    row = _li(_card(app_client), account_id)
    assert f'id="scraper0-off-{account_id}"' in row
    assert f'id="reads-browser-{account_id}"' in row and "Switch back to this app's browser" in row
    assert '<input type="hidden" name="read_backend" value="browser">' in row
    assert f'id="reads-{account_id}"' not in row  # no "Reads through" select: scraper0 cannot be chosen
    assert "Connect Priya" not in row and "Re-check Priya" not in row  # still a scraper0 row until switched back

    back = _switch(app_client, account_id, "browser")
    assert back.status_code == 200, back.text
    html = unescape(back.text)
    assert "reads LinkedIn with this app's browser again" in html
    row = _li(html, account_id)
    assert "Connect Priya" in row and "Re-check Priya" in row
    assert f'id="reads-browser-{account_id}"' not in row  # a browser row gets no switch-back control
    assert _row(account_id).read_backend == "browser"

    again = _switch(app_client, account_id, "scraper0", EMAIL, headers=JSON)
    assert again.status_code == 409 and again.json()["error"]["code"] == "scraper0_not_configured"
    assert _row(account_id).read_backend == "browser"
    assert fake.requests == []


def test_pasting_a_cookie_onto_a_scraper0_account_is_refused_and_stores_nothing(
    app_client: TestClient, configured: None, fake: FakeRunners, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sales0.jobs.runner import get_runner

    monkeypatch.setenv("SALES0_SECRET_KEY", "test-secret-key-for-cookie-paste-0123456789")
    reset_settings()
    with session_scope() as db:
        linkedin_accounts.ensure_default_account(db)
        account_id = linkedin_accounts.add_account(db, "Server", backend="db").id
    _force_scraper0(account_id)
    before = _row(account_id)
    data = {"cookie": "AQEDAR-fake-li-at-value-0123456789", "label": "", "account_id": str(account_id)}
    resp = app_client.post("/setup/linkedin/cookie", data=data, headers=JSON)
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "account_reads_through_scraper0"
    toast = app_client.post("/setup/linkedin/cookie", data=data, headers=HX)
    assert "use Check scraper0" in unescape(toast.text)
    after = _row(account_id)
    assert after.session_state == before.session_state  # nothing stored
    assert (after.status, after.read_backend) == (before.status, "scraper0")
    assert get_runner().busy() is None  # no check job started
    assert fake.requests == []
