"""The hosted app without a browser: what it refuses, how a queued run behaves, and how one keyword's posts are stored."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from sales0.config import get_settings
from sales0.db.engine import session_scope
from sales0.db.models import Enquiry, ScrapeRun, ScrapeRunKeyword, WorkerTask
from sales0.errors import DomainError
from sales0.services import hosted_runs, keywords, linkedin_accounts, runs
from sales0.services import run_reports as p
from sales0.services.session import get_session_row
from tests.integration.services.helpers import post
from tests.support.fake_llm import FakeLLMClient
from tests.support.fake_scraper0 import FakeScraper0, fake_scraper0  # noqa: F401
from tests.support.fake_zer0 import sign_in

TEXT = {
    1: "Acme Logistics wants a training partner for a 2-day GenAI workshop in Pune",
    2: "SkillBridge Learning is hiring freelance Generative AI trainers for corporate clients",
}


@pytest.fixture
def app(hosted: TestClient, fake_scraper0: FakeScraper0) -> TestClient:  # noqa: F811
    """The hosted app; its default account reads through scraper0."""
    with session_scope() as db:
        account = linkedin_accounts.ensure_default_account(db)
        linkedin_accounts.set_read_backend(db, account.id, "scraper0", "asha@acme.example")
        keywords.add_keyword(db, "ai workshop")
    return hosted


def queue() -> int:
    with session_scope() as db:
        return runs.start_run(db).id


def run_row(run_id: int) -> dict:
    with session_scope() as db:
        r = db.get(ScrapeRun, run_id)
        return {"status": r.status, "seen": r.posts_seen, "new": r.posts_new, "msg": r.error_message}


def claimed() -> tuple[int, int]:
    """(run id, its keyword row id) of a run that is being read."""
    run_id = queue()
    with session_scope() as db:
        assert hosted_runs.claim_run(db, run_id, worker_name=hosted_runs.SCRAPER0_WORKER_NAME) is not None
        return run_id, db.scalar(select(ScrapeRunKeyword.id).where(ScrapeRunKeyword.run_id == run_id))


def payload(n: int) -> p.PostPayload:
    sp = post(n, TEXT[n])
    return p.PostPayload(source_ref=sp.source_ref, url=sp.url, author_name=sp.author_name, author_headline=sp.author_headline,
                         posted_relative=sp.posted_relative, posted_date=sp.posted_date, text=sp.text, link_kind="post")


# ---------------------------------------------------------------------- no browser here
def test_browser_actions_are_refused(hosted: TestClient) -> None:
    from sales0.services import session as session_service

    with session_scope() as db:
        for action in (session_service.start_connect, session_service.start_check):
            with pytest.raises(DomainError) as exc:
                action(db)
            assert exc.value.code == "hosted_mode" and "scraper0 runner" in exc.value.message


def test_a_run_needs_an_account_that_reads_through_scraper0(hosted: TestClient) -> None:
    with session_scope() as db:
        keywords.add_keyword(db, "ai workshop")
        with pytest.raises(DomainError) as exc:
            runs.start_run(db)
        assert exc.value.code == "scraper0_required" and "Setup -> LinkedIn accounts" in exc.value.message
        assert db.scalar(select(func.count(ScrapeRun.id))) == 0


def test_queueing_does_not_need_a_connected_linkedin_and_nothing_starts_in_process(app: TestClient) -> None:
    with session_scope() as db:
        assert get_session_row(db).status != "connected"
        view = runs.start_run(db)
    assert view.status == "queued"
    from sales0.jobs.runner import get_runner

    assert get_runner().busy() is None


def test_a_restart_does_not_abort_a_queued_run(app: TestClient) -> None:
    run_id = queue()
    assert runs.recover_interrupted_runs_on_startup() == 0
    assert run_row(run_id)["status"] == "queued"


def test_cancel_a_queued_run_and_stop_a_running_one(app: TestClient) -> None:
    queued = queue()
    with session_scope() as db:
        assert "cancelled" in hosted_runs.cancel_run(db, queued)
    assert run_row(queued)["status"] == "aborted"
    running, _ = claimed()
    with session_scope() as db:
        assert "Stop requested" in hosted_runs.cancel_run(db, running)
        assert db.get(ScrapeRun, running).cancel_requested is True


def test_the_schedule_page_has_no_toggles_and_says_what_does_run(hosted: TestClient) -> None:
    sign_in(hosted, hosted.zer0, get_settings().admin_email, role="admin")
    page = hosted.get("/schedule")
    assert page.status_code == 200 and "/enable" not in page.text and "hourly check for replies" in page.text
    r = hosted.post("/schedule/profile_watch/run", follow_redirects=False)
    assert r.status_code in (409, 303)


def test_the_retired_worker_has_no_api_no_page_and_no_command(hosted: TestClient, capsys: pytest.CaptureFixture[str]) -> None:
    from sales0 import cli
    from tests.integration.hosted.conftest import TOKEN

    auth = {"Authorization": f"Bearer {TOKEN}"}
    sign_in(hosted, hosted.zer0, get_settings().admin_email, role="admin")
    assert hosted.post("/api/worker/claim", json={"worker": {"name": "laptop"}}, headers=auth).status_code == 404
    assert hosted.get("/setup/worker").status_code == 404
    with pytest.raises(SystemExit):
        cli.main(["worker"])
    assert "invalid choice" in capsys.readouterr().err


def test_a_company_page_queued_for_the_retired_worker_is_ended(app: TestClient) -> None:
    from sales0.clock import utcnow
    from sales0.services.research import linkedin_page

    with session_scope() as db:
        task = WorkerTask(kind="company_page", status="queued", target_url="https://www.linkedin.com/company/acme-example/",
                          created_at=utcnow())
        db.add(task)
        db.flush()
        linkedin_page._expire_stale(db, utcnow())  # noqa: SLF001
        db.flush()
        db.refresh(task)
        assert (task.status, task.outcome) == ("failed", "lost") and "press Research again" in (task.error or "")


# ---------------------------------------------------------------------- one keyword's posts
def test_a_replayed_batch_is_acknowledged_and_not_counted_twice(app: TestClient, llm: FakeLLMClient) -> None:
    run_id, row_id = claimed()
    batch = p.UploadPostsRequest(seq=1, posts=[payload(1), payload(2)])
    with session_scope() as db:
        first = hosted_runs.upload_posts(db, run_id, row_id, batch, llm=llm)
    with session_scope() as db:
        again = hosted_runs.upload_posts(db, run_id, row_id, batch, llm=llm)  # the step died before it saved its place
    assert (first.duplicate, first.new) == (False, 2) and again.duplicate is True
    assert (run_row(run_id)["seen"], run_row(run_id)["new"]) == (2, 2)
    with session_scope() as db:
        assert db.scalar(select(func.count(Enquiry.id))) == 2


def test_out_of_order_batches_are_refused(app: TestClient, llm: FakeLLMClient) -> None:
    run_id, row_id = claimed()
    with session_scope() as db, pytest.raises(DomainError) as exc:
        hosted_runs.upload_posts(db, run_id, row_id, p.UploadPostsRequest(seq=3, posts=[payload(1)]), llm=llm)
    assert exc.value.code == "out_of_order"


SAMPLE = {"reason": "0 posts parsed; no posts parsed", "strategy": "listitem_fallback", "html": '<div role="listitem">x</div>',
          "cards_total": 3, "cards_sampled": 3, "path": "/search/results/content/", "title": "Search", "counts": {"sdui_listitem": 3}}


def test_a_layout_sample_is_stored_with_the_keyword(app: TestClient, llm: FakeLLMClient) -> None:
    run_id, row_id = claimed()
    meta = p.KeywordResultMeta(drift_warning=True, layout_sample=p.LayoutSamplePayload(**SAMPLE))
    with session_scope() as db:
        hosted_runs.upload_posts(db, run_id, row_id, p.UploadPostsRequest(seq=1, posts=[payload(1)], final=True, result=meta), llm=llm)
    with session_scope() as db:
        assert '"listitem_fallback"' in (db.get(ScrapeRunKeyword, row_id).layout_sample_json or "")
        assert runs.get_run(db, run_id).layout_samples == 1
        bundle = runs.layout_samples_file(db, run_id)
    assert "keyword: ai workshop" in bundle and '<div role="listitem">x</div>' in bundle


def test_uploads_reject_unknown_fields_and_oversized_values() -> None:
    for bad in ({"source_ref": "x", "surprise": 1}, {"source_ref": "x" * 301}):
        with pytest.raises(ValueError):
            p.PostPayload(**bad)
    with pytest.raises(ValueError):
        p.UploadPostsRequest(seq=0)
