"""Wire format of ``/api/data/*``: ``sales0 pull-data`` (read-only export) and ``sales0 push-data`` (import)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


# --------------------------------------------------------------------------- bulk data import (sales0 push-data)
class ImportBatchRequest(_Strict):
    table: str = Field(min_length=1, max_length=64)
    phase: Literal["insert", "link"] = "insert"
    rows: list[dict[str, Any]] = Field(max_length=1000)
    member_emails: dict[str, str] = {}  # local team_members.id -> e-mail, to re-map actor references


class ImportBatchResponse(_Strict):
    received: int
    inserted: int
    updated: int


class ImportDeckChunkRequest(_Strict):
    """One piece of a deck PDF (``decks.content``), base64; pieces are sent in order."""

    deck_id: int = Field(ge=1)
    sha256: str = Field(min_length=64, max_length=64)
    offset: int = Field(ge=0)
    total: int = Field(ge=1)
    data_b64: str = Field(max_length=7 * 1024 * 1024)


class ImportDeckChunkResponse(_Strict):
    stored: int
    complete: bool
    skipped: bool = False


class ImportFinalizeRequest(_Strict):
    counts: dict[str, int]  # table -> rows the laptop read


class ImportTableReport(_Strict):
    local: int
    remote: int
    ok: bool


class ImportFinalizeResponse(_Strict):
    tables: dict[str, ImportTableReport]
    ok: bool


# --------------------------------------------------------------------------- read-only export (sales0 pull-data)
class ExportTable(BaseModel):
    name: str
    rows: int
    pk: list[str]


class ExportManifest(BaseModel):
    head: str | None  # the hosted database's Alembic revision
    code_head: str | None = None
    tables: list[ExportTable]  # parents before children
    excluded: list[str] = Field(default_factory=list)
    max_batch_rows: int = 1000
    max_batch_bytes: int = 4 * 1024 * 1024


class ExportBatch(BaseModel):
    table: str
    columns: list[str]
    rows: list[dict[str, Any]]
    next: str | None = None  # cursor of the following page; None = this was the last one
    trimmed: int = 0  # rows whose raw_card/raw_text were dropped because the row alone exceeded the page cap
