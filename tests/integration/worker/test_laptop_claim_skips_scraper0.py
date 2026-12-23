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


# ---------------------------------------------------------------------- the name 'scraper0' is the driver's
def test_a_laptop_worker_cannot_register_or_claim_as_scraper0(hosted: TestClient, fake_scraper0: FakeScraper0) -> None:  # noqa: F811
    import pytest

    from sales0.db.models import Worker
    from sales0.errors import DomainError

    default, _ = setup_accounts()
    run_id = queued_run(default)
    with session_scope() as db:  # a driver-owned run that a laptop named 'scraper0' would otherwise resume
        assert worker_service.claim_run(db, run_id, worker_name=worker_service.SCRAPER0_WORKER_NAME) is not None
    for name in ("scraper0", " Scraper0 ", "SCRAPER0"):
        with session_scope() as db, pytest.raises(DomainError) as exc:
            worker_service.claim(db, claim_request(name))
        assert exc.value.code == "worker_name_reserved"
    with session_scope() as db:
        assert db.scalar(select(Worker.id).where(Worker.name.in_(("scraper0", " Scraper0 ", "SCRAPER0")))) is None
        run = db.get(ScrapeRun, run_id)
        assert run is not None and run.current_step != "Worker resumed the run"


def test_the_worker_api_refuses_the_reserved_name(hosted: TestClient, fake_scraper0: FakeScraper0) -> None:  # noqa: F811
    from tests.integration.worker.conftest import TOKEN

    r = hosted.post("/api/worker/claim", json={"worker": {"name": "scraper0", "version": "1"}},
                    headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 422
    assert "worker_name_reserved" in r.text
    ok = hosted.post("/api/worker/claim", json={"worker": {"name": "scraper0-laptop", "version": "1"}},
                     headers={"Authorization": f"Bearer {TOKEN}"})
    assert ok.status_code == 200


# ---------------------------------------------------------------------- laptop claim vs driver claim: one owner
def test_a_laptop_claim_that_loses_the_race_to_the_driver_takes_nothing(
    hosted: TestClient, fake_scraper0: FakeScraper0, monkeypatch  # noqa: ANN001, F811
) -> None:
    from sales0.db.models import ScrapeRunKeyword

    _, other = setup_accounts()
    run_id = queued_run(other)
    original = worker_service._next_laptop_run  # noqa: SLF001

    def driver_wins_meanwhile(db):  # noqa: ANN001, ANN202
        run = original(db)
        assert run is not None and run.id == run_id
        db.commit()  # (SQLite: let the other connection write)
        with session_scope() as db2:  # the driver claims the same row between the laptop's read and its write
            assert worker_service.claim_run(db2, run_id, worker_name="scraper0") is not None
        return run

    monkeypatch.setattr(worker_service, "_next_laptop_run", driver_wins_meanwhile)
    with session_scope() as db:
        answer = worker_service.claim(db, claim_request())
    assert answer.run is None and answer.reason == "another run is in progress"
    assert status_of(run_id) == ("running", "scraper0")
    with session_scope() as db:
        rows = db.scalars(select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == run_id)).all()
        assert len(rows) == 1  # planned once, by the winner


def test_a_driver_claim_that_loses_the_race_to_the_laptop_gets_none(
    hosted: TestClient, fake_scraper0: FakeScraper0, monkeypatch  # noqa: ANN001, F811
) -> None:
    from sales0.db.models import ScrapeRunKeyword
    from sales0.services import runs as runs_service

    _, other = setup_accounts()
    run_id = queued_run(other)
    original = runs_service._check  # noqa: SLF001
    raced: list[bool] = []

    def laptop_wins_meanwhile(db, *a, **kw):  # noqa: ANN001, ANN002, ANN003, ANN202
        result = original(db, *a, **kw)
        if not raced:
            raced.append(True)
            db.commit()
            with session_scope() as db2:  # the laptop claims between the driver's checks and its UPDATE
                assert worker_service.claim(db2, claim_request()).run is not None
        return result

    monkeypatch.setattr(runs_service, "_check", laptop_wins_meanwhile)
    with session_scope() as db:
        assert worker_service.claim_run(db, run_id, worker_name="scraper0") is None
    assert status_of(run_id) == ("running", "laptop")
    with session_scope() as db:
        assert len(db.scalars(select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == run_id)).all()) == 1


# ---------------------------------------------------------------------- a driver-owned run is not a laptop's to report on
def test_the_worker_api_refuses_reports_on_a_driver_owned_run(hosted: TestClient, fake_scraper0: FakeScraper0) -> None:  # noqa: F811
    from sales0.db.models import ScrapeRunKeyword
    from tests.integration.worker.conftest import TOKEN

    default, _ = setup_accounts()
    run_id = queued_run(default)
    with session_scope() as db:
        assert worker_service.claim_run(db, run_id, worker_name=worker_service.SCRAPER0_WORKER_NAME) is not None
        row_id = db.scalar(select(ScrapeRunKeyword.id).where(ScrapeRunKeyword.run_id == run_id))
        before = db.get(ScrapeRun, run_id)
        assert before is not None
        beat_before, step_before = before.heartbeat_at, before.current_step
    auth = {"Authorization": f"Bearer {TOKEN}"}
    calls = [
        (f"/api/worker/runs/{run_id}/heartbeat", {"step": "laptop step"}),
        (f"/api/worker/runs/{run_id}/keywords/{row_id}/posts", {"seq": 1, "posts": [], "final": True}),
        (f"/api/worker/runs/{run_id}/keywords/{row_id}/links", {"links": {}}),
        (f"/api/worker/runs/{run_id}/complete", {"outcome": "finished"}),
    ]
    for path, body in calls:
        r = hosted.post(path, json=body, headers=auth)
        assert r.status_code == 409, (path, r.text)
        assert r.json()["error"]["code"] == "run_owned_by_scraper0", path
        assert f"Run {run_id}" in r.json()["error"]["message"]
    with session_scope() as db:
        run = db.get(ScrapeRun, run_id)
        assert run is not None
        assert (run.status, run.worker_name) == ("running", "scraper0")  # untouched
        assert run.heartbeat_at == beat_before and run.current_step == step_before


def test_the_worker_api_still_serves_a_laptop_run_and_answers_404_for_an_unknown_run(
    hosted: TestClient, fake_scraper0: FakeScraper0  # noqa: F811
) -> None:
    from tests.integration.worker.conftest import TOKEN

    _, other = setup_accounts()
    run_id = queued_run(other)
    with session_scope() as db:
        assert worker_service.claim(db, claim_request()).run is not None
    auth = {"Authorization": f"Bearer {TOKEN}"}
    assert hosted.post(f"/api/worker/runs/{run_id}/heartbeat", json={"step": "x"}, headers=auth).status_code == 200
    assert hosted.post("/api/worker/runs/999999/heartbeat", json={"step": "x"}, headers=auth).status_code == 404


# ---------------------------------------------------------------------- one global claim lock (PostgreSQL READ COMMITTED)
def test_the_claim_lock_is_a_postgres_advisory_xact_lock_and_a_no_op_on_sqlite(hosted: TestClient) -> None:
    from types import SimpleNamespace

    executed: list[tuple[str, dict]] = []

    class PgSession:
        def get_bind(self):  # noqa: ANN202
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def execute(self, stmt, params=None):  # noqa: ANN001, ANN202
            executed.append((str(stmt), params))

    worker_service.lock_claims(PgSession())  # type: ignore[arg-type]
    assert executed == [("SELECT pg_advisory_xact_lock(:key)", {"key": worker_service.CLAIM_LOCK_KEY})]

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
            worker_service.lock_claims(db)
        finally:
            event.remove(db.get_bind(), "before_cursor_execute", listener)
        assert seen == []  # SQLite serialises writers: nothing to take
    finally:
        db.close()


def test_every_claim_path_takes_the_claim_lock_before_its_conditional_update(
    hosted: TestClient, fake_scraper0: FakeScraper0, monkeypatch  # noqa: ANN001, F811
) -> None:
    from sqlalchemy import event

    from sales0.db.engine import get_sessionmaker

    order: list[str] = []
    original = worker_service.lock_claims

    def recording(db):  # noqa: ANN001, ANN202
        order.append("lock")
        return original(db)

    monkeypatch.setattr(worker_service, "lock_claims", recording)
    engine = get_sessionmaker()().get_bind()

    def on_sql(conn, cur, stmt, params, ctx, many):  # noqa: ANN001, ANN202, ARG001
        if stmt.lstrip().upper().startswith("UPDATE SCRAPE_RUNS SET STATUS"):
            order.append("claim-update")

    event.listen(engine, "before_cursor_execute", on_sql)
    try:
        default, other = setup_accounts()
        laptop_run = queued_run(other)
        with session_scope() as db:  # the laptop claim
            assert worker_service.claim(db, claim_request()).run is not None
        assert order[-2:] == ["lock", "claim-update"]
        with session_scope() as db:
            run = db.get(ScrapeRun, laptop_run)
            run.status, run.finished_at = "succeeded", utcnow()
        driver_run = queued_run(default)
        order.clear()
        with session_scope() as db:  # the driver claim
            assert worker_service.claim_run(db, driver_run, worker_name="scraper0") is not None
        assert order[:2] == ["lock", "claim-update"]
    finally:
        event.remove(engine, "before_cursor_execute", on_sql)


# ---------------------------------------------------------------------- a scraper0 company-page task is not a laptop's to report on
def _task(read_backend: str | None, status: str = "claimed") -> int:
    from sales0.db.models import WorkerTask

    with session_scope() as db:
        task = WorkerTask(kind="company_page", status=status, target_url="https://www.linkedin.com/company/acme-example/",
                          read_backend=read_backend, created_at=utcnow())
        db.add(task)
        db.flush()
        return task.id


def test_the_worker_api_refuses_a_result_on_a_scraper0_task_and_leaves_it_untouched(
    hosted: TestClient, fake_scraper0: FakeScraper0  # noqa: F811
) -> None:
    from sales0.db.models import WorkerTask
    from tests.integration.worker.conftest import TOKEN

    setup_accounts()
    auth = {"Authorization": f"Bearer {TOKEN}"}
    for status in ("claimed", "queued"):
        task_id = _task("scraper0", status)
        r = hosted.post(f"/api/worker/tasks/{task_id}/result",
                        json={"outcome": "done", "title": "Acme", "text": "Acme builds rockets."}, headers=auth)
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "task_owned_by_scraper0"
        assert f"Task {task_id}" in r.json()["error"]["message"]
        with session_scope() as db:
            task = db.get(WorkerTask, task_id)
            assert task is not None
            assert (task.status, task.outcome, task.result_text, task.finished_at) == (status, None, None, None)
    assert fake_scraper0.requests == []


def test_the_worker_api_still_records_a_laptop_task_and_answers_404_for_an_unknown_task(
    hosted: TestClient, fake_scraper0: FakeScraper0  # noqa: F811
) -> None:
    from sales0.db.models import WorkerTask
    from tests.integration.worker.conftest import TOKEN

    auth = {"Authorization": f"Bearer {TOKEN}"}
    for backend in (None, "browser"):
        task_id = _task(backend)
        r = hosted.post(f"/api/worker/tasks/{task_id}/result",
                        json={"outcome": "done", "title": "Acme", "text": "Acme builds rockets."}, headers=auth)
        assert r.status_code == 200, r.text
        assert r.json()["data"]["status"] == "done"
        with session_scope() as db:
            task = db.get(WorkerTask, task_id)
            assert task is not None and task.status == "done" and task.result_text == "Acme builds rockets."
    r = hosted.post("/api/worker/tasks/999999/result", json={"outcome": "done", "text": "x"}, headers=auth)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"
