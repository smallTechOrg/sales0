"""Claiming a hosted run (``hosted_runs.claim_run``): one owner, one run at a time, and only for an account that reads
through scraper0 (the hosted app has no browser)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from sales0.clock import utcnow
from sales0.db.engine import session_scope
from sales0.db.models import ScrapeRun, ScrapeRunKeyword
from sales0.services import hosted_runs, keywords, linkedin_accounts
from sales0.services import runs as runs_service
from tests.support.fake_scraper0 import FakeScraper0, fake_scraper0  # noqa: F401

EMAIL = "asha@acme.example"
DRIVER = hosted_runs.SCRAPER0_WORKER_NAME


def setup_accounts() -> tuple[int, int]:
    """(scraper0 default account, a second account that was never moved to scraper0)."""
    with session_scope() as db:
        keywords.add_keyword(db, "hiring ai trainer")
        default = linkedin_accounts.ensure_default_account(db).id
        linkedin_accounts.set_read_backend(db, default, "scraper0", EMAIL)
        other = linkedin_accounts.add_account(db, "Second account").id
    return default, other


def queued_run(account_id: int | None) -> int:
    with session_scope() as db:
        run = ScrapeRun(trigger="manual", mode="live", status="queued", started_at=utcnow(),
                        current_step="Queued", linkedin_account_id=account_id)
        db.add(run)
        db.flush()
        return run.id


def info(run_id: int) -> tuple[str, str | None, str]:
    with session_scope() as db:
        run = db.get(ScrapeRun, run_id)
        assert run is not None
        return run.status, run.worker_name, run.error_message or ""


def test_an_account_without_scraper0_is_refused_and_does_not_block_the_queue(hosted: TestClient, fake_scraper0: FakeScraper0) -> None:  # noqa: F811
    default, other = setup_accounts()
    first = queued_run(other)
    with session_scope() as db:
        assert hosted_runs.claim_run(db, first, worker_name=DRIVER) is None
    status, owner, message = info(first)
    assert (status, owner) == ("aborted", None) and message == linkedin_accounts.SCRAPER0_REQUIRED
    second = queued_run(default)
    with session_scope() as db:
        assert hosted_runs.claim_run(db, second, worker_name=DRIVER) is not None
    assert info(second)[:2] == ("running", DRIVER)
    assert fake_scraper0.requests == []  # a claim never talks to scraper0


def test_an_unstamped_run_belongs_to_the_default_account(hosted: TestClient, fake_scraper0: FakeScraper0) -> None:  # noqa: F811
    setup_accounts()
    run_id = queued_run(None)
    with session_scope() as db:
        assert hosted_runs.claim_run(db, run_id, worker_name=DRIVER) is not None
    assert info(run_id)[:2] == ("running", DRIVER)


def test_a_second_run_waits_while_one_is_running(hosted: TestClient, fake_scraper0: FakeScraper0) -> None:  # noqa: F811
    default, _ = setup_accounts()
    first = queued_run(default)
    with session_scope() as db:
        assert hosted_runs.claim_run(db, first, worker_name=DRIVER) is not None
    second = queued_run(default)
    with session_scope() as db:
        assert hosted_runs.claim_run(db, second, worker_name=DRIVER) is None
    assert info(second)[0] == "queued"


def test_a_claim_that_loses_the_race_takes_nothing(
    hosted: TestClient, fake_scraper0: FakeScraper0, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    default, _ = setup_accounts()
    run_id = queued_run(default)
    original = runs_service._check  # noqa: SLF001
    raced: list[bool] = []

    def another_instance_wins(db, *a, **kw):  # noqa: ANN001, ANN002, ANN003, ANN202
        result = original(db, *a, **kw)
        if not raced:
            raced.append(True)
            db.commit()  # (SQLite: let the other connection write)
            with session_scope() as db2:  # the other instance claims between this one's checks and its UPDATE
                assert hosted_runs.claim_run(db2, run_id, worker_name="other") is not None
        return result

    monkeypatch.setattr(runs_service, "_check", another_instance_wins)
    with session_scope() as db:
        assert hosted_runs.claim_run(db, run_id, worker_name=DRIVER) is None
    assert info(run_id)[:2] == ("running", "other")
    with session_scope() as db:  # planned once, by the winner
        assert len(db.scalars(select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == run_id)).all()) == 1


# ---------------------------------------------------------------------- one global claim lock (PostgreSQL READ COMMITTED)
def test_the_claim_lock_is_a_postgres_advisory_xact_lock_and_a_no_op_on_sqlite(hosted: TestClient) -> None:
    from types import SimpleNamespace

    executed: list[tuple[str, dict]] = []

    class PgSession:
        def get_bind(self):  # noqa: ANN202
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def execute(self, stmt, params=None):  # noqa: ANN001, ANN202
            executed.append((str(stmt), params))

    hosted_runs.lock_claims(PgSession())  # type: ignore[arg-type]
    assert executed == [("SELECT pg_advisory_xact_lock(:key)", {"key": hosted_runs.CLAIM_LOCK_KEY})]

    from sqlalchemy import event

    from sales0.db.engine import get_sessionmaker

    db = get_sessionmaker()()
    try:
        if db.get_bind().dialect.name != "sqlite":
            return  # on PostgreSQL the lock is real: the claim tests above run through it
        seen: list[str] = []
        listener = lambda conn, cur, stmt, params, ctx, many: seen.append(stmt)  # noqa: E731, ARG005
        event.listen(db.get_bind(), "before_cursor_execute", listener)
        try:
            hosted_runs.lock_claims(db)
        finally:
            event.remove(db.get_bind(), "before_cursor_execute", listener)
        assert seen == []  # SQLite serialises writers: nothing to take
    finally:
        db.close()


def test_a_claim_takes_the_lock_before_its_conditional_update(
    hosted: TestClient, fake_scraper0: FakeScraper0, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    from sqlalchemy import event

    from sales0.db.engine import get_sessionmaker

    order: list[str] = []
    original = hosted_runs.lock_claims

    def recording(db):  # noqa: ANN001, ANN202
        order.append("lock")
        return original(db)

    monkeypatch.setattr(hosted_runs, "lock_claims", recording)
    engine = get_sessionmaker()().get_bind()

    def on_sql(conn, cur, stmt, params, ctx, many):  # noqa: ANN001, ANN202, ARG001
        if stmt.lstrip().upper().startswith("UPDATE SCRAPE_RUNS SET STATUS"):
            order.append("claim-update")

    default, _ = setup_accounts()
    run_id = queued_run(default)
    event.listen(engine, "before_cursor_execute", on_sql)
    try:
        with session_scope() as db:
            assert hosted_runs.claim_run(db, run_id, worker_name=DRIVER) is not None
    finally:
        event.remove(engine, "before_cursor_execute", on_sql)
    assert order[:2] == ["lock", "claim-update"]
