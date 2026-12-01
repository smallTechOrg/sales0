"""SALES0_SECRET_KEY rotation: the re-encryption pass over every encrypted column, at startup and from the CLI."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from sales0.config import reset_settings
from sales0.db.engine import reset_engine, session_scope
from sales0.db.models import AiProviderConfig, GmailConnection, LinkedInAccount, TeamMember
from sales0.services.team import crypto
from sales0.services.team.key_rotation import ENCRYPTED_COLUMNS, reencrypt_all

OLD, NEW = "old-key-" + "o" * 24, "new-key-" + "n" * 24
STAMP = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)


def _keys(monkeypatch: pytest.MonkeyPatch, current: str, previous: str | None) -> None:
    monkeypatch.setenv("SALES0_SECRET_KEY", current)
    if previous is None:
        monkeypatch.delenv("SALES0_SECRET_KEY_PREVIOUS", raising=False)
    else:
        monkeypatch.setenv("SALES0_SECRET_KEY_PREVIOUS", previous)
    reset_settings()


def _seed(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Rows under the OLD key, one already under the NEW key, one garbage value and NULLs."""
    _keys(monkeypatch, OLD, None)
    old_gmail, old_li, old_ai = crypto.encrypt("gmail-plain"), crypto.encrypt("li-plain"), crypto.encrypt("ai-plain")
    _keys(monkeypatch, NEW, None)
    new_gmail = crypto.encrypt("gmail-plain-2")
    with session_scope() as db:
        members = [TeamMember(name=f"M{i}", email=f"m{i}@team.example", role="member", active=True) for i in range(4)]
        db.add_all(members)
        db.flush()
        db.add_all(
            [
                GmailConnection(member_id=members[0].id, email="a@x.example", token_encrypted=old_gmail, updated_at=STAMP),
                GmailConnection(member_id=members[1].id, email="b@x.example", token_encrypted=new_gmail, updated_at=STAMP),
                GmailConnection(member_id=members[2].id, email="c@x.example", token_encrypted="garbage", updated_at=STAMP),
                GmailConnection(member_id=members[3].id, email="d@x.example", token_encrypted=None, updated_at=STAMP),
                LinkedInAccount(label="db", backend="db", session_state=old_li),
                LinkedInAccount(label="folder", backend="folder", session_state=None),
                AiProviderConfig(id=1, provider="openai", api_key_encrypted=old_ai),
            ]
        )
    return {"old_gmail": old_gmail, "new_gmail": new_gmail}


def _values() -> dict[str, list[str | None]]:
    with session_scope() as db:
        return {
            "gmail": list(db.execute(select(GmailConnection.token_encrypted).order_by(GmailConnection.email)).scalars()),
            "li": list(db.execute(select(LinkedInAccount.session_state).where(LinkedInAccount.label == "db")).scalars()),
            "ai": list(db.execute(select(AiProviderConfig.api_key_encrypted)).scalars()),
            "stamps": [s.replace(tzinfo=UTC) if s.tzinfo is None else s for s in db.execute(select(GmailConnection.updated_at)).scalars()],
        }


def test_every_encrypted_column_is_covered() -> None:
    assert {(m.__tablename__, c) for m, c in ENCRYPTED_COLUMNS} == {
        ("gmail_connections", "token_encrypted"),
        ("ai_provider_config", "api_key_encrypted"),
        ("linkedin_accounts", "session_state"),
    }


def test_no_previous_key_is_a_no_op(db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(monkeypatch)
    before = _values()
    with session_scope() as db:
        report = reencrypt_all(db)
    assert report.ran is False and report.columns == {}
    assert _values() == before


def test_reencrypts_with_the_current_key_and_is_idempotent(
    db_url: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    seeded = _seed(monkeypatch)
    _keys(monkeypatch, NEW, OLD)
    caplog.set_level(logging.INFO)
    with session_scope() as db:
        report = reencrypt_all(db)
    counts = {name: (c.rotated, c.current, c.undecryptable) for name, c in report.columns.items()}
    assert counts == {
        "gmail_connections.token_encrypted": (1, 1, 1),
        "ai_provider_config.api_key_encrypted": (1, 0, 0),
        "linkedin_accounts.session_state": (1, 0, 0),
    }
    after = _values()
    assert after["gmail"][1] == seeded["new_gmail"]  # already current: untouched
    assert after["gmail"][2] == "garbage" and after["gmail"][3] is None  # undecryptable left as-is, NULL skipped
    assert all(s == STAMP for s in after["stamps"])  # a re-encryption is not an edit
    for text in (str(r.getMessage()) for r in caplog.records):
        assert "plain" not in text and seeded["old_gmail"] not in text

    # Without the previous key every rotated value now opens with the new key alone.
    _keys(monkeypatch, NEW, None)
    assert crypto.decrypt(after["gmail"][0]) == "gmail-plain"
    assert crypto.decrypt(after["li"][0]) == "li-plain"
    assert crypto.decrypt(after["ai"][0]) == "ai-plain"

    _keys(monkeypatch, NEW, OLD)
    with session_scope() as db:
        again = reencrypt_all(db)
    assert again.rotated == 0 and again.undecryptable == 1
    assert _values() == after


def test_startup_runs_the_pass(db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from sales0.web.app import create_app

    _seed(monkeypatch)
    _keys(monkeypatch, NEW, OLD)
    with TestClient(create_app(), base_url="http://127.0.0.1:8766"):
        pass
    _keys(monkeypatch, NEW, None)
    assert crypto.decrypt(_values()["ai"][0]) == "ai-plain"


def test_cli_command(db_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from sales0.cli import main

    _seed(monkeypatch)
    _keys(monkeypatch, NEW, None)
    assert main(["rotate-secret-key"]) == 2  # PREVIOUS unset: refuses, explains
    assert "SALES0_SECRET_KEY_PREVIOUS is not set" in capsys.readouterr().err
    _keys(monkeypatch, NEW, OLD)
    reset_engine()
    assert main(["rotate-secret-key"]) == 1  # the garbage row is undecryptable
    out = capsys.readouterr()
    assert "gmail_connections.token_encrypted: rotated=1 already_current=1 undecryptable=1" in out.out
    assert "linkedin_accounts.session_state: rotated=1" in out.out
    assert "plain" not in out.out + out.err
