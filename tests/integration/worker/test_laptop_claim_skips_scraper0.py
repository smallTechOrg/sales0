"""The laptop worker never claims a run, a watch run or a company-page task of a scraper0 account (SMA-187 Phase 4).

Its own path is unchanged: a browser account's queued run is still handed out exactly as before, even while a
scraper0 account's run waits in the queue (the hosted step driver owns that one).
"""

from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import select

from sales0.clock import utcnow
from sales0.db.engine import session_scope
from sales0.db.models import ScrapeRun, WatchRun
from sales0.services import keywords, linkedin_accounts, worker_service
from sales0.worker import protocol as p
from tests.support.fake_scraper0 import FakeScraper0, fake_scraper0  # noqa: F401

EMAIL = "asha@acme.example"


def claim_request(name: str = "laptop") -> p.ClaimRequest:
    return p.ClaimRequest(worker=p.WorkerInfo(name=name, version="9.9.9", host="test-host"),
                          capabilities=["company_page"])


def queued_run(account_id: int | None, *, watch: bool = False) -> int:
    with session_scope() as db:
        run = ScrapeRun(trigger="manual", mode="live", status="queued", started_at=utcnow(),
                        current_step="Queued", linkedin_account_id=account_id)
        db.add(run)
        db.flush()
        if watch:
            db.add(WatchRun(run_id=run.id, origin="manual"))
        return run.id


def setup_accounts() -> tuple[int, int]:
    """(scraper0 default account, a second browser account)."""
    with session_scope() as db:
        keywords.add_keyword(db, "hiring ai trainer")
        default = linkedin_accounts.ensure_default_account(db).id
        linkedin_accounts.set_read_backend(db, default, "scraper0", EMAIL)
        other = linkedin_accounts.add_account(db, "Second account").id
    return default, other


def status_of(run_id: int) -> tuple[str, str | None]:
    with session_scope() as db:
        run = db.get(ScrapeRun, run_id)
        assert run is not None
        return run.status, run.worker_name


def test_a_scraper0_accounts_run_is_never_handed_to_the_laptop(hosted: TestClient, fake_scraper0: FakeScraper0) -> None:  # noqa: F811
    default, _ = setup_accounts()
    stamped = queued_run(default)
    with session_scope() as db:
        answer = worker_service.claim(db, claim_request())
    assert answer.run is None and answer.task is None
    assert answer.reason == "nothing queued"
    assert status_of(stamped) == ("queued", None)
    assert fake_scraper0.requests == []  # the laptop claim never talks to scraper0


def test_an_unstamped_run_resolves_to_the_default_scraper0_account_and_is_skipped(
    hosted: TestClient, fake_scraper0: FakeScraper0  # noqa: F811
) -> None:
    setup_accounts()
    unstamped = queued_run(None)
    with session_scope() as db:
        assert worker_service.claim(db, claim_request()).run is None
    assert status_of(unstamped) == ("queued", None)


def test_a_browser_accounts_run_behind_a_scraper0_run_is_still_claimed(hosted: TestClient, fake_scraper0: FakeScraper0) -> None:  # noqa: F811
    default, other = setup_accounts()
    first = queued_run(default)
    second = queued_run(other)
    with session_scope() as db:
        answer = worker_service.claim(db, claim_request())
    assert answer.run is not None and answer.run.run_id == second
    assert status_of(second) == ("running", "laptop")
    assert status_of(first) == ("queued", None)


def test_a_watch_run_is_never_handed_to_the_laptop_even_for_a_browser_account(
    hosted: TestClient, fake_scraper0: FakeScraper0  # noqa: F811
) -> None:
    _, other = setup_accounts()
    watch = queued_run(other, watch=True)
    with session_scope() as db:
        answer = worker_service.claim(db, claim_request())
    assert answer.run is None
    assert status_of(watch) == ("queued", None)


def test_with_every_account_on_the_browser_the_laptop_claim_is_unchanged(hosted: TestClient, fake_scraper0: FakeScraper0) -> None:  # noqa: F811
    with session_scope() as db:
        keywords.add_keyword(db, "hiring ai trainer")
        default = linkedin_accounts.ensure_default_account(db).id
    run_id = queued_run(default)
    with session_scope() as db:
        answer = worker_service.claim(db, claim_request())
        assert db.scalar(select(ScrapeRun.worker_name).where(ScrapeRun.id == run_id)) == "laptop"
    assert answer.run is not None and answer.run.run_id == run_id
    assert fake_scraper0.requests == []


def test_a_scraper0_company_page_task_is_never_handed_to_the_laptop(hosted: TestClient, fake_scraper0: FakeScraper0) -> None:  # noqa: F811
    from sales0.db.models import WorkerTask

    setup_accounts()
    with session_scope() as db:
        task = WorkerTask(kind="company_page", status="queued", target_url="https://www.linkedin.com/company/acme-example/",
                          read_backend="scraper0", created_at=utcnow())
        db.add(task)
        db.flush()
        task_id = task.id
    with session_scope() as db:
        answer = worker_service.claim(db, claim_request())
    assert answer.task is None
    with session_scope() as db:
        assert db.get(WorkerTask, task_id).status == "queued"
