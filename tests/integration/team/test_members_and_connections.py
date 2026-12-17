"""Member seeding and per-member Gmail access through Zer0 (SMA-235)."""

from __future__ import annotations


import httpx
import pytest

from sales0.config import get_settings, reset_settings
from sales0.db.engine import session_scope
from sales0.errors import DomainError
from sales0.integrations.gmail.client import FakeGmailClient, RealGmailClient
from sales0.integrations.gmail.errors import GmailAuthError
from sales0.integrations.gmail.zer0 import Zer0TokenProvider
from sales0.services.team import connections, members

@pytest.fixture(autouse=True)
def _env(db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SALES0_SECRET_KEY", "test-secret-key-0123456789abcdef")
    monkeypatch.setenv("SALES0_ADMIN_EMAIL", " Boss@Team.Example ")
    reset_settings()


def _ann() -> int:
    with session_scope() as db:
        return members.add_member(db, "Ann", "Ann@Team.Example").id


def test_seed_admin_is_idempotent_and_lowercases() -> None:
    for _ in range(3):
        with session_scope() as db:
            members.seed_admin(db, get_settings())
    with session_scope() as db:
        rows = members.list_members(db)
    assert [(m.email, m.role, m.active, m.name) for m in rows] == [("boss@team.example", "admin", True, "Admin")]


def test_add_member_validates_and_rejects_duplicates() -> None:
    _ann()
    with session_scope() as db:
        with pytest.raises(DomainError) as dup:
            members.add_member(db, "Other", "ann@team.example")
        assert dup.value.code == "member_exists"
        with pytest.raises(DomainError):
            members.add_member(db, "Bad", "not-an-email")
        with pytest.raises(DomainError):
            members.add_member(db, " ", "x@y.example")


def test_cannot_deactivate_the_only_admin() -> None:
    with session_scope() as db:
        admin = members.seed_admin(db)
        with pytest.raises(DomainError) as exc:
            members.set_active(db, admin.id, False)
        assert exc.value.code == "last_admin"


def _zer0(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SALES0_ZER0_ISSUER", "https://zer0.example")
    monkeypatch.setenv("SALES0_ZER0_TENANT", "smalltech")
    monkeypatch.setenv("SALES0_ZER0_CLIENT_ID", "sales0")
    monkeypatch.setenv("SALES0_ZER0_CLIENT_SECRET", "s3cret")
    reset_settings()


def test_without_zer0_gmail_is_not_set_up() -> None:
    connections.reset_client_factory()
    ann = _ann()
    with session_scope() as db:
        view = connections.connection_status(db, ann)
    assert (view.status, view.usable) == ("not_connected", False)
    assert "Zer0" in (view.last_error or "")


def test_through_zer0_every_member_is_connected_and_borrows_their_own_mailbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connections.reset_client_factory()
    _zer0(monkeypatch)
    ann = _ann()

    with session_scope() as db:
        view = connections.connection_status(db, ann)
    assert (view.status, view.via_zer0, view.email, view.usable) == ("connected", True, "ann@team.example", True)

    client = connections.client_for_member(ann, http=httpx.Client())
    assert isinstance(client, RealGmailClient)
    assert isinstance(client.tokens, Zer0TokenProvider)
    assert client.tokens.email == "ann@team.example"


def test_client_factory_seam_and_identity_check() -> None:
    mid = _ann()
    connections.set_client_factory(lambda member_id, http: FakeGmailClient("ann@team.example"))
    try:
        client = connections.client_for_member(mid)
        assert connections.verify_client_identity(mid, client) == "ann@team.example"
        with pytest.raises(GmailAuthError):
            connections.verify_client_identity(mid, FakeGmailClient("mallory@team.example"))
    finally:
        connections.reset_client_factory()
