"""``/api/worker/*`` - the laptop worker's API (bearer token, JSON). See ``sales0.services.worker_service``.

Not behind the login: the session middleware lists ``/api/worker/`` as open and THIS module authenticates every
request with ``SALES0_WORKER_TOKEN`` (constant-time compare). With no token configured the routes answer 404, so a
plain local install exposes nothing.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from sales0.config import get_settings
from sales0.db.engine import get_db
from sales0.errors import DomainError
from sales0.llm import LLMClient, get_llm_client
from sales0.logging import get_logger
from sales0.services import data_export, data_import, worker_service
from sales0.web.envelope import ok
from sales0.worker import protocol as p

router = APIRouter(prefix="/api/worker")
log = get_logger("sales0.web.worker_api")


def get_llm() -> LLMClient:
    """LLM seam (override with ``app.dependency_overrides`` in tests)."""
    return get_llm_client()


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def require_worker(request: Request) -> None:
    expected = get_settings().worker_token_value
    if not expected:
        raise DomainError("not_found", "That item no longer exists - refresh the page.", 404)
    header = request.headers.get("authorization", "")
    scheme, _, supplied = header.partition(" ")
    good = scheme.lower() == "bearer" and hmac.compare_digest(_digest(supplied.strip()), _digest(expected))
    if not good:
        log.warning("worker_auth_rejected", client=request.client.host if request.client else "unknown")
        raise DomainError("unauthorized", "Invalid or missing worker token.", 401)


def _reply(model: object) -> JSONResponse:
    response = ok(model.model_dump(mode="json"))  # type: ignore[attr-defined]
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/claim", dependencies=[Depends(require_worker)])
def claim(body: p.ClaimRequest, db: Session = Depends(get_db)) -> JSONResponse:
    answer = worker_service.claim(db, body)
    if answer.task is None:
        # Old workers parse ClaimResponse strictly (extra=forbid): never send them the q15 ``task`` key.
        response = ok(answer.model_dump(mode="json", exclude={"task"}))
        response.headers["Cache-Control"] = "no-store"
        return response
    return _reply(answer)


@router.post("/replies/check", dependencies=[Depends(require_worker)])
def check_replies() -> JSONResponse:
    """q24: the laptop worker's periodic "check replies now" (Cloud Run has no timer). Throttled server-side to one
    check per SALES0_WORKER_REPLY_CHECK_MINUTES, bounded by the hosted request budget."""
    from sales0.services import replies

    answer = replies.check_from_worker()
    return _reply(p.ReplyCheckResponse(**answer))


SCRAPER0_TASK_MESSAGE = "Task {task_id} is read through scraper0 by the server - a laptop worker cannot report on it."


@router.post("/tasks/{task_id}/result", dependencies=[Depends(require_worker)])
def task_result(task_id: int, body: p.TaskResultRequest, db: Session = Depends(get_db)) -> JSONResponse:
    """A scraper0 company-page task (``worker_tasks.read_backend = 'scraper0'``) is the server's alone: a laptop
    worker's report on it answers 409 ``task_owned_by_scraper0`` and the task is not touched. An unknown task falls
    through to ``record_result``'s own 404."""
    from sales0.db.models import WorkerTask
    from sales0.services.research import linkedin_page

    task = db.get(WorkerTask, task_id)
    if task is not None and task.read_backend == "scraper0":
        raise DomainError("task_owned_by_scraper0", SCRAPER0_TASK_MESSAGE.format(task_id=task_id), 409)
    return _reply(linkedin_page.record_result(db, task_id, body))


SCRAPER0_RUN_MESSAGE = "Run {run_id} is driven by the hosted scraper0 driver - a laptop worker cannot report on it."


def _not_driver_owned(db: Session, run_id: int) -> None:
    """A run the hosted scraper0 driver owns (``worker_name = 'scraper0'``) is the driver's alone: a laptop worker's
    heartbeat / upload / complete on it answers 409 ``run_owned_by_scraper0`` (the driver calls the services directly,
    never these routes). An unknown run falls through to the service's own 404."""
    from sales0.db.models import ScrapeRun

    run = db.get(ScrapeRun, run_id)
    if run is not None and run.worker_name == worker_service.SCRAPER0_WORKER_NAME:
        raise DomainError("run_owned_by_scraper0", SCRAPER0_RUN_MESSAGE.format(run_id=run_id), 409)


@router.post("/runs/{run_id}/heartbeat", dependencies=[Depends(require_worker)])
def heartbeat(run_id: int, body: p.HeartbeatRequest, db: Session = Depends(get_db)) -> JSONResponse:
    _not_driver_owned(db, run_id)
    return _reply(worker_service.heartbeat(db, run_id, body))


@router.post("/runs/{run_id}/keywords/{row_id}/posts", dependencies=[Depends(require_worker)])
def upload_posts(
    run_id: int, row_id: int, body: p.UploadPostsRequest, db: Session = Depends(get_db), llm: LLMClient = Depends(get_llm)
) -> JSONResponse:
    _not_driver_owned(db, run_id)
    return _reply(worker_service.upload_posts(db, run_id, row_id, body, llm=llm))


@router.post("/runs/{run_id}/keywords/{row_id}/links", dependencies=[Depends(require_worker)])
def upload_links(run_id: int, row_id: int, body: p.UploadLinksRequest, db: Session = Depends(get_db)) -> JSONResponse:
    _not_driver_owned(db, run_id)
    return _reply(worker_service.upload_links(db, run_id, row_id, body))


@router.post("/runs/{run_id}/complete", dependencies=[Depends(require_worker)])
def complete(run_id: int, body: p.CompleteRequest, db: Session = Depends(get_db), llm: LLMClient = Depends(get_llm)) -> JSONResponse:
    _not_driver_owned(db, run_id)
    return _reply(worker_service.complete(db, run_id, body, llm=llm))


def _require_hosted() -> None:
    if get_settings().mode != "hosted":
        raise DomainError("not_found", "That item no longer exists - refresh the page.", 404)


@router.get("/export/manifest", dependencies=[Depends(require_worker), Depends(_require_hosted)])
def export_manifest(db: Session = Depends(get_db)) -> JSONResponse:
    """``sales0 pull-data``: schema revision, tables in FK-safe order and their row counts (read-only)."""
    return _reply(p.ExportManifest.model_validate(data_export.manifest(db)))


@router.get("/export/batch", dependencies=[Depends(require_worker), Depends(_require_hosted)])
def export_batch(table: str, after: str | None = None, limit: int = data_export.DEFAULT_BATCH_ROWS, db: Session = Depends(get_db)) -> JSONResponse:
    return _reply(p.ExportBatch.model_validate(data_export.batch(db, table, after, limit)))


@router.post("/import/batch",dependencies=[Depends(require_worker), Depends(_require_hosted)])
def import_batch(body: p.ImportBatchRequest, db: Session = Depends(get_db)) -> JSONResponse:
    stats = data_import.import_batch(db, body.table, body.phase, body.rows, body.member_emails)
    return _reply(p.ImportBatchResponse(**stats))


@router.post("/import/deck-chunk", dependencies=[Depends(require_worker), Depends(_require_hosted)])
def import_deck_chunk(body: p.ImportDeckChunkRequest, db: Session = Depends(get_db)) -> JSONResponse:
    try:
        data = base64.b64decode(body.data_b64, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise DomainError("deck_chunk_invalid", "The deck chunk is not valid base64.", 422) from exc
    stats = data_import.import_deck_chunk(
        db, deck_id=body.deck_id, sha256=body.sha256, offset=body.offset, total=body.total, data=data
    )  # fmt: skip
    return _reply(p.ImportDeckChunkResponse(**stats))


@router.post("/import/finalize", dependencies=[Depends(require_worker), Depends(_require_hosted)])
def import_finalize(body: p.ImportFinalizeRequest, db: Session = Depends(get_db)) -> JSONResponse:
    return _reply(p.ImportFinalizeResponse.model_validate(data_import.finalize(db, body.counts)))
