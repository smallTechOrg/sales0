"""``/api/data/*``: ``sales0 pull-data`` (read-only export) and ``sales0 push-data`` (import); bearer token, JSON.

Not behind the login: the session middleware lists ``/api/data/`` as open and THIS module authenticates every request
with ``SALES0_DATA_TOKEN`` (constant-time compare). With no token configured, or in local mode, the routes answer 404.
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
from sales0.datacopy import protocol as p
from sales0.db.engine import get_db
from sales0.errors import DomainError
from sales0.logging import get_logger
from sales0.services import data_export, data_import
from sales0.web.envelope import ok

router = APIRouter(prefix="/api/data")
log = get_logger("sales0.web.data_api")


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def require_token(request: Request) -> None:
    expected = get_settings().data_token_value
    if not expected:
        raise DomainError("not_found", "That item no longer exists - refresh the page.", 404)
    header = request.headers.get("authorization", "")
    scheme, _, supplied = header.partition(" ")
    good = scheme.lower() == "bearer" and hmac.compare_digest(_digest(supplied.strip()), _digest(expected))
    if not good:
        log.warning("data_auth_rejected", client=request.client.host if request.client else "unknown")
        raise DomainError("unauthorized", "Invalid or missing data token.", 401)


def _reply(model: object) -> JSONResponse:
    response = ok(model.model_dump(mode="json"))  # type: ignore[attr-defined]
    response.headers["Cache-Control"] = "no-store"
    return response


def _require_hosted() -> None:
    if get_settings().mode != "hosted":
        raise DomainError("not_found", "That item no longer exists - refresh the page.", 404)


@router.get("/export/manifest", dependencies=[Depends(require_token), Depends(_require_hosted)])
def export_manifest(db: Session = Depends(get_db)) -> JSONResponse:
    """``sales0 pull-data``: schema revision, tables in FK-safe order and their row counts (read-only)."""
    return _reply(p.ExportManifest.model_validate(data_export.manifest(db)))


@router.get("/export/batch", dependencies=[Depends(require_token), Depends(_require_hosted)])
def export_batch(table: str, after: str | None = None, limit: int = data_export.DEFAULT_BATCH_ROWS, db: Session = Depends(get_db)) -> JSONResponse:
    return _reply(p.ExportBatch.model_validate(data_export.batch(db, table, after, limit)))


@router.post("/import/batch", dependencies=[Depends(require_token), Depends(_require_hosted)])
def import_batch(body: p.ImportBatchRequest, db: Session = Depends(get_db)) -> JSONResponse:
    stats = data_import.import_batch(db, body.table, body.phase, body.rows, body.member_emails)
    return _reply(p.ImportBatchResponse(**stats))


@router.post("/import/deck-chunk", dependencies=[Depends(require_token), Depends(_require_hosted)])
def import_deck_chunk(body: p.ImportDeckChunkRequest, db: Session = Depends(get_db)) -> JSONResponse:
    try:
        data = base64.b64decode(body.data_b64, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise DomainError("deck_chunk_invalid", "The deck chunk is not valid base64.", 422) from exc
    stats = data_import.import_deck_chunk(
        db, deck_id=body.deck_id, sha256=body.sha256, offset=body.offset, total=body.total, data=data
    )  # fmt: skip
    return _reply(p.ImportDeckChunkResponse(**stats))


@router.post("/import/finalize", dependencies=[Depends(require_token), Depends(_require_hosted)])
def import_finalize(body: p.ImportFinalizeRequest, db: Session = Depends(get_db)) -> JSONResponse:
    return _reply(p.ImportFinalizeResponse.model_validate(data_import.finalize(db, body.counts)))
