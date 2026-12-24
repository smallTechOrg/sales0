"""SMA-271: Cloud Scheduler asks the hosted app to check Gmail for replies once an hour, signed in as a Google service
account; the Health page says when that stops. Google's own signature check is replaced: no network."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from sales0.config import get_settings, reset_settings
from sales0.db.engine import session_scope
from sales0.db.models import ReplyPollState, TeamMember
from sales0.jobs.runner import reset_runner
from sales0.services import health_report, replies
from sales0.web.app import create_app
from sales0.web.routes import replies_tick
from tests.integration.hosted.conftest import BASE

ACCOUNT = "sales0-scheduler@project.example.test"
URL = "https://sales0.example.test/api/replies/tick"
AT = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)
AUTH = {"Authorization": "Bearer signed-by-google"}


@pytest.fixture
def scheduled(hosted_env: object, db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("SALES0_SCHEDULER_ACCOUNT", ACCOUNT)
    reset_settings()
    with TestClient(create_app(), base_url=BASE) as client:
        yield client
    reset_runner()


def google_says(monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any] | Exception) -> list[tuple[str, str]]:
    asked: list[tuple[str, str]] = []

    def verify(token: str, audience: str) -> dict[str, Any]:
        asked.append((token, audience))
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(replies_tick, "google_claims", verify)
    return asked


def last_check(at: datetime) -> None:
    with session_scope() as db:
        member = TeamMember(name="Asha Rao", email="asha.tick@acme.example")
        db.add(member)
        db.flush()
        db.add(ReplyPollState(member_id=member.id, last_polled_at=at))


def test_the_scheduler_job_checks_replies(scheduled: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    asked = google_says(monkeypatch, {"email": ACCOUNT, "email_verified": True})
    resp = scheduled.post("/api/replies/tick", headers=AUTH)
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["ran"] is True and resp.json()["data"]["errors"] == 0
    assert asked == [("signed-by-google", URL)]  # the token must be made for this very address


@pytest.mark.parametrize("answer", [
    {"email": "someone-else@project.example.test", "email_verified": True},
    {"email": ACCOUNT, "email_verified": False},
    {"email": ACCOUNT},
    {},
    ValueError("Token has wrong audience"),
])
def test_anyone_else_is_refused(scheduled: TestClient, monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any] | Exception) -> None:
    google_says(monkeypatch, answer)
    monkeypatch.setattr(replies, "check_scheduled", lambda **_k: pytest.fail("must not check"))
    resp = scheduled.post("/api/replies/tick", headers=AUTH)
    assert resp.status_code == 401 and "signed-by-google" not in resp.text and "audience" not in resp.text


def test_a_call_without_a_token_never_asks_google(scheduled: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    asked = google_says(monkeypatch, {"email": ACCOUNT, "email_verified": True})
    for headers in ({}, {"Authorization": "Bearer "}, {"Authorization": "Basic abc"}):
        assert scheduled.post("/api/replies/tick", headers=headers).status_code == 401
    assert asked == []


def test_a_made_up_token_is_refused_by_the_real_check(scheduled: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from google.oauth2 import id_token

    monkeypatch.setattr(id_token, "_fetch_certs", lambda _request, _url: {})  # Google's keys, without the network
    assert scheduled.post("/api/replies/tick", headers={"Authorization": "Bearer a.b.c"}).status_code == 401


def test_when_googles_keys_cannot_be_fetched_the_scheduler_is_told_to_retry(scheduled: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from google.auth.exceptions import TransportError

    google_says(monkeypatch, TransportError("no route"))
    assert scheduled.post("/api/replies/tick", headers=AUTH).status_code == 503


def test_without_a_scheduler_account_the_address_does_not_exist(hosted: TestClient) -> None:
    assert hosted.post("/api/replies/tick", headers=AUTH).status_code == 404
    with session_scope() as db:
        health = replies.poller_health(db)
        row = next(c for c in health_report.report(db) if c.key == "replies")
    assert (health.enabled, health.level) == (False, "off") and "SALES0_SCHEDULER_ACCOUNT" in health.detail
    assert "sales0-replies-tick" in row.fix


def test_it_checks_once_an_hour_however_often_it_is_called(scheduled: TestClient) -> None:
    assert get_settings().reply_tick_minutes == 60
    last_check(AT)
    assert replies.check_scheduled(now=AT + timedelta(minutes=47))["ran"] is False
    assert replies.check_scheduled(now=AT + timedelta(minutes=59))["ran"] is True  # the last check ended after it started


def test_zero_minutes_turns_it_off(scheduled: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SALES0_REPLY_TICK_MINUTES", "0")
    reset_settings()
    assert replies.check_scheduled(now=AT)["ran"] is False


def test_health_says_when_the_job_stopped(scheduled: TestClient) -> None:
    last_check(AT)
    with session_scope() as db:
        fine = replies.poller_health(db, now=AT + timedelta(minutes=70))
        late = replies.poller_health(db, now=AT + timedelta(hours=4))
    assert fine.level != "warn" and "every hour" in fine.detail
    assert late.level == "warn" and late.label == "Replies: check is late" and "sales0-replies-tick" in late.detail


def test_the_linkedin_tick_leaves_replies_alone(scheduled: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SALES0_SCRAPER0_TICK_TOKEN", "k" * 40)
    reset_settings()
    monkeypatch.setattr(replies, "check_scheduled", lambda **_k: pytest.fail("not its job"))
    resp = scheduled.post("/api/scraper0/tick", headers={"Authorization": f"Bearer {'k' * 40}"})
    assert resp.status_code == 200 and "replies_checked" not in resp.json()["data"]
