"""Accounts fixtures: an app with Zer0 sign-in (the only login) against a fake issuer, helpers to sign members in."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from sales0.config import reset_settings
from sales0.db.engine import session_scope
from sales0.db.models import TeamMember
from sales0.web.app import create_app
from tests.support.fake_zer0 import FakeZer0, set_zer0_env, sign_in

ADMIN_EMAIL = "boss@acct.example"


@pytest.fixture
def env(db_url: str, monkeypatch: pytest.MonkeyPatch) -> FakeZer0:  # noqa: ARG001
    """The app's settings plus a fake Zer0 issuer (returned; each client made by ``make_client`` carries it)."""
    fake = FakeZer0()
    fake.install(monkeypatch)
    set_zer0_env(monkeypatch)
    monkeypatch.setenv("SALES0_ADMIN_EMAIL", ADMIN_EMAIL)
    monkeypatch.setenv("SALES0_ADMIN_NAME", "Boss Admin")
    monkeypatch.setenv("SALES0_SECRET_KEY", "accounts-test-secret")
    reset_settings()
    return fake


@pytest.fixture
def make_client(env: FakeZer0) -> Iterator[Callable[[], TestClient]]:
    opened: list[TestClient] = []

    def _make() -> TestClient:
        c = TestClient(create_app(), follow_redirects=False)
        c.zer0 = env  # type: ignore[attr-defined] - the fake issuer, for login()
        c.__enter__()
        opened.append(c)
        return c

    yield _make
    for c in opened:
        c.__exit__(None, None, None)
    reset_settings()


def _zer0_role(email: str) -> str:
    """The Zer0 role that keeps the member's current sales0 role (admin -> admin, otherwise editor)."""
    with session_scope() as db:
        member = db.execute(select(TeamMember).where(TeamMember.email == email)).scalar_one_or_none()
        return "admin" if member is not None and member.role == "admin" else "editor"


def login(c: TestClient, email: str, role: str | None = None):  # noqa: ANN201
    """Sign ``c`` in with Google via Zer0 as ``email`` (Zer0 role: ``role``, else the one matching the member)."""
    return sign_in(c, c.zer0, email, role=role or _zer0_role(email))  # type: ignore[attr-defined]


@pytest.fixture
def admin(make_client: Callable[[], TestClient]) -> TestClient:
    c = make_client()
    assert login(c, ADMIN_EMAIL, "admin").status_code == 303
    return c


def add_member(admin_client: TestClient, name: str, email: str, role: str = "member") -> str:
    """Add via the Users page (ahead of the first sign-in); returns the e-mail address."""
    r = admin_client.post("/users", data={"name": name, "email": email, "role": role})
    assert r.status_code == 303, r.text
    return email


def activate(make_client: Callable[[], TestClient], email: str, role: str | None = None) -> TestClient:
    """A fresh browser signed in with Google via Zer0 as ``email``."""
    c = make_client()
    r = login(c, email, role)
    assert r.status_code == 303, r.text
    return c
