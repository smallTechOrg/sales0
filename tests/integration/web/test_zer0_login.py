""""Sign in with Google" via Zer0 (contract B) end to end against a local fake Zer0 issuer: the authorize redirect
(state, nonce, PKCE S256), the callback (state / nonce / PKCE / code-exchange failures), the member mapping by e-mail
(an existing person keeps their Gmail connection), viewer = read-only, no password login, allowed hosts."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from sales0.config import reset_settings
from sales0.db.engine import session_scope
from sales0.db.models import MemberSession, TeamMember
from sales0.integrations.gmail.auth import SCOPES, StoredToken
from sales0.services.team import accounts, connections
from sales0.web.app import create_app
from sales0.web.routes import zer0_auth
from tests.support.fake_zer0 import CLIENT_ID, CLIENT_SECRET, ISSUER, TENANT, FakeZer0

ZER0_ENV = {
    "SALES0_ZER0_ISSUER": ISSUER,
    "SALES0_ZER0_CLIENT_ID": CLIENT_ID,
    "SALES0_ZER0_CLIENT_SECRET": CLIENT_SECRET,
    "SALES0_ZER0_TENANT": TENANT,
}
PRIYA = "priya@smalltech.in"


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeZer0:
    f = FakeZer0()
    f.install(monkeypatch)
    return f


@pytest.fixture
def make_client(db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., TestClient]]:  # noqa: ARG001
    opened: list[TestClient] = []

    def _make(*, zer0: bool = True, base_url: str = "http://testserver", **env: str) -> TestClient:
        monkeypatch.setenv("SALES0_SECRET_KEY", "integration-test-secret")
        for key, value in (ZER0_ENV if zer0 else {}).items():
            monkeypatch.setenv(key, value)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        reset_settings()
        c = TestClient(create_app(), follow_redirects=False, base_url=base_url)
        c.__enter__()
        opened.append(c)
        return c

    yield _make
    for c in opened:
        c.__exit__(None, None, None)
    reset_settings()


def start(c: TestClient, next_: str = "/pipeline") -> str:
    r = c.get(f"/auth/zer0/start?next={next_}")
    assert r.status_code == 303, r.text
    assert zer0_auth.PENDING_COOKIE in r.headers.get("set-cookie", "")
    return r.headers["location"]


def sign_in(c: TestClient, fake: FakeZer0, next_: str = "/pipeline", **who) -> object:  # noqa: ANN003
    callback = fake.authorize(start(c, next_), **who)
    return c.get(callback)


def member_count() -> int:
    with session_scope() as db:
        return db.scalar(select(func.count(TeamMember.id)))


def member_by_email(email: str) -> TeamMember:
    with session_scope() as db:
        m = db.execute(select(TeamMember).where(TeamMember.email == email)).scalar_one()
        db.expunge(m)
        return m


# ---------------------------------------------------------------------- login page
def test_login_page_offers_only_google_via_zer0(make_client, fake: FakeZer0) -> None:  # noqa: ANN001, ARG001
    c = make_client()
    r = c.get("/inbox")
    assert r.status_code == 303 and r.headers["location"] == "/login?next=%2Finbox"
    page = c.get("/login?next=/inbox").text
    assert 'id="zer0-signin"' in page and "Sign in with Google" in page and 'href="/auth/zer0/start?next=/inbox"' in page
    assert 'id="login-form"' not in page and 'id="login-password"' not in page
    r = c.post("/login", data={"email": "admin@local.test", "password": "whatever-long"})
    assert r.status_code == 405  # there is no password login at all
    assert "sales0_session=" not in r.headers.get("set-cookie", "")


def test_without_zer0_settings_there_is_no_login(make_client) -> None:  # noqa: ANN001
    c = make_client(zer0=False, SALES0_APP_PASSWORD="ignored-old-setting")
    assert c.get("/login").status_code == 303  # local open mode: nothing to sign in to
    assert c.get("/auth/zer0/start").status_code == 404
    assert c.get("/auth/zer0/callback?code=x&state=y").status_code == 404


def test_full_sign_in_creates_own_session(make_client, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_client()
    location = start(c, "/pipeline?tab=leads")
    q = {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}
    assert location.startswith(f"{ISSUER}/authorize?")
    assert q["redirect_uri"] == "http://testserver/auth/zer0/callback" and q["tenant"] == TENANT
    assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) == 43 and q["state"] != q["nonce"]
    r = c.get(fake.authorize(location, roles=["editor"]))
    assert r.status_code == 303 and r.headers["location"] == "/pipeline?tab=leads"
    assert "sales0_session=" in r.headers["set-cookie"]
    # the code was exchanged with client_secret_basic and the PKCE verifier
    req = fake.token_requests[-1]
    assert req["authorization"].startswith("Basic ") and req["form"]["grant_type"] == "authorization_code"
    assert req["form"]["code_verifier"] and req["form"]["redirect_uri"] == "http://testserver/auth/zer0/callback"
    assert CLIENT_SECRET not in c.get("/inbox").text
    page = c.get("/inbox")
    assert page.status_code == 200 and 'id="logout"' in page.text and 'id="read-only-banner"' not in page.text
    m = member_by_email(PRIYA)
    assert (m.name, m.role, m.zer0_sub, m.zer0_tenant) == ("Priya Rao", "member", "u_8f3a01", TENANT)
    with session_scope() as db:
        assert db.scalar(select(MemberSession.zer0_role).where(MemberSession.member_id == m.id)) == "editor"
    # logout ends only sales0's session
    assert c.post("/logout").status_code == 303
    assert c.get("/inbox").status_code == 303


def test_start_asks_zer0_for_googles_account_chooser(make_client, fake: FakeZer0) -> None:  # noqa: ANN001
    """SMA-229: every Sign in with Google sends prompt=select_account; nothing else in the request changes."""
    c = make_client()
    location = start(c, "/pipeline")
    raw = parse_qs(urlsplit(location).query)
    assert raw["prompt"] == ["select_account"]  # exactly one, with exactly this value
    assert set(raw) == {
        "response_type", "client_id", "redirect_uri", "scope", "state", "nonce", "code_challenge",
        "code_challenge_method", "tenant", "prompt",
    }
    assert all(len(v) == 1 for v in raw.values())
    q = {k: v[0] for k, v in raw.items()}
    assert (q["response_type"], q["client_id"], q["scope"]) == ("code", CLIENT_ID, "openid email profile")
    assert q["redirect_uri"] == "http://testserver/auth/zer0/callback" and q["tenant"] == TENANT
    assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) == 43 and q["state"] != q["nonce"]
    # the full round trip still signs the person in
    r = c.get(fake.authorize(location, roles=["editor"]))
    assert r.status_code == 303 and r.headers["location"] == "/pipeline"
    assert "sales0_session=" in r.headers["set-cookie"]
    assert c.get("/inbox").status_code == 200
    # only the browser authorize request carries prompt: not the code exchange (token endpoint)
    assert fake.token_requests and all("prompt" not in req["form"] for req in fake.token_requests)
    # a later press asks again (every sign-in, not only the first)
    assert parse_qs(urlsplit(start(c)).query)["prompt"] == ["select_account"]


def test_second_sign_in_reuses_the_member(make_client, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_client()
    sign_in(c, fake)
    before = member_count()
    sign_in(c, fake, email="Priya@SmallTech.in")
    assert member_count() == before


def test_zer0_admin_becomes_sales0_admin(make_client, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_client()
    sign_in(c, fake, roles=["admin"], email="lead@smalltech.in", sub="u_lead")
    assert member_by_email("lead@smalltech.in").role == "admin"
    assert c.get("/users").status_code == 200


def test_state_mismatch_refused(make_client, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_client()
    callback = fake.authorize(start(c))
    forged = callback.replace("state=", "state=x")
    r = c.get(forged)
    assert r.status_code == 400 and "sales0_session=" not in r.headers.get("set-cookie", "")
    assert c.get(callback).status_code == 400  # the pending sign-in was consumed by the failure
    assert c.get("/inbox").status_code == 303


def test_callback_without_pending_cookie_refused(make_client, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_client()
    callback = fake.authorize(start(c))
    c.cookies.clear()
    r = c.get(callback)
    assert r.status_code == 400 and "took too long" in r.text


def test_nonce_mismatch_refused(make_client, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_client()
    fake.id_token_overrides = {"nonce": "someone-elses-nonce"}
    r = sign_in(c, fake)
    assert r.status_code == 400 and "nonce" in r.text and "sales0_session=" not in r.headers.get("set-cookie", "")


def test_pkce_verifier_must_match_the_challenge(make_client, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_client()
    callback = fake.authorize(start(c))
    code = parse_qs(urlsplit(callback).query)["code"][0]
    fake.codes[code]["code_challenge"] = "A" * 43  # Zer0 recorded a different challenge: the verifier will not match
    r = c.get(callback)
    assert r.status_code == 502 and "sales0_session=" not in r.headers.get("set-cookie", "")


def test_code_exchange_failure(make_client, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_client()
    fake.token_status = 500
    r = sign_in(c, fake)
    assert r.status_code == 502 and "Sign-in failed" in r.text and "sales0_session=" not in r.headers.get("set-cookie", "")
    fake.token_status = None
    callback = fake.authorize(start(c))
    code = parse_qs(urlsplit(callback).query)["code"][0]
    fake.codes.pop(code)  # used / expired code
    assert c.get(callback).status_code == 502


def test_id_token_checks(make_client, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_client()
    for overrides, status in (
        ({"aud": "tools0"}, 400), ({"iss": "https://evil.test"}, 400), ({"exp": 1, "iat": 0}, 400), ({"tenant": "othercorp"}, 403),
    ):
        fake.id_token_overrides = overrides
        r = sign_in(c, fake)
        assert r.status_code == status, overrides
        assert "sales0_session=" not in r.headers.get("set-cookie", "")
    assert member_count() <= 1  # nobody was created by a refused sign-in (only the seeded admin, if any)


def test_missing_role_and_unverified_email_refused(make_client, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_client()
    r = sign_in(c, fake, roles=[])
    assert r.status_code == 403 and "Ask a Zer0 admin" in r.text
    fake.id_token_overrides = {"email_verified": False}
    assert sign_in(c, fake).status_code == 403
    assert c.get("/inbox").status_code == 303


def test_provider_error_access_denied(make_client, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_client()
    location = start(c)
    state = parse_qs(urlsplit(location).query)["state"][0]
    r = c.get(f"/auth/zer0/callback?error=access_denied&state={state}")
    assert r.status_code == 403 and "Ask a Zer0 admin" in r.text


def test_offsite_next_is_dropped(make_client, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_client()
    r = sign_in(c, fake, next_="https://evil.example/x")
    assert r.status_code == 303 and r.headers["location"] == "/inbox"


# ---------------------------------------------------------------------- mapping + Gmail continuity
def _seed_password_member_with_gmail(email: str) -> int:
    """A member from the password era (no Zer0 identity yet) with a Gmail connection."""
    with session_scope() as db:
        m = TeamMember(name="Priya (old)", email=email, role="member", active=True)
        db.add(m)
        db.flush()
        token = StoredToken("cid", "csecret", "refresh-token-xyz", list(SCOPES), email=email)
        assert connections.store_token(db, m.id, token).status == "connected"
        return m.id


def test_same_email_keeps_member_and_gmail_connection(make_client, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_client()
    member_id = _seed_password_member_with_gmail(PRIYA)
    before = member_count()
    assert sign_in(c, fake, email="Priya@smalltech.in").status_code == 303
    assert member_count() == before  # mapped, not duplicated
    with session_scope() as db:
        m = db.get(TeamMember, member_id)
        assert (m.zer0_sub, m.zer0_tenant, m.name) == ("u_8f3a01", TENANT, "Priya (old)")
        view = connections.connection_status(db, member_id)
        assert view.status == "connected" and view.email == PRIYA
        assert connections.load_token(db, member_id).refresh_token == "refresh-token-xyz"
        sid_member = db.scalar(select(MemberSession.member_id).where(MemberSession.zer0_role.is_not(None)))
        assert sid_member == member_id  # the session (and so the acting member, Gmail sender) is that person
    team = c.get("/team").text
    assert PRIYA in team


def test_email_linked_to_another_zer0_user_is_refused(make_client, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_client()
    sign_in(c, fake, sub="u_first")
    c.cookies.clear()
    r = sign_in(c, fake, sub="u_impostor")
    assert r.status_code == 409


def test_deactivated_member_stays_out(make_client, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_client()
    with session_scope() as db:
        db.add(TeamMember(name="Gone", email="gone@smalltech.in", role="member", active=False))
    r = sign_in(c, fake, email="gone@smalltech.in", sub="u_gone")
    assert r.status_code == 403 and "deactivated" in r.text


def test_old_password_sessions_no_longer_work(make_client, fake: FakeZer0, monkeypatch) -> None:  # noqa: ANN001, ARG001
    member_id = _seed_password_member_with_gmail(PRIYA)
    c = make_client()
    from sales0.config import get_settings

    with session_scope() as db:
        m = db.get(TeamMember, member_id)
        sid, _ = accounts.create_session(db, m, get_settings(), remember=False)
    from sales0.services.team import crypto

    c.cookies.set("sales0_session", crypto.sign(sid, "session"))
    assert c.get("/inbox").status_code == 303


# ---------------------------------------------------------------------- viewer = read-only
def test_viewer_can_read_but_not_change(make_client, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_client()
    sign_in(c, fake, roles=["viewer"])
    page = c.get("/inbox")
    assert page.status_code == 200 and 'id="read-only-banner"' in page.text
    for path in ("/pipeline", "/companies", "/team"):
        assert c.get(path).status_code == 200, path
    r = c.post("/team/gmail/connect", headers={"Accept": "application/json"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "read_only"
    assert c.post("/logout").status_code == 303  # ending your own session is allowed


def test_editor_is_not_read_only(make_client, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_client()
    sign_in(c, fake, roles=["editor"])
    r = c.post("/team/gmail/connect")
    assert r.status_code == 303 and r.headers["location"] != "/login"  # reached the route (it answers with a redirect)


# ---------------------------------------------------------------------- hosts
def test_redirect_uri_uses_the_allowed_public_host(make_client, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_client(base_url="http://sales0.smalltech.in", SALES0_ALLOWED_HOSTS="sales0.smalltech.in")
    location = start(c)
    assert parse_qs(urlsplit(location).query)["redirect_uri"][0] == "https://sales0.smalltech.in/auth/zer0/callback"
    callback = fake.authorize(location)
    r = c.get(callback.replace("https://sales0.smalltech.in", "http://sales0.smalltech.in"))
    assert r.status_code == 303 and fake.token_requests[-1]["form"]["redirect_uri"] == "https://sales0.smalltech.in/auth/zer0/callback"


def test_unlisted_host_refused(make_client, fake: FakeZer0) -> None:  # noqa: ANN001, ARG001
    c = make_client(base_url="http://evil.example")
    assert c.get("/auth/zer0/start").status_code == 400
