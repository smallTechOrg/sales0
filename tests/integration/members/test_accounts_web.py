"""Per-user accounts through the real app (sign-in is Google via Zer0 only, against a fake issuer): Users page,
roles, sessions, acting-as, open mode."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from sales0.db.engine import session_scope
from sales0.db.models import MemberSession, StatusHistory, TeamMember, TimelineEvent
from sales0.web import auth
from sales0.web.app import create_app
from tests.integration.members.conftest import ADMIN_EMAIL, activate, add_member, login
from tests.integration.web.conftest import make_enquiry, triaged

HX = {"HX-Request": "true"}


def _member_id(email: str) -> int:
    with session_scope() as db:
        return db.scalar(select(TeamMember.id).where(TeamMember.email == email))


# ---------------------------------------------------------------------- sign-in + sessions
def test_zer0_sign_in_matches_the_seeded_admin(admin: TestClient) -> None:
    with session_scope() as db:
        a = db.scalar(select(TeamMember).where(TeamMember.email == ADMIN_EMAIL))
        assert a.role == "admin" and a.name == "Boss Admin" and a.zer0_sub and a.password_hash is None
        assert a.last_login_at is not None
    page = admin.get("/inbox")
    assert 'id="whoami"' in page.text and "Boss Admin" in page.text and 'id="logout"' in page.text
    assert 'id="open-mode-banner"' not in page.text


def test_there_is_no_password_login(make_client: Callable[[], TestClient]) -> None:
    c = make_client()
    page = c.get("/login").text
    assert 'id="zer0-signin"' in page and 'id="login-form"' not in page and 'type="password"' not in page
    assert c.post("/login", data={"email": ADMIN_EMAIL, "password": "anything-long"}).status_code == 405
    for path in ("/set-password/abc", "/account/password"):
        assert c.get(path).status_code in (303, 404, 405)
    assert c.get("/inbox").status_code == 303


def test_session_cookie_flags(make_client: Callable[[], TestClient]) -> None:
    c = make_client()
    r = login(c, ADMIN_EMAIL)
    cookie = [h for h in r.headers.get_list("set-cookie") if h.startswith(f"{auth.COOKIE}=")][0].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert 14 * 86400 - 5 <= int(re.search(r"max-age=(\d+)", cookie).group(1)) <= 14 * 86400
    with session_scope() as db:
        rows = db.scalars(select(MemberSession)).all()
        assert [s.zer0_role for s in rows] == ["admin"]
        assert all(len(s.sid_hash) == 64 for s in rows)  # only hashes are stored


def test_session_rotates_and_old_cookie_expires_after_grace(admin: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    old = admin.cookies[auth.COOKIE]
    real = auth.now
    monkeypatch.setattr(auth, "now", lambda: real() + timedelta(minutes=20))
    r = admin.get("/inbox")
    assert r.status_code == 200 and f"{auth.COOKIE}=" in r.headers["set-cookie"]
    new = admin.cookies[auth.COOKIE]
    assert new != old
    # the previous id still works within the grace window, then not
    other = TestClient(admin.app, follow_redirects=False)
    other.cookies.set(auth.COOKIE, old)
    assert other.get("/inbox").status_code == 200
    monkeypatch.setattr(auth, "now", lambda: real() + timedelta(minutes=25))
    other2 = TestClient(admin.app, follow_redirects=False)
    other2.cookies.set(auth.COOKIE, old)
    assert other2.get("/inbox").status_code == 303


def test_session_expires(admin: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    real = auth.now
    monkeypatch.setattr(auth, "now", lambda: real() + timedelta(days=15))
    assert admin.get("/inbox").status_code == 303


def test_an_old_password_session_no_longer_works(admin: TestClient) -> None:
    with session_scope() as db:
        db.execute(MemberSession.__table__.update().values(zer0_role=None))  # as if started by the removed password form
    assert admin.get("/inbox").status_code == 303


def test_logout_revokes_the_server_side_session(admin: TestClient) -> None:
    stolen = admin.cookies[auth.COOKIE]
    assert admin.post("/logout").status_code == 303
    thief = TestClient(admin.app, follow_redirects=False)
    thief.cookies.set(auth.COOKIE, stolen)
    assert thief.get("/inbox").status_code == 303
    with session_scope() as db:
        assert db.scalar(select(func.count(MemberSession.id))) == 0


# ---------------------------------------------------------------------- users page
def test_users_page_admin_only_and_nav(admin: TestClient, make_client: Callable[[], TestClient]) -> None:
    assert 'href="/users"' in admin.get("/inbox").text
    email = add_member(admin, "Meera Member", "meera@acct.example")
    member = activate(make_client, email)
    assert 'href="/users"' not in member.get("/inbox").text
    assert member.get("/users").status_code == 403
    assert member.post("/users", data={"name": "X", "email": "x@acct.example"}).status_code == 403
    assert member.post("/team/members", data={"name": "X", "email": "x@acct.example"}).status_code == 403
    assert member.post(f"/users/{_member_id(ADMIN_EMAIL)}/active", data={"active": "0"}).status_code == 403


def test_users_page_has_no_password_column_or_reset(admin: TestClient) -> None:
    add_member(admin, "Meera Member", "meera@acct.example")
    page = admin.get("/users").text
    assert "Meera Member" in page and "<th>Password</th>" not in page
    assert "set-password" not in page.lower() and "Force reset" not in page
    assert admin.post(f"/users/{_member_id('meera@acct.example')}/reset").status_code == 404


def test_member_added_ahead_keeps_their_row_at_first_sign_in(admin: TestClient, make_client: Callable[[], TestClient]) -> None:
    add_member(admin, "Meera Member", "meera@acct.example")
    mid = _member_id("meera@acct.example")
    member = activate(make_client, "meera@acct.example")
    assert member.get("/inbox").status_code == 200
    with session_scope() as db:
        m = db.get(TeamMember, mid)
        assert m.zer0_sub and m.role == "member" and m.name == "Meera Member"


def test_deactivate_kills_session_and_blocks_sign_in(admin: TestClient, make_client: Callable[[], TestClient]) -> None:
    member = activate(make_client, add_member(admin, "Meera Member", "meera@acct.example"))
    mid = _member_id("meera@acct.example")
    assert member.get("/inbox").status_code == 200
    assert admin.post(f"/users/{mid}/active", data={"active": "0"}).status_code == 303
    assert member.get("/inbox").status_code == 303
    r = login(member, "meera@acct.example")
    assert r.status_code == 403 and "deactivated" in r.text
    with session_scope() as db:
        assert db.scalar(select(func.count(MemberSession.id)).where(MemberSession.member_id == mid)) == 0
    admin.post(f"/users/{mid}/active", data={"active": "1"})
    assert login(member, "meera@acct.example").status_code == 303


def test_last_admin_and_self_lockout_protection(admin: TestClient) -> None:
    me = _member_id(ADMIN_EMAIL)
    for path, data in ((f"/users/{me}/active", {"active": "0"}), (f"/users/{me}/role", {"role": "member"})):
        r = admin.post(path, data=data, headers={"Accept": "application/json"})
        assert r.status_code == 409, path
    assert admin.get("/inbox").status_code == 200
    add_member(admin, "Second Admin", "second@acct.example", "admin")
    sid = _member_id("second@acct.example")
    # still never yourself, even with another admin around
    assert admin.post(f"/users/{me}/active", data={"active": "0"}, headers={"Accept": "application/json"}).status_code == 409
    assert admin.post(f"/users/{sid}/role", data={"role": "member"}).status_code == 303  # demote the other: fine
    assert admin.post(f"/users/{sid}/role", data={"role": "admin"}).status_code == 303


def test_account_page_has_no_password_form(admin: TestClient) -> None:
    page = admin.get("/account").text
    assert "Boss Admin" in page and "Zer0" in page and 'type="password"' not in page
    assert admin.post("/account/password", data={"current": "x", "password": "y", "confirm": "y"}).status_code in (404, 405)


# ---------------------------------------------------------------------- acting as
def _seed_review_enquiry() -> int:
    return make_enquiry("P1", **triaged("genuine", "Looks real"))


def test_member_decision_is_attributed_and_timeline_shows_name(admin: TestClient, make_client: Callable[[], TestClient]) -> None:
    member = activate(make_client, add_member(admin, "Meera Member", "meera@acct.example"))
    mid = _member_id("meera@acct.example")
    eid = _seed_review_enquiry()
    r = member.post("/inbox/decide", data={"enquiry_ids": str(eid), "decision": "accept"})
    assert r.status_code == 303
    with session_scope() as db:
        hist = db.scalars(select(StatusHistory).where(StatusHistory.entity_id == eid)).all()
        assert hist and all(h.actor_user_id == mid for h in hist)
        from sales0.db.models import Enquiry

        e = db.get(Enquiry, eid)
        assert e.actor_user_id == mid and e.prospect_id
        company_id = e.company_id
        events = db.scalars(select(TimelineEvent).where(TimelineEvent.prospect_id == e.prospect_id)).all()
        assert events and any(t.actor == "Meera Member" and t.actor_member_id == mid for t in events)
    page = member.get(f"/companies/{company_id}")
    assert page.status_code == 200 and "Meera Member" in page.text


def test_non_admin_cannot_act_as_someone_else(admin: TestClient, make_client: Callable[[], TestClient]) -> None:
    member = activate(make_client, add_member(admin, "Meera Member", "meera@acct.example"))
    boss = _member_id(ADMIN_EMAIL)
    assert member.post("/team/acting", data={"member_id": str(boss), "next": "/inbox"}).status_code == 403
    # a forged / copied acting cookie is ignored for a non-admin
    from sales0.services.team import acting as acting_service

    member.cookies.set(acting_service.COOKIE_NAME, acting_service.cookie_value(boss), path="/")
    eid = _seed_review_enquiry()
    member.post("/inbox/decide", data={"enquiry_ids": str(eid), "decision": "accept"})
    with session_scope() as db:
        from sales0.db.models import Enquiry

        assert db.get(Enquiry, eid).actor_user_id == _member_id("meera@acct.example")
    assert 'id="acting-select"' not in member.get("/inbox").text


def test_admin_acting_as_records_both_users(admin: TestClient, make_client: Callable[[], TestClient]) -> None:
    add_member(admin, "Meera Member", "meera@acct.example")
    mid, boss = _member_id("meera@acct.example"), _member_id(ADMIN_EMAIL)
    assert 'id="acting-select"' in admin.get("/inbox").text
    assert admin.post("/team/acting", data={"member_id": str(mid), "next": "/inbox"}).status_code == 303
    eid = _seed_review_enquiry()
    admin.post("/inbox/decide", data={"enquiry_ids": str(eid), "decision": "accept"})
    with session_scope() as db:
        from sales0.db.models import Enquiry

        e = db.get(Enquiry, eid)
        assert e.actor_user_id == mid  # credit goes to the member acted as
        h = db.scalars(select(StatusHistory).where(StatusHistory.entity_id == eid, StatusHistory.field == "review_status")).one()
        assert "by Boss Admin" in (h.note or "")
        ev = db.scalars(select(TimelineEvent).where(TimelineEvent.prospect_id == e.prospect_id)).all()
        assert any(t.actor == "Boss Admin as Meera Member" and t.actor_member_id == mid and (t.data or {}).get("by_member_id") == boss for t in ev)
    # admin rights stay the real user's: still can open Users while acting as a plain member
    assert admin.get("/users").status_code == 200


# ---------------------------------------------------------------------- open mode
def test_open_mode_banner_and_no_login(db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ARG001
    from sales0.config import reset_settings

    reset_settings()
    with TestClient(create_app(), follow_redirects=False) as c:
        page = c.get("/inbox")
        assert page.status_code == 200
        assert 'id="open-mode-banner"' in page.text and "for local use on this machine only" in page.text
        assert 'id="logout"' not in page.text and 'id="acting-select"' in page.text
        assert c.get("/login").status_code == 303
        assert c.get("/users").status_code == 200
        assert c.get("/auth/zer0/start").status_code == 404


def test_startup_refuses_public_host_without_zer0_sign_in(db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ARG001
    from sales0.config import StartupError, check_startup, get_settings, reset_settings
    from tests.support.fake_zer0 import set_zer0_env

    monkeypatch.setenv("SALES0_ANTHROPIC_API_KEY", "k-test")
    reset_settings()
    public = get_settings().model_copy(update={"host": "0.0.0.0"})
    with pytest.raises(StartupError, match="SALES0_ZER0_ISSUER"):
        check_startup(public)
    set_zer0_env(monkeypatch)
    reset_settings()
    check_startup(get_settings().model_copy(update={"host": "0.0.0.0"}))
