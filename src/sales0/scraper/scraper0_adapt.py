"""Pure adapters between scraper0's answers and sales0's scraper types (SMA-187 Phase 4).

Binding contract: ``web-scraper/spec/sales0-integration.md`` (+ ``local-runner.md`` P3.1 inputs, P3.2 FeedResult).
Design: ``architecture.md`` → ``## scraper0 backend (SMA-187 Phase 4)`` → Adapters. No I/O except the injected
short-link resolver of :func:`resolve_links`.

- Inputs for the three actions (:func:`search_input`, :func:`activity_input`, :func:`company_input`).
- FeedResult → ``ScrapedPost`` / ``KeywordScrapeResult`` (:func:`scraped_post`, :func:`pass_result`), parsed
  leniently: unknown keys ignored, a missing or wrongly typed field takes the default, never raises.
- The two contract reaction tables as data (:func:`react_v2`, :func:`react_job`) → a :class:`Reaction` whose
  ``kind`` names the sales0 outcome (``capabilities/scraper0-backend.md`` → Errors). Every nested read treats
  ``usage`` / ``partial`` / ``safety`` / ``safety.cooldown_until`` / ``data.result`` as "absent or null".
- :class:`PassMerger`: the multi-pass merge by ``source_ref`` the browser's ``_scan_keyword`` does, plus the card's
  component key (scraper0's ``source_ref`` for one card differs between passes: URN vs ``ck:``).
- Short links (``https://lnkd.in/p/<code>`` in ``raw_card.copied_url``): :func:`short_links` picks them,
  :func:`resolve_links` resolves them with ``permalink.resolve_short_link`` and keeps only the canonical post path
  (``urls.canonical_post_url``): the redirect's query (``rcm=``, the sharer's member id) is never kept.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, tzinfo
from typing import TYPE_CHECKING, Any, Literal, get_args
from zoneinfo import ZoneInfo

from sales0.logging import get_logger
from sales0.scraper import parsing, permalink
from sales0.scraper.company_page import CompanyPageText
from sales0.scraper.errors import SAFETY_KINDS, SafetyKind
from sales0.scraper.scraper0_client import KEY_REFUSED_MESSAGE, NOT_CONFIGURED_MESSAGE, JobAnswer, V2Answer, parse_iso
from sales0.scraper.types import CardStrategy, KeywordScrapeResult, LinkCaptureResult, LinkKind, ScrapedPost, StopReason
from sales0.scraper.urls import LIVE_BASE, canonical_post_url

if TYPE_CHECKING:
    from sales0.config import Settings
    from sales0.scraper.variants import SearchPass

log = get_logger("sales0.scraper.scraper0_adapt")

# ------------------------------------------------------------------ limits (P3.1)

SEARCH_MAX_POSTS = 80
ACTIVITY_MAX_POSTS = 15
MAX_SCROLLS = 20
MAX_EXPANDS = 40
MAX_PERMALINKS = 15
MAX_KEYWORDS_CHARS = 200
MAX_SOURCE_REF_CHARS = 300  # PostPayload.source_ref
SORT: dict[str, str] = {"latest": "date_posted", "relevance": "relevance"}
DEFAULT_INTERVAL_WAIT_S = 20.0
DEFAULT_SAFETY_URL = "https://www.linkedin.com/"
DEFAULT_TZ = "Asia/Kolkata"

_LINK_KINDS: frozenset[str] = frozenset(get_args(LinkKind))
_STRATEGIES: frozenset[str] = frozenset(get_args(CardStrategy))
_STOP_REASONS: frozenset[str] = frozenset(get_args(StopReason))
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _clamp(value: Any, lo: int, hi: int) -> int:
    n = value if isinstance(value, int) and not isinstance(value, bool) else lo
    return max(lo, min(hi, n))


def _setting(settings: Any, name: str, default: int) -> int:
    value = getattr(settings, name, default)
    return value if isinstance(value, int) and not isinstance(value, bool) else default


# ------------------------------------------------------------------ the name of one call


def read_key(name: str, since: datetime, run_as: str, inp: dict[str, Any]) -> str:
    """The ``Idempotency-Key`` of one submit: the same for every resend of that call, computed from saved state only
    (a new process gets the same one). ``name`` says which call it is (``run-812/row-3/pass-1/try-1``). ``since``
    (when its run or task was made) keeps two databases that use one scraper0 workspace apart; the person and the
    input are part of it, so a call that changed is a new call and never gets the answer to the old one."""
    raw = json.dumps([since.isoformat(), run_as.strip().lower(), inp], sort_keys=True, default=str)
    return f"{name}/{hashlib.sha256(raw.encode()).hexdigest()[:20]}"


# ------------------------------------------------------------------ inputs


def search_input(p: SearchPass, *, max_posts: int, settings: Settings, permalinks_left: int) -> dict:
    """One ``search_posts`` call for one planned pass (``sort`` ``latest`` → ``date_posted``)."""
    return {
        "keywords": p.query[:MAX_KEYWORDS_CHARS],
        "date_posted": p.date_filter,
        "sort": SORT.get(p.sort, "date_posted"),
        "max_posts": _clamp(max_posts, 1, SEARCH_MAX_POSTS),
        "max_scrolls": _clamp(_setting(settings, "scrape_max_scrolls", MAX_SCROLLS), 0, MAX_SCROLLS),
        "max_expands": _clamp(_setting(settings, "scrape_expand_max_per_keyword", MAX_EXPANDS), 0, MAX_EXPANDS),
        "max_permalinks": _clamp(permalinks_left, 0, MAX_PERMALINKS),
    }


def activity_input(slug: str, *, max_posts: int, settings: Settings) -> dict:
    """One ``recent_activity`` call: ``in/<h>`` → ``profile``, ``company/<s>`` → ``company`` (sales0's stored slug
    as is); anything else → ``ValueError``. Never a menu (scraper0 fixes ``max_permalinks`` at 0)."""
    kind, sep, rest = (slug or "").partition("/")
    if not sep or not rest or kind not in ("in", "company"):
        raise ValueError(f"not a profile or company slug: {slug!r}")
    field_name = "profile" if kind == "in" else "company"
    return {
        field_name: slug,
        "max_posts": _clamp(max_posts, 1, ACTIVITY_MAX_POSTS),
        "max_scrolls": _clamp(_setting(settings, "scrape_max_scrolls", MAX_SCROLLS), 0, MAX_SCROLLS),
        "max_expands": _clamp(_setting(settings, "scrape_expand_max_per_keyword", MAX_EXPANDS), 0, MAX_EXPANDS),
    }


def company_input(slug: str) -> dict:
    """One ``company_page_text`` call: ``{"company": "company/<x>"}``; anything else → ``ValueError``."""
    kind, sep, rest = (slug or "").partition("/")
    if kind != "company" or not sep or not rest:
        raise ValueError(f"not a company slug: {slug!r}")
    return {"company": slug}


# ------------------------------------------------------------------ outputs (P3.2)


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _int0(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _date(value: Any) -> date | None:
    if not isinstance(value, str) or not _ISO_DATE.match(value.strip()):
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def scraped_post(p: Any) -> ScrapedPost | None:
    """One FeedResult Post → ``ScrapedPost`` (1:1, P3.2); None when ``source_ref`` is missing / not a string."""
    if not isinstance(p, dict):
        return None
    ref = p.get("source_ref")
    if not isinstance(ref, str) or not ref.strip() or len(ref.strip()) > MAX_SOURCE_REF_CHARS:
        return None
    search_url = _opt_str(p.get("search_url"))
    url = _opt_str(p.get("url")) or search_url or ""
    kind = p.get("link_kind")
    raw = p.get("raw_card")
    text = p.get("text")
    return ScrapedPost(
        source_ref=ref.strip(),
        url=url,
        author_name=_opt_str(p.get("author_name")),
        author_profile_url=_opt_str(p.get("author_profile_url")),
        author_headline=_opt_str(p.get("author_headline")),
        posted_relative=_opt_str(p.get("posted_relative")),
        posted_date=_date(p.get("posted_date")),
        text=text if isinstance(text, str) else "",
        link_kind=kind if isinstance(kind, str) and kind in _LINK_KINDS else "other",  # type: ignore[arg-type]
        search_url=search_url,
        truncated=p.get("truncated") is True,
        raw_card=dict(raw) if isinstance(raw, dict) else None,
    )


def page_loads_of(usage: dict | None, out: dict | None, *, runner_reported: bool) -> int:
    """``usage.page_loads`` (a non-negative int), else ``out.page_loads``, else 1 when the runner reported the
    call (the navigation was attempted), else 0 (the server recorded the failure: nothing was opened)."""
    for holder in (usage, out):
        if isinstance(holder, dict):
            value = holder.get("page_loads")
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
    return 1 if runner_reported else 0


def _field_misses(value: Any) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    return {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v > 0}


def pass_result(out: dict | None, *, keyword: str, usage: dict | None, runner_reported: bool = True) -> KeywordScrapeResult:
    """One call's FeedResult → a one-pass ``KeywordScrapeResult`` (the contract's construction). ``keyword`` is the
    PHRASE of the keyword row (contract gap 9); posts without a usable ``source_ref`` are dropped and counted in
    ``parse_errors``; ``deadline`` → ``max_scrolls``; an unknown stop reason → ``no_growth``."""
    out = out if isinstance(out, dict) else {}
    raw_posts = out.get("posts")
    posts: list[ScrapedPost] = []
    dropped = 0
    seen: set[str] = set()
    for raw in raw_posts if isinstance(raw_posts, list) else []:
        post = scraped_post(raw)
        if post is None:
            dropped += 1
        elif post.source_ref not in seen:
            seen.add(post.source_ref)
            posts.append(post)
    stop = out.get("stop_reason")
    if stop == "deadline":
        stop = "max_scrolls"
    elif not (isinstance(stop, str) and stop in _STOP_REASONS):
        stop = "no_growth"
    strategy = out.get("strategy")
    return KeywordScrapeResult(
        keyword=keyword,
        posts=posts,
        scrolls=_int0(out.get("scrolls")),
        parse_errors=_int0(out.get("parse_errors")) + dropped,
        drift_warning=out.get("drift_warning") is True,
        cards_found=_int0(out.get("cards_found")),
        no_results=out.get("no_results") is True,
        field_misses=_field_misses(out.get("field_misses")),
        strategy=strategy if isinstance(strategy, str) and strategy in _STRATEGIES else "none",  # type: ignore[arg-type]
        permalink_attempts=_int0(out.get("permalink_attempts")),
        permalinks_found=_int0(out.get("permalinks_found")),
        passes=1,
        expanded=_int0(out.get("expanded")),
        stop_reason=stop,  # type: ignore[arg-type]
        page_loads=page_loads_of(usage, out, runner_reported=runner_reported),
        layout_sample=None,  # contract gap 8: a FeedResult carries no sample of unparsed cards
    )


def company_page(out: dict | None) -> CompanyPageText:
    """``company_page_text``'s output → ``CompanyPageText`` (missing fields → "")."""
    out = out if isinstance(out, dict) else {}

    def s(key: str) -> str:
        v = out.get(key)
        return v if isinstance(v, str) else ""

    return CompanyPageText(title=s("title"), url=s("url") or s("company_url"), text=s("text"))


# ------------------------------------------------------------------ JSON round-trip (hosted driver state)


def post_to_dict(post: ScrapedPost) -> dict[str, Any]:
    """``ScrapedPost`` → a ``PostPayload``-shaped dict (``posted_date`` as an ISO string)."""
    return {
        "source_ref": post.source_ref,
        "url": post.url,
        "author_name": post.author_name,
        "author_profile_url": post.author_profile_url,
        "author_headline": post.author_headline,
        "posted_relative": post.posted_relative,
        "posted_date": post.posted_date.isoformat() if post.posted_date else None,
        "text": post.text,
        "link_kind": post.link_kind,
        "search_url": post.search_url,
        "truncated": post.truncated,
        "raw_card": post.raw_card,
    }


def post_from_dict(d: dict[str, Any]) -> ScrapedPost | None:
    """The inverse of :func:`post_to_dict` (lenient: the same rules as :func:`scraped_post`)."""
    return scraped_post(d)


# ------------------------------------------------------------------ merging passes


_CK_PREFIX = "ck:"


def _merge_keys(post: ScrapedPost) -> list[str]:
    """The identities one post is known by across passes: its ``source_ref`` and ``ck:<component_key>`` (from a
    ``ck:`` ref or ``raw_card.component_key``). scraper0 reports the same card as ``urn:li:activity:N`` in a pass that
    copied its permalink and as ``ck:<KEY>`` in one that did not (contract gap 11)."""
    keys = [post.source_ref]
    raw_key = (post.raw_card or {}).get("component_key")
    key = parsing.component_key_of(raw_key)
    if key is not None and f"{_CK_PREFIX}{key}" not in keys:
        keys.append(f"{_CK_PREFIX}{key}")
    return keys


def _upgrade(first: ScrapedPost, later: ScrapedPost) -> ScrapedPost:
    """First sighting wins; only what it lacked is taken from a later sighting of the same card: the post URN
    (``source_ref``), the post permalink (``url`` / ``link_kind`` ``post``) and missing ``raw_card`` keys (e.g. a
    ``copied_url`` short link)."""
    changes: dict[str, Any] = {}
    if first.urn is None and later.urn is not None:
        changes["source_ref"] = later.source_ref
    if first.link_kind != "post" and later.link_kind == "post" and later.url:
        changes["url"] = later.url
        changes["link_kind"] = "post"
    if later.raw_card:
        merged = {**later.raw_card, **(first.raw_card or {})}
        if merged != (first.raw_card or {}):
            changes["raw_card"] = merged
    return replace(first, **changes) if changes else first


def _same_card(known: ScrapedPost, later: ScrapedPost) -> bool:
    """False when both sightings have a post URN and they differ: those are two posts whatever else they share."""
    return known.urn is None or later.urn is None or known.urn == later.urn


class PassMerger:
    """Merge the passes of one keyword by ``source_ref`` and by the card's component key (first sighting wins, at
    most ``cap`` posts; a later sighting only adds the URN / permalink the first lacked), summing the counters, as
    ``LinkedInSearcher._scan_keyword`` does. JSON round-trip for the hosted driver's state.

    Only posts new to the keyword are returned by :meth:`add` (in their final form after that pass); an upgraded
    post is updated in :attr:`posts` (and so in :meth:`result`) but never returned twice."""

    def __init__(self, keyword: str, cap: int) -> None:
        self.keyword = keyword
        self.cap = max(0, int(cap))
        self.posts: list[ScrapedPost] = []
        self.passes = 0
        self.scrolls = 0
        self.expanded = 0
        self.page_loads = 0
        self.permalink_attempts = 0
        self.permalinks_found = 0
        self.parse_errors = 0
        self.field_misses: dict[str, int] = {}
        self.cards_found = 0
        self.strategy: str = "none"
        self.no_results = False
        self.drift = False
        self.last_stop: str = "no_growth"

    @property
    def full(self) -> bool:
        return len(self.posts) >= self.cap

    def add(self, result: KeywordScrapeResult) -> list[ScrapedPost]:
        """Fold one pass in; returns the posts NEW to this keyword (≤ cap), each in its final form after this pass (a
        card seen twice in the same pass comes back once, upgraded by its later sighting)."""
        self.passes += 1
        self.scrolls += result.scrolls
        self.expanded += result.expanded
        self.page_loads += result.page_loads
        self.permalink_attempts += result.permalink_attempts
        self.permalinks_found += result.permalinks_found
        self.parse_errors += result.parse_errors
        for name, n in result.field_misses.items():
            self.field_misses[name] = self.field_misses.get(name, 0) + n
        self.cards_found = max(self.cards_found, result.cards_found)
        if result.strategy != "none":
            self.strategy = result.strategy
        self.no_results = result.no_results
        self.last_stop = result.stop_reason
        if result.drift_warning:
            self.drift = True  # an unknown layout will not get better with another pass
        index: dict[str, int] = {}
        for i, known in enumerate(self.posts):
            for key in _merge_keys(known):
                index.setdefault(key, i)
        known = len(self.posts)
        for post in result.posts:
            keys = _merge_keys(post)
            # never merge two sightings that carry different post URNs (a shared/reused component key is not proof)
            hit = next((index[k] for k in keys if k in index and _same_card(self.posts[index[k]], post)), None)
            if hit is not None:
                self.posts[hit] = _upgrade(self.posts[hit], post)
                for key in _merge_keys(self.posts[hit]):
                    index.setdefault(key, hit)
                continue
            if len(self.posts) >= self.cap:
                continue  # still look for later sightings of posts already kept (their permalink may be there)
            for key in keys:
                index.setdefault(key, len(self.posts))
            self.posts.append(post)
        return list(self.posts[known:])  # appended in order; a same-pass upgrade replaced the object in ``posts``

    def result(self, *, budget_hit: bool = False) -> KeywordScrapeResult:
        posts = list(self.posts)
        drift = self.drift and not posts
        stop: str = self.last_stop
        if drift:
            stop = "drift"
        elif budget_hit and len(posts) < self.cap:
            stop = "page_budget"
        elif not posts and self.no_results:
            stop = "no_results"
        elif len(posts) >= self.cap:
            stop = "cap"
        return KeywordScrapeResult(
            keyword=self.keyword,
            posts=posts,
            scrolls=self.scrolls,
            parse_errors=self.parse_errors,
            drift_warning=drift,
            cards_found=self.cards_found,
            no_results=self.no_results,
            field_misses=dict(self.field_misses),
            strategy=self.strategy,  # type: ignore[arg-type]
            permalink_attempts=self.permalink_attempts,
            permalinks_found=self.permalinks_found,
            passes=self.passes,
            expanded=self.expanded,
            stop_reason=stop,  # type: ignore[arg-type]
            page_loads=self.page_loads,
            layout_sample=None,
        )

    _COUNTERS = ("passes", "scrolls", "expanded", "page_loads", "permalink_attempts", "permalinks_found",
                 "parse_errors", "cards_found")

    def to_dict(self) -> dict:
        d: dict[str, Any] = {"keyword": self.keyword, "cap": self.cap, "posts": [post_to_dict(p) for p in self.posts]}
        for name in self._COUNTERS:
            d[name] = getattr(self, name)
        d.update(field_misses=dict(self.field_misses), strategy=self.strategy, no_results=self.no_results,
                 drift=self.drift, last_stop=self.last_stop)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> PassMerger:
        m = cls(str(d.get("keyword") or ""), _int0(d.get("cap")))
        m.posts = [p for p in (post_from_dict(x) for x in d.get("posts") or []) if p is not None]
        for name in cls._COUNTERS:
            setattr(m, name, _int0(d.get(name)))
        m.field_misses = _field_misses(d.get("field_misses"))
        strategy = d.get("strategy")
        m.strategy = strategy if isinstance(strategy, str) and strategy in _STRATEGIES else "none"
        m.no_results = d.get("no_results") is True
        m.drift = d.get("drift") is True
        stop = d.get("last_stop")
        m.last_stop = stop if isinstance(stop, str) and stop in _STOP_REASONS else "no_growth"
        return m


# ------------------------------------------------------------------ short links


def short_links(posts: Sequence[ScrapedPost]) -> dict[str, str]:
    """``source_ref`` → ``raw_card["copied_url"]`` for posts whose copied link is an ``lnkd.in/p/…`` short link."""
    out: dict[str, str] = {}
    for post in posts:
        copied = (post.raw_card or {}).get("copied_url")
        if isinstance(copied, str) and permalink.is_short_link(copied):
            out.setdefault(post.source_ref, copied.strip())
    return out


def resolve_links(
    wanted: dict[str, str],
    *,
    base: str = LIVE_BASE,
    budget_s: float,
    resolve: Callable[[str], str] = permalink.resolve_short_link,
    max_workers: int = 8,
) -> LinkCaptureResult:
    """Resolve the short links of ``wanted`` (``source_ref`` → short link) in a thread pool within ``budget_s``.

    Each result goes through ``urls.canonical_post_url(…, base)``: only a same-site post path (or the URN permalink)
    is kept, never a query (``rcm=``, ``utm_*``) or fragment. An unresolved link, a failure or one still running
    when the budget ends is a MISS (never stored). ``attempts`` = resolutions started; ``found`` = hits. Apply the
    hits with ``search.apply_links`` (``link_kind`` becomes ``post``).
    """
    if not wanted:
        return LinkCaptureResult()
    started: set[str] = set()
    lock = threading.Lock()

    def one(ref: str, link: str) -> str | None:
        with lock:
            started.add(ref)
        try:
            resolved = resolve(link)
        except Exception as exc:  # noqa: BLE001 - one bad link is a miss, never a failed keyword
            log.debug("scraper0_short_link_error", error=type(exc).__name__)
            return None
        if not isinstance(resolved, str) or permalink.is_short_link(resolved):
            return None
        urn, url = canonical_post_url(resolved, base)
        return url

    pool = ThreadPoolExecutor(max_workers=max(1, max_workers), thread_name_prefix="scraper0-links")
    futures = {pool.submit(one, ref, link): ref for ref, link in wanted.items()}
    try:
        done, _ = wait(futures, timeout=max(0.0, budget_s))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    links: dict[str, str] = {}
    for fut in done:
        url = fut.result()
        if url:
            links[futures[fut]] = url
    with lock:
        attempts = len(started)
    log.info("scraper0_short_links", wanted=len(wanted), attempts=attempts, found=len(links))
    return LinkCaptureResult(links=links, attempts=attempts, found=len(links))


# ------------------------------------------------------------------ reactions (the two contract tables)

ReactionKind = Literal["ok", "pending", "wait", "page_budget", "cooldown", "safety", "session_missing",
                       "unavailable", "busy", "lost", "page_error", "cancelled", "bad_input"]

SAFETY_CODES: dict[str, SafetyKind] = {
    "site_rate_limited": "rate_limited",
    "site_captcha": "captcha",
    "site_checkpoint": "checkpoint",
    "runner_needs_login": "logout",
}
UNAVAILABLE_CODES = frozenset({"runner_offline", "runner_outdated", "runner_not_found", "action_not_available"})
UNREACHABLE_CODE = "unreachable"  # a /v2 error answer without a scraper0 error code: scraper0 itself is not answering
RATE_LIMITS = frozenset({"interval", "page_loads", "daily", "cooldown"})  # the contract's stable ``limit`` values
PAGE_ERROR_PREFIX = "Page error"


@dataclass(frozen=True)
class Reaction:
    kind: ReactionKind
    code: str | None  # the /v2 error.code (action_failed → its ``reason``), or the polled job's error_code
    message: str
    output: dict | None = None  # ok: the action output (/v2 data.output | polled result.data)
    partial: dict | None = None  # partial.output (the FeedResult so far), when present and a dict
    usage: dict | None = None
    safety_kind: SafetyKind | None = None
    safety_url: str | None = None
    cooldown_until: datetime | None = None
    cooldown_kind: str | None = None
    retry_after_s: float | None = None  # wait: error.retry_after_s, else the Retry-After header, else 20
    job_id: str | None = None
    runner_reported: bool = False  # data.result.runner present (page-load fallback)
    http_status: int | None = None  # the /v2 HTTP status of an ``unreachable`` answer (an error without a code)

    @property
    def page_loads(self) -> int:
        """What this answer cost in page loads (``page_loads_of`` over usage, then the output / partial)."""
        return page_loads_of(self.usage, self.output if self.output is not None else self.partial,
                             runner_reported=self.runner_reported)


def _d(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _num(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return float(value)
    return None


def _partial_output(holder: dict) -> dict | None:
    out = _d(holder.get("partial")).get("output")
    return out if isinstance(out, dict) else None


def _usage(holder: dict) -> dict | None:
    usage = holder.get("usage")
    return usage if isinstance(usage, dict) else None


def _safety_kind(safety: dict, code: str | None) -> SafetyKind:
    kind = safety.get("kind")
    if isinstance(kind, str) and kind in SAFETY_KINDS:
        return kind  # type: ignore[return-value]
    return SAFETY_CODES.get(code or "", "rate_limited")


def _safety_url(safety: dict, result: dict | None) -> str:
    url = safety.get("url")
    if isinstance(url, str) and url.strip():
        return url.strip()
    evidence_url = _d(_d(_d(result).get("error")).get("evidence")).get("url")
    if isinstance(evidence_url, str) and evidence_url.strip():
        return evidence_url.strip()
    return DEFAULT_SAFETY_URL  # contract gap 6


def _field_of(message: str) -> str:
    head, sep, _ = message.partition(":")
    return head.strip() if sep and head.strip() and " " not in head.strip() else "?"


def invalid_field(message: str) -> str:
    """The refused field's name of an ``invalid_input`` message ("max_posts: must be ..." -> "max_posts"), else "?".
    Log this, never the message itself (it may quote the input: a keyword, a slug)."""
    return _field_of(message or "")


def react_v2(answer: V2Answer, *, now: datetime) -> Reaction:
    """A ``/v2 …/read`` answer → the sales0 outcome (contract "Errors and how sales0 reacts")."""
    body = _d(answer.body)
    status = answer.status
    if status == 200:
        data = _d(body.get("data"))
        output = data.get("output")
        if not isinstance(output, dict):
            return Reaction("page_error", "invalid_result", "scraper0 answered without an output",
                            job_id=_opt_str(data.get("job_id")), runner_reported=True)
        return Reaction("ok", None, "ok", output=output, usage=_usage(data), job_id=_opt_str(data.get("job_id")),
                        runner_reported=True)
    if status == 202:
        job_id = _opt_str(_d(body.get("data")).get("job_id"))
        if job_id is None:
            return Reaction("page_error", "invalid_result", "scraper0 queued the call without a job id")
        return Reaction("pending", None, "queued", job_id=job_id)

    err = _d(body.get("error"))
    code = _opt_str(err.get("code"))
    message = _opt_str(err.get("message")) or f"scraper0 answered HTTP {status}"
    job_id = _opt_str(err.get("job_id"))
    partial = _partial_output(err)
    usage = _usage(err)
    common: dict[str, Any] = dict(partial=partial, usage=usage, job_id=job_id)

    if status in (401, 403):
        return Reaction("unavailable", code or "auth", KEY_REFUSED_MESSAGE, **common)

    if code is None and status >= 400:
        # Not a scraper0 answer (a proxy / load balancer page, a bare 4xx / 5xx): scraper0 is not answering. The run
        # ends "scraper0 at <host> did not answer" as for a network error, never one keyword's page error.
        return Reaction("unavailable", UNREACHABLE_CODE, f"scraper0 did not answer (HTTP {status})",
                        http_status=status, **common)

    if status == 429 and code == "runner_rate_limited":
        limit = err.get("limit")
        safety = _d(err.get("safety"))
        wait_s = _num(err.get("retry_after_s"))
        if wait_s is None:
            wait_s = answer.retry_after_header
        if limit in ("page_loads", "daily"):
            return Reaction("page_budget", code, message, **common)
        if limit == "cooldown":
            kind = _opt_str(err.get("cooldown_kind"))
            # the pause's end: error.retry_after_s, else safety.retry_after_s, else safety.cooldown_until (or a
            # top-level error.cooldown_until), else the Retry-After header
            pause_s = _num(err.get("retry_after_s"))
            if pause_s is None:
                pause_s = _num(safety.get("retry_after_s"))
            until = now + timedelta(seconds=pause_s) if pause_s is not None else (
                parse_iso(safety.get("cooldown_until")) or parse_iso(err.get("cooldown_until")))
            if until is None and answer.retry_after_header is not None:
                pause_s = answer.retry_after_header
                until = now + timedelta(seconds=pause_s)
            if until is None:
                log.warning("scraper0_cooldown_without_end")  # contract gap: a pause with no end; shown as "later"
            return Reaction("cooldown", code, message, cooldown_until=until, cooldown_kind=kind,
                            retry_after_s=pause_s, **common)
        if limit == "interval":  # wait and send the same call again
            return Reaction("wait", code, message,
                            retry_after_s=wait_s if wait_s is not None else DEFAULT_INTERVAL_WAIT_S, **common)
        # a missing or unknown ``limit`` (contract "Versioning": limit values are stable): an error, never a wait
        log.warning("scraper0_unknown_rate_limit", limit=str(limit)[:40] if limit is not None else None)
        return Reaction("page_error", code, message, **common)

    # A refused submit (``timeout_s`` 0 answered at once with no job) opened nothing: it costs 0 page loads unless
    # ``usage`` says otherwise. A /v2 safety answer WITH a job id is a job that ran (a held request): the runner
    # attempted the navigation (the 1-load fallback applies).
    ran = job_id is not None
    if code in SAFETY_CODES and status == 503:
        safety = _d(err.get("safety"))
        wait_s = _num(safety.get("retry_after_s"))
        until = now + timedelta(seconds=wait_s) if wait_s is not None else parse_iso(safety.get("cooldown_until"))
        if until is None and answer.retry_after_header is not None:
            until = now + timedelta(seconds=answer.retry_after_header)
        return Reaction("safety", code, message, safety_kind=_safety_kind(safety, code),
                        safety_url=_safety_url(safety, None), cooldown_until=until,
                        cooldown_kind=_safety_kind(safety, code), runner_reported=ran, **common)
    if status == 503 and code == "runner_session_missing":
        # contract: "the profile has no LinkedIn session cookie; nothing was opened" (0 unless usage says otherwise)
        return Reaction("session_missing", code, message, runner_reported=False, **common)
    if status == 503 and code == "runner_busy":
        return Reaction("busy", code, message, **common)
    if status == 503 and code == "runner_lost":
        return Reaction("lost", code, message, **common)
    if status in (503, 404) and code in UNAVAILABLE_CODES:
        return Reaction("unavailable", code, message, **common)

    if status == 422 and code == "invalid_input":
        log.error("scraper0_invalid_input", field=invalid_field(message))
        return Reaction("bad_input", code, message, **common)
    if status == 422 and code == "action_failed":
        reason = _opt_str(err.get("reason"))
        if reason == "cancelled":
            return Reaction("cancelled", reason, message, runner_reported=True, **common)
        return Reaction("page_error", reason or code, message, runner_reported=True, **common)

    # any code not listed is a ScrapeError (contract "Versioning")
    return Reaction("page_error", code, message, **common)


def react_job(answer: JobAnswer, *, now: datetime) -> Reaction:
    """A polled ``GET /v1/jobs/{id}`` answer → the sales0 outcome (contract "Polled job codes")."""
    status = answer.status
    code = answer.error_code
    job_id = answer.job_id
    if status in ("queued", "running") and code != "cancelled":
        return Reaction("pending", None, status, job_id=job_id)
    result = answer.result if isinstance(answer.result, dict) else None
    holder = result or {}
    runner_reported = holder.get("runner") is not None
    message = answer.error or _opt_str(_d(holder.get("error")).get("message")) or f"scraper0 job {status}"
    common: dict[str, Any] = dict(partial=_partial_output(holder), usage=_usage(holder), job_id=job_id,
                                  runner_reported=runner_reported)

    if code == "cancelled" or status == "cancelled":
        return Reaction("cancelled", "cancelled", message, **common)
    if status == "succeeded":
        output = holder.get("data")
        if not isinstance(output, dict):
            return Reaction("page_error", "invalid_result", "scraper0 job succeeded without an output", **common)
        return Reaction("ok", None, "ok", output=output, **common)
    if status != "failed":
        return Reaction("page_error", code, message, **common)

    if code == "page_budget":
        return Reaction("page_budget", code, message, **common)
    if code in SAFETY_CODES:
        safety = _d(holder.get("safety"))
        kind = _safety_kind(safety, code)
        return Reaction("safety", code, message, safety_kind=kind, safety_url=_safety_url(safety, result),
                        cooldown_until=parse_iso(safety.get("cooldown_until")), cooldown_kind=kind, **common)
    if code == "runner_session_missing":
        return Reaction("session_missing", code, message, **common)
    if code == "runner_busy":
        return Reaction("busy", code, message, **common)
    if code == "runner_lost":
        return Reaction("lost", code, message, **common)
    if code in UNAVAILABLE_CODES:
        return Reaction("unavailable", code, message, **common)
    # site_http_error, job_timeout, plan_failed, off_site_redirect, url_blocked, result_too_large, invalid_result,
    # job_not_found and any other code: a page error (keep the partial)
    return Reaction("page_error", code, message, **common)


# ------------------------------------------------------------------ wording (capabilities/scraper0-backend.md)

INTERVAL_REFUSED_MESSAGE = "scraper0 kept refusing calls less than 20 s apart"
JOB_DID_NOT_FINISH_MESSAGE = "scraper0 job did not finish"
RUN_AS_MISSING_MESSAGE = "set the scraper0 email for this LinkedIn account in Setup"


def login_instruction(run_as: str) -> str:
    return f"press Sign in in the scraper0 runner app on {run_as}'s machine"


def _hhmm(when: datetime | None, tz: tzinfo | None) -> str:
    if when is None:
        return "later"
    return when.astimezone(tz or ZoneInfo(DEFAULT_TZ)).strftime("%H:%M")


def unavailable_message(reaction: Reaction, *, run_as: str, action: str, tz: tzinfo | None = None,
                        host: str | None = None) -> str:
    """The run-ending message for a reaction that means "the account cannot be served" (and the login, page-error
    and safety wording for the others). ``tz``: sales0's time zone for "until HH:MM" (default Asia/Kolkata).
    ``host``: scraper0's host for the ``unreachable`` wording ("scraper0 at <host> did not answer")."""
    code = reaction.code
    kind = reaction.kind
    if kind == "cooldown":
        what = reaction.cooldown_kind or "safety pause"
        return f"scraper0 is pausing {run_as}'s LinkedIn reads until {_hhmm(reaction.cooldown_until, tz)} ({what})"
    if kind == "busy":
        return f"another scraper0 call for {run_as} is still running"
    if kind == "bad_input":
        return f"sales0 sent scraper0 an input it refused ({reaction.message}) — report this"
    if kind in ("session_missing",) or (kind == "safety" and reaction.safety_kind == "logout"):
        return f"Not logged in to LinkedIn in scraper0 — {login_instruction(run_as)}"
    if kind == "lost":
        return "scraper0 runner stopped answering mid-call — retry later"
    if kind == "wait":
        return INTERVAL_REFUSED_MESSAGE
    if kind == "page_budget":
        return "Daily page-load limit reached"
    if kind == "cancelled":
        return "Stopped by an admin."
    if code == "runner_offline":
        return f"{run_as}'s scraper0 runner is offline — open the scraper0 runner app on that machine"
    if code == "runner_outdated":
        return f"the scraper0 runner app on {run_as}'s machine is too old for this: keep it open so it updates itself"
    if code == "runner_not_found":
        return (f"no scraper0 runner is paired for {run_as} in this workspace — pair the scraper0 runner app, "
                f"or fix the scraper0 email in Setup")
    if code == "action_not_available":
        return f"scraper0 has no locked version of {action} — ask a scraper0 admin to lock it"
    if code == "not_configured":
        return NOT_CONFIGURED_MESSAGE
    if code in ("auth", "unauthorized", "forbidden") or reaction.message == KEY_REFUSED_MESSAGE:
        return KEY_REFUSED_MESSAGE
    if code == UNREACHABLE_CODE:
        status = f" (HTTP {reaction.http_status})" if reaction.http_status is not None else ""
        return f"scraper0 at {host} did not answer{status}" if host else (reaction.message or "scraper0 did not answer")
    if kind == "page_error":
        detail = page_error_detail(reaction.message)
        return f"{PAGE_ERROR_PREFIX}: {detail}" if detail else PAGE_ERROR_PREFIX
    return reaction.message


def page_error_detail(message: str | None) -> str:
    """``message`` without any leading "Page error:" (repeated, any case): the jobs and the hosted driver add the
    prefix themselves, so a message that already carries it would read "Page error: Page error: ..."."""
    text = (message or "").strip()
    head = PAGE_ERROR_PREFIX.lower()
    while text.lower().startswith(head):
        rest = text[len(head):].lstrip()
        if rest.startswith(":"):
            text = rest[1:].strip()
        elif not rest:
            text = ""
        else:
            break
    return text
