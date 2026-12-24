"""What the scraper0 step driver hands to ``services.hosted_runs`` (posts, keyword results, permalinks, how a run ended)
and to ``research.linkedin_page`` (one company page), and what it gets back.

Every value is validated (lengths capped, enums closed): it comes from LinkedIn pages, and must never bloat or corrupt
the database.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_POSTS_PER_UPLOAD = 200
MAX_LINKS_PER_UPLOAD = 400
MAX_RAW_CARD_BYTES = 120_000

LinkKind = Literal["post", "profile", "search", "other"]
CompleteOutcome = Literal[
    "finished",  # every planned keyword was searched (or a cap was reported)
    "safety_stop",  # AccountSafetyStop: kind in {logout, checkpoint, captcha, rate_limited}
    "session_missing",  # the runner is not signed in to LinkedIn
    "open_failed",  # LinkedIn could not be read
    "cap_hit",  # a daily cap ended the run early (cap_kind says which)
    "cancelled",  # an admin pressed Stop
    "crashed",  # unexpected error
]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class RunCaps(_Strict):
    """What sizes a scan; refreshed after every keyword (``KeywordAck``)."""

    max_posts_per_keyword: int
    posts_left_today: int
    page_loads_left_today: int
    keyword_pause_min_s: float
    keyword_pause_max_s: float
    max_scrolls: int | None = None


TaskOutcome = Literal["done", "safety_stop", "session_missing", "open_failed", "page_error", "crashed"]


class TaskResultRequest(_Strict):
    outcome: TaskOutcome
    kind: str | None = Field(default=None, max_length=20)  # safety kind
    title: str | None = Field(default=None, max_length=300)
    url: str | None = Field(default=None, max_length=1000)
    text: str | None = Field(default=None, max_length=30_000)
    page_loads: int | None = Field(default=None, ge=0)
    error: str | None = Field(default=None, max_length=300)


class PostPayload(_Strict):
    source_ref: str = Field(min_length=1, max_length=300)
    url: str = Field(default="", max_length=2000)
    author_name: str | None = Field(default=None, max_length=300)
    author_profile_url: str | None = Field(default=None, max_length=2000)
    author_headline: str | None = Field(default=None, max_length=600)
    posted_relative: str | None = Field(default=None, max_length=100)
    posted_date: date | None = None
    text: str = Field(default="", max_length=60_000)
    link_kind: LinkKind = "post"
    search_url: str | None = Field(default=None, max_length=2000)
    truncated: bool = False
    # Optional: innerText, counts, links, media, capped HTML - see scraper.parsing.raw_card_of.
    raw_card: dict[str, Any] | None = None

    @field_validator("raw_card")
    @classmethod
    def _raw_card_bounded(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is not None and len(json.dumps(value, default=str)) > MAX_RAW_CARD_BYTES:
            raise ValueError("raw_card is too large")
        return value


class LayoutSamplePayload(_Strict):
    """``scraper.layout_sample.capture``'s dict (diagnostics; untrusted markup, only ever served as a download)."""

    reason: str = Field(default="", max_length=200)
    strategy: str = Field(default="none", max_length=40)
    html: str = Field(default="", max_length=130_000)
    cards_total: int = Field(default=0, ge=0)
    cards_sampled: int = Field(default=0, ge=0)
    path: str = Field(default="", max_length=200)
    title: str = Field(default="", max_length=200)
    counts: dict[str, int] = Field(default_factory=dict, max_length=40)


class KeywordResultMeta(_Strict):
    """Scan-level facts, sent with the keyword's last batch (``final=True``)."""

    scrolls: int = Field(default=0, ge=0)
    parse_errors: int = Field(default=0, ge=0)
    drift_warning: bool = False
    cards_found: int = Field(default=0, ge=0)
    no_results: bool = False
    field_misses: dict[str, int] = Field(default_factory=dict)
    strategy: str = "none"
    passes: int = Field(default=1, ge=0)
    expanded: int = Field(default=0, ge=0)
    stop_reason: str = "cap"
    page_loads: int = Field(default=0, ge=0)  # this scan's own page loads
    page_loads_total: int | None = Field(default=None, ge=0)  # the browser session's cumulative count
    scan_error: str | None = Field(default=None, max_length=300)  # a ScrapeError: the keyword ends 'error'
    duration_ms: int | None = Field(default=None, ge=0)  # scan + upload time of this keyword
    layout_sample: LayoutSamplePayload | None = None  # cleaned result cards when the scan ended with a layout warning


class UploadPostsRequest(_Strict):
    """One batch of raw posts for one keyword. ``seq`` (1, 2, ...) makes a retry harmless."""

    seq: int = Field(ge=1)
    posts: list[PostPayload] = Field(default_factory=list, max_length=MAX_POSTS_PER_UPLOAD)
    final: bool = False
    result: KeywordResultMeta | None = None


class KeywordAck(_Strict):
    duplicate: bool = False
    accepted: int = 0
    new: int = 0
    dupes: int = 0
    link_refs: list[str] = Field(default_factory=list)  # posts that want a "Copy link to post" capture
    continue_run: bool = True  # False: stop searching (fatal AI error / a daily cap) and call complete
    stop_kind: Literal["post", "page", "llm", "none"] = "none"
    caps: RunCaps | None = None


class UploadLinksRequest(_Strict):
    links: dict[str, str] = Field(default_factory=dict, max_length=MAX_LINKS_PER_UPLOAD)
    attempts: int = Field(default=0, ge=0)


class UploadLinksResponse(_Strict):
    attached: int = 0


class CompleteRequest(_Strict):
    outcome: CompleteOutcome
    kind: str | None = Field(default=None, max_length=20)  # safety kind
    url: str | None = Field(default=None, max_length=2000)
    cap_kind: Literal["post", "page", "visit"] | None = None
    page_loads: int | None = Field(default=None, ge=0)
    error: str | None = Field(default=None, max_length=500)
    row_id: int | None = None  # the keyword being searched when a safety stop hit (it ends 'error')


class CompleteResponse(_Strict):
    status: str
    summary: str | None = None
