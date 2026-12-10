"""The login gate end to end (TestClient, real app + migrated SQLite): "Sign in with Google" via Zer0 is the only
login (a fake issuer stands in for Zer0); without the Zer0 settings the app is in local open mode."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from sales0.config import reset_settings
from sales0.web import auth
from sales0.web.app import create_app
from tests.integration.web.conftest import HX
from tests.support.fake_zer0 import FakeZer0, set_zer0_env, sign_in

ADMIN_EMAIL = "admin@smalltech.in"
EVIL = "https://evil.example"


@pytest.fixture
def make_client(db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., TestClient]]:
    opened: list[TestClient] = []

    fake = FakeZer0()
    fake.install(monkeypatch)

    def _make(zer0: bool = True, **env: str) -> TestClient:
        if zer0:
            set_zer0_env(monkeypatch)
        monkeypatch.setenv("SALES0_SECRET_KEY", "integration-test-secret")
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        reset_settings()
        c = TestClient(create_app(), follow_redirects=False)
        c.zer0 = fake  # type: ignore[attr-defined]
        c.__enter__()
        opened.append(c)
        return c

    yield _make
    for c in opened:
        c.__exit__(None, None, None)
    reset_settings()


@pytest.fixture
def locked(make_client: Callable[..., TestClient]) -> TestClient:
    return make_client()


def _login(c: TestClient, next_: str = ""):  # noqa: ANN202
    """Sign in with Google via Zer0 as the seeded admin."""
    return sign_in(c, c.zer0, ADMIN_EMAIL, role="admin", next_=next_)  # type: ignore[attr-defined]


# ---------------------------------------------------------------------- gate
def test_page_redirects_to_login_with_next(locked: TestClient) -> None:
    r = locked.get("/inbox")
    assert r.status_code == 303 and r.headers["location"] == "/login?next=%2Finbox"
    r = locked.get("/inbox?tab=skipped&q=a b")
    assert r.status_code == 303
    assert r.headers["location"] == "/login?next=%2Finbox%3Ftab%3Dskipped%26q%3Da%2520b"


def test_login_page_renders_without_chrome(locked: TestClient) -> None:
    r = locked.get("/login?next=/pipeline")
    assert r.status_code == 200
    assert 'id="zer0-signin"' in r.text and 'href="/auth/zer0/start?next=/pipeline"' in r.text
    assert 'id="login-form"' not in r.text and 'type="password"' not in r.text
    assert "site-nav" not in r.text and 'id="logout"' not in r.text


def test_there_is_no_password_login(locked: TestClient) -> None:
    r = locked.post("/login", data={"email": ADMIN_EMAIL, "password": "anything-long"})
    assert r.status_code == 405 and "sales0_session=" not in r.headers.get("set-cookie", "")
    assert locked.get("/set-password/abc").status_code in (303, 404)
    assert locked.get("/static/js/show-password.js").status_code == 404


def test_sign_in_sets_cookie_and_next_works(locked: TestClient) -> None:
    r = _login(locked, next_="/pipeline?tab=leads")
    assert r.status_code == 303 and r.headers["location"] == "/pipeline?tab=leads"
    cookie = [h for h in r.headers.get_list("set-cookie") if h.startswith(f"{auth.COOKIE}=")][0].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    page = locked.get("/inbox")
    assert page.status_code == 200
    assert 'id="logout"' in page.text and 'action="/logout"' in page.text
    assert locked.get("/pipeline").status_code == 200


def test_default_next_is_inbox(locked: TestClient) -> None:
    assert _login(locked).headers["location"] == "/inbox"


@pytest.mark.parametrize("evil", ["https://evil.example", "//evil.example", "/\\evil.example", "javascript:alert(1)", "http:evil.example"])
def test_open_redirect_attempts_land_on_inbox(locked: TestClient, evil: str) -> None:
    r = _login(locked, next_=evil)
    assert r.status_code == 303 and r.headers["location"] == "/inbox"
    page = locked.get("/login", params={"next": evil})  # already logged in -> safe redirect
    assert page.status_code == 303 and page.headers["location"] == "/inbox"


def test_login_page_never_echoes_offsite_next(locked: TestClient) -> None:
    r = locked.get("/login", params={"next": "//evil.example"})
    assert "evil.example" not in r.text and 'next=/inbox"' in r.text
    r = locked.get("/login", params={"next": '/"><script>alert(1)</script>'})
    assert "<script>alert(1)" not in r.text


def test_logged_in_login_page_redirects(locked: TestClient) -> None:
    _login(locked)
    r = locked.get("/login?next=/runs")
    assert r.status_code == 303 and r.headers["location"] == "/runs"


# ---------------------------------------------------------------------- cookie validity
def test_tampered_cookie_rejected(locked: TestClient) -> None:
    _login(locked)
    value = locked.cookies[auth.COOKIE]
    locked.cookies.clear()
    locked.cookies.set(auth.COOKIE, value[:-2] + ("AA" if not value.endswith("AA") else "BB"))
    assert locked.get("/inbox").status_code == 303
    locked.cookies.set(auth.COOKIE, "v1:1:abc.def", path="/")
    assert locked.get("/inbox").status_code == 303


def test_expired_cookie_rejected(locked: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _login(locked)
    assert locked.get("/inbox").status_code == 200
    real = auth.now
    monkeypatch.setattr(auth, "now", lambda: real() + timedelta(days=15))
    r = locked.get("/inbox")
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


# ---------------------------------------------------------------------- logout
def test_logout_clears_cookie_and_keeps_acting_cookie(locked: TestClient) -> None:
    _login(locked)
    locked.cookies.set("sales0_acting", "1", path="/")
    r = locked.post("/logout")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert "sales0_session=" in r.headers["set-cookie"] and "max-age=0" in r.headers["set-cookie"].lower()
    assert locked.get("/inbox").status_code == 303
    assert locked.cookies.get("sales0_acting") == "1"


def test_logout_without_session_is_harmless(locked: TestClient) -> None:
    r = locked.post("/logout")
    assert r.status_code == 303 and r.headers["location"] == "/login"


# ---------------------------------------------------------------------- open paths and caller kinds
def test_health_and_static_open(locked: TestClient) -> None:
    assert locked.get("/api/health").status_code == 200
    assert locked.get("/static/css/app.css").status_code == 200


def test_standard_health_probe_is_public(make_client: Callable[..., TestClient]) -> None:
    """Agent standard: GET /health needs no login and says only status + the deployed version."""
    c = make_client(SALES0_VERSION="3f2c1a9")
    r = c.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok", "version": "3f2c1a9"}
    assert r.headers["cache-control"] == "no-store"


def test_the_health_page_moved_behind_the_login(locked: TestClient) -> None:
    assert locked.get("/status").status_code == 303  # the human Health page (was /health) still needs a login


def test_lookalike_paths_are_not_open(locked: TestClient) -> None:
    for path in ("/loginx", "/api/healthz", "/healthz", "/health/x", "/staticfoo"):
        assert locked.get(path).status_code in (303, 401), path


def test_htmx_gets_401_with_hx_redirect(locked: TestClient) -> None:
    r = locked.get("/inbox", headers=HX)
    assert r.status_code == 401 and r.headers["hx-redirect"] == "/login" and r.text == ""
    r = locked.post("/runs", headers=HX)
    assert r.status_code == 401 and r.headers["hx-redirect"] == "/login"


def test_json_callers_get_envelope(locked: TestClient) -> None:
    for r in (locked.get("/api/runs/1"), locked.get("/inbox", headers={"Accept": "application/json"})):
        assert r.status_code == 401
        assert r.json() == {"ok": False, "error": {"code": "unauthorized", "message": "Please log in."}}


def test_plain_form_post_redirects_to_login(locked: TestClient) -> None:
    r = locked.post("/keywords", data={"text": "x"})
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_logged_in_json_and_htmx_work(locked: TestClient) -> None:
    _login(locked)
    assert locked.get("/api/health").json()["ok"] is True
    assert locked.get("/runs", headers=HX).status_code == 200


def test_acting_as_selector_keeps_working(locked: TestClient) -> None:
    _login(locked)
    page = locked.get("/inbox")
    assert 'id="acting-as"' in page.text and 'id="logout"' in page.text
    r = locked.post("/team/acting", data={"member_id": "1", "next": "/inbox"})
    assert r.status_code == 303
    assert locked.get("/inbox").status_code == 200


def test_fixture_paths_gated_in_live_mode(locked: TestClient) -> None:
    # live mode never mounts the fixture LinkedIn, and the gate must not open the prefix either
    r = locked.get("/__fixtures/linkedin/feed/")
    assert r.status_code == 303


def test_fixture_paths_open_in_fixture_mode(make_client: Callable[..., TestClient]) -> None:
    c = make_client(SALES0_LINKEDIN_MODE="fixture")
    assert c.get("/__fixtures/linkedin/feed/").status_code != 303
    assert c.get("/inbox").status_code == 303


# ---------------------------------------------------------------------- CSRF
def test_cross_origin_logout_rejected(locked: TestClient) -> None:
    _login(locked)
    assert locked.post("/logout", headers={"Origin": EVIL}).status_code == 403
    assert locked.get("/inbox").status_code == 200


def test_same_origin_logout_allowed(locked: TestClient) -> None:
    from sales0.config import get_settings

    _login(locked)
    origin = f"http://127.0.0.1:{get_settings().port}"
    assert locked.post("/logout", headers={"Origin": origin, "Referer": f"{origin}/inbox"}).status_code == 303
    assert locked.get("/inbox").status_code == 303


def test_public_url_origin_accepted(make_client: Callable[..., TestClient]) -> None:
    c = make_client(SALES0_PUBLIC_URL="https://crm.example.com")
    c.base_url = "https://testserver"  # the Secure sign-in cookies only travel over https
    r = _login(c)
    assert r.status_code == 303
    assert "; secure" in [h for h in r.headers.get_list("set-cookie") if h.startswith(f"{auth.COOKIE}=")][0].lower()
    assert c.post("/logout", headers={"Origin": "https://other.example.com"}).status_code == 403
    assert c.post("/logout", headers={"Origin": "https://crm.example.com"}).status_code == 303


# ---------------------------------------------------------------------- no Zer0 settings: local open mode
def test_without_zer0_everything_open(make_client: Callable[..., TestClient]) -> None:
    c = make_client(zer0=False)
    for path in ("/inbox", "/runs", "/setup", "/pipeline", "/contacts"):
        assert c.get(path).status_code == 200, path
    assert c.get("/api/runs/1").status_code != 401
    r = c.get("/login")
    assert r.status_code == 303 and r.headers["location"] == "/app"
    assert c.get("/auth/zer0/start").status_code == 404
    page = c.get("/inbox")
    assert 'id="logout"' not in page.text
    assert c.get("/inbox", headers=HX).status_code == 200
