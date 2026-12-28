"""``Scraper0Searcher``: the ``LinkedInSearcher`` surface the jobs use, read through the person's scraper0 runner.

architecture.md -> "## scraper0 backend (SMA-187 Phase 4)" -> ``Scraper0Searcher``. sales0 keeps everything that is
data (pass planning, merge by ``source_ref``, the page-load budget, the consecutive-error breaker, short-link
resolution); scraper0 does the page work. Only the three read actions are ever submitted (the client refuses any
other), and this class never cancels a job (local runs have no Stop).

- ``__enter__`` = the pre-flight (``GET /v1/runners``): no runner / offline / not signed in / paused / scraper0
  unreachable or the key refused end the run before any read; a runner whose page loads today are used up opens
  with its budget exhausted (every ``scan`` ends ``page_budget`` without a call).
- ``scan`` sends ONE ``search_posts`` call per planned pass (``variants.plan_passes`` with exactly
  ``LinkedInSearcher``'s arguments) and merges them with ``PassMerger``.
- ``capture_links`` makes no scraper0 call and no page load: scraper0 already copied the links during the scan;
  only ``lnkd.in`` short links of the refs asked for are resolved (injected resolver; one cookie-less HEAD each),
  and only canonical post URLs (no ``rcm=`` / tracking query) are returned.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any
from uuid import uuid4

from sales0.clock import local_today, utcnow
from sales0.config import Settings
from sales0.logging import get_logger
from sales0.scraper import permalink
from sales0.scraper.company_page import CompanyPageText
from sales0.scraper.errors import (
    AccountSafetyStop,
    BackendUnavailable,
    CancelledRead,
    RunnerLost,
    ScrapeError,
    SessionMissing,
)
from sales0.scraper.scraper0_adapt import (
    INTERVAL_REFUSED_MESSAGE,
    JOB_DID_NOT_FINISH_MESSAGE,
    RUN_AS_MISSING_MESSAGE,
    PassMerger,
    Reaction,
    activity_input,
    company_input,
    company_page,
    page_error_detail,
    pass_result,
    react_job,
    react_v2,
    resolve_links,
    search_input,
    short_links,
    invalid_field,
    unavailable_message,
)
from sales0.scraper.scraper0_client import RunnerInfo, Scraper0Client, Scraper0Error, Scraper0Target
from sales0.scraper.links import apply_links
from sales0.scraper.types import KeywordScrapeResult, LinkCaptureResult, SessionCheckResult
from sales0.scraper.urls import base_url
from sales0.scraper.variants import plan_passes

log = get_logger("sales0.scraper.scraper0")

INTERVAL_RETRIES = 5  # interval 429s answered by waiting, per call; the next one is a page error
BUSY_WAIT_S = 30.0  # runner_busy: wait this long and send the same call once more
MAX_POSTS_PER_CALL = 80  # scraper0's search_posts maximum
# The own wall limit of following one job: the action's run_timeout_s + 45 s claim slack + 120 s queue slack.
WALL_LIMIT_S: dict[str, float] = {"search_posts": 1065.0, "recent_activity": 765.0, "company_page_text": 285.0}
# Test seams: a searcher built without ``sleep=`` / ``clock=`` uses these (read when it is built).
SLEEP: Callable[[float], None] = time.sleep
CLOCK: Callable[[], float] = time.monotonic


class Scraper0Searcher:
    """Reads LinkedIn through scraper0 for one sales0 account. Use as a context manager, like ``LinkedInSearcher``."""

    def __init__(
        self,
        settings: Settings,
        target: Scraper0Target | None,
        *,
        client: Scraper0Client | None = None,
        page_load_budget: int | None = None,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
        resolver: Callable[[str], str] | None = None,
        on_cooldown: Callable[[datetime, str | None], None] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self._settings = settings
        self._target = target
        self._client = client
        self._page_load_budget = page_load_budget
        self._sleep = sleep if sleep is not None else SLEEP
        self._clock = clock if clock is not None else CLOCK
        self._resolver = resolver or permalink.resolve_short_link
        self._on_cooldown = on_cooldown
        self._rng = rng or random.Random()
        self._base = base_url(settings)
        self.session: SessionCheckResult | None = None
        self.page_loads = 0
        self._open = False
        self._runner_exhausted = False  # the runner's page loads today were used up at the pre-flight
        self._runner_name = ""
        self._short: dict[str, str] = {}  # last scan(): source_ref -> copied lnkd.in short link
        self._consecutive_errors = 0

    # ------------------------------------------------------------------ lifecycle
    @property
    def is_open(self) -> bool:
        return self._open

    @property
    def _run_as(self) -> str:
        return self._target.run_as if self._target is not None else ""

    def __enter__(self) -> Scraper0Searcher:
        if self._target is None or not self._target.run_as:
            self.close()  # the HTTP client was built for this run: never leak it
            raise BackendUnavailable(RUN_AS_MISSING_MESSAGE, code="no_email")
        if self._client is None:
            raise BackendUnavailable("scraper0 is not configured (SALES0_SCRAPER0_BASE_URL, SALES0_SCRAPER0_API_KEY)")
        try:
            runner = self._client.find_runner(self._target.run_as)
        except Scraper0Error as exc:
            self.close()
            raise BackendUnavailable(exc.message, code=exc.kind) from exc
        self._preflight(runner)
        self._open = True
        return self

    def _preflight(self, runner: RunnerInfo | None) -> None:
        aid = self._target.account_id if self._target is not None else None
        if runner is None:
            log.warning("scraper0_preflight", linkedin_account_id=aid, outcome="runner_not_found")
            self.close()
            raise BackendUnavailable(self._message("runner_not_found"), code="runner_not_found")
        self._runner_name = runner.name or runner.runner_id
        if runner.status != "online":
            log.warning("scraper0_preflight", linkedin_account_id=aid, outcome="runner_offline", status=runner.status)
            self.close()
            raise BackendUnavailable(self._message("runner_offline"), code="runner_offline")
        if runner.session_state != "ok":
            log.warning("scraper0_preflight", linkedin_account_id=aid, outcome="session_missing")
            self.close()
            raise SessionMissing(f"scraper0:{self._runner_name}", message=self._message("runner_session_missing", kind="session_missing"))
        until = runner.cooldown_until
        if until is not None and until > utcnow():
            log.warning("scraper0_preflight", linkedin_account_id=aid, outcome="cooldown", cooldown_kind=runner.cooldown_kind)
            self._note_cooldown(until, runner.cooldown_kind)
            self.close()
            reaction = Reaction(kind="cooldown", code="runner_rate_limited", message="", cooldown_until=until,
                                cooldown_kind=runner.cooldown_kind)
            raise BackendUnavailable(self._render(reaction, "search_posts"), code="cooldown", cooldown_until=until)
        cap, today = runner.page_loads_cap, runner.page_loads_today
        self._runner_exhausted = cap is not None and today is not None and today >= cap
        self.session = SessionCheckResult(True, "ok", f"scraper0:{self._runner_name}")
        log.info("scraper0_preflight", linkedin_account_id=aid, outcome="ok", budget_exhausted=self._runner_exhausted)

    def __exit__(self, *exc: object) -> None:
        self.close()  # never cancels a job: leaving the context is not a user Stop

    def close(self) -> None:
        """Idempotent. Closes the HTTP client; a job in flight is left to finish on its own."""
        self._open = False
        client, self._client = self._client, None
        if client is not None:
            client.close()

    # ------------------------------------------------------------------ one call
    def _message(self, code: str, *, kind: str = "unavailable", action: str = "search_posts") -> str:
        return self._render(Reaction(kind=kind, code=code, message=""), action)  # type: ignore[arg-type]

    def _render(self, reaction: Reaction, action: str) -> str:
        host = self._client.host if self._client is not None else None
        return unavailable_message(reaction, run_as=self._run_as, action=action, tz=self._settings.tz, host=host)

    def _note_cooldown(self, until: datetime | None, kind: str | None) -> None:
        if until is None or self._on_cooldown is None:
            return
        try:
            self._on_cooldown(until, kind)
        except Exception as exc:  # noqa: BLE001 - storing the pause must not hide the reaction itself
            log.warning("scraper0_cooldown_store_failed", error_type=type(exc).__name__)

    def _client_or_raise(self) -> Scraper0Client:
        if self._client is None or not self._open:
            raise ScrapeError("Scraper0Searcher is not open (use it as a context manager)")
        return self._client

    def _call(self, action: str, inp: dict[str, Any]) -> Reaction:
        """Submit one read and follow it to a terminal reaction (interval waits, one busy retry, polling)."""
        client = self._client_or_raise()
        waits = busy = 0
        key = f"local/{uuid4().hex}"  # one name per call: the client sends it again when its answer is lost
        while True:
            try:
                reaction = react_v2(client.submit(action, inp, self._run_as, key=key), now=utcnow())
                if reaction.kind == "pending":
                    reaction = self._follow(client, action, reaction)
            except Scraper0Error as exc:
                raise BackendUnavailable(exc.message, code=exc.kind) from exc
            if reaction.kind == "wait":
                waits += 1
                if waits > INTERVAL_RETRIES:
                    reaction = Reaction(kind="page_error", code=reaction.code, message=INTERVAL_REFUSED_MESSAGE)
                    break
                retry = reaction.retry_after_s if reaction.retry_after_s is not None else 20.0
                self._sleep(max(0.0, float(retry)) + self._rng.uniform(0, 2))
                continue
            if reaction.kind == "busy":
                busy += 1
                if busy > 1:
                    break  # a second runner_busy: the run fails ("another scraper0 call ... still running")
                self._sleep(BUSY_WAIT_S)
                key = f"local/{uuid4().hex}"  # scraper0 queued the first one and ended it: a new call
                continue
            break
        self.page_loads += reaction.page_loads
        if reaction.cooldown_until is not None:
            self._note_cooldown(reaction.cooldown_until, reaction.cooldown_kind or reaction.safety_kind)
        log.info(
            "scraper0_read", linkedin_account_id=self._target.account_id if self._target else None, action=action,
            reaction=reaction.kind, code=reaction.code, job_id=reaction.job_id, page_loads=self.page_loads,
        )
        return reaction

    def _follow(self, client: Scraper0Client, action: str, pending: Reaction) -> Reaction:
        job_id = pending.job_id
        if not job_id:
            return Reaction(kind="page_error", code=None, message=JOB_DID_NOT_FINISH_MESSAGE)
        limit = self._clock() + WALL_LIMIT_S.get(action, 1065.0)
        while True:
            if self._clock() >= limit:
                log.warning("scraper0_job_unfinished", action=action, job_id=job_id)
                return Reaction(kind="page_error", code="job_unfinished", message=JOB_DID_NOT_FINISH_MESSAGE, job_id=job_id)
            self._sleep(float(self._settings.scraper0_poll_s))
            reaction = react_job(client.job(job_id), now=utcnow())
            if reaction.kind != "pending":
                return reaction if reaction.job_id else replace(reaction, job_id=job_id)

    # ------------------------------------------------------------------ search
    def _budget_exhausted(self) -> bool:
        if self._runner_exhausted:
            return True
        return self._page_load_budget is not None and self.page_loads >= self._page_load_budget

    @property
    def _max_consecutive_errors(self) -> int:
        return int(getattr(self._settings, "scrape_max_consecutive_errors", 3))

    def scan(self, keyword: str, max_posts: int) -> KeywordScrapeResult:
        """``_scan_keyword`` plus the consecutive-error breaker, exactly as ``LinkedInSearcher.scan``."""
        try:
            result = self._scan_keyword(keyword, max_posts)
        except ScrapeError as exc:
            if getattr(exc, "breaker_exempt", False):
                raise
            self._consecutive_errors += 1
            if self._consecutive_errors >= self._max_consecutive_errors:
                log.warning("scraper0_consecutive_errors", count=self._consecutive_errors, error=str(exc)[:200])
                raise AccountSafetyStop("rate_limited", self._base, partial=getattr(exc, "partial", None)) from exc
            raise
        self._consecutive_errors = 0
        return result

    def _scan_keyword(self, keyword: str, max_posts: int) -> KeywordScrapeResult:
        self._client_or_raise()
        s = self._settings
        cap = max(0, min(max_posts, s.scrape_max_posts_per_keyword))
        plan = plan_passes(
            keyword,
            tuple(s.scrape_date_filters),
            s.scrape_sort,
            variants=s.scrape_variants and s.linkedin_mode == "live",
            max_passes=s.scrape_max_passes_per_keyword,
            today=local_today(s.tz),
        )
        merger = PassMerger(keyword, cap)
        self._short = {}
        budget_hit = False
        for spec in plan:
            if merger.full and merger.passes > 0:
                break
            if merger.drift:
                break
            if self._budget_exhausted():
                budget_hit = True
                log.warning("scraper0_page_budget", loads=self.page_loads, budget=self._page_load_budget,
                            runner_exhausted=self._runner_exhausted)
                break
            inp = search_input(
                spec,
                max_posts=min(MAX_POSTS_PER_CALL, cap + len(merger.posts)),
                settings=s,
                permalinks_left=max(0, s.scrape_permalink_max_per_keyword - merger.permalink_attempts),
            )
            reaction = self._call("search_posts", inp)
            if reaction.kind == "ok":
                merger.add(pass_result(reaction.output or {}, keyword=keyword, usage=reaction.usage,
                                       runner_reported=reaction.runner_reported))
                continue
            self._add_partial(merger, reaction, keyword)
            if reaction.kind == "page_budget":
                budget_hit = True
                break
            self._short = short_links(merger.posts)
            self._raise_for(reaction, "search_posts", lambda: merger.result(budget_hit=budget_hit))
        self._short = short_links(merger.posts)
        return merger.result(budget_hit=budget_hit)

    @staticmethod
    def _add_partial(merger: PassMerger, reaction: Reaction, keyword: str) -> None:
        if isinstance(reaction.partial, dict):
            merger.add(pass_result(reaction.partial, keyword=keyword, usage=reaction.usage,
                                   runner_reported=reaction.runner_reported))

    def _raise_for(self, reaction: Reaction, action: str, partial: Callable[[], KeywordScrapeResult | None]) -> None:
        """Map a non-ok terminal reaction onto the errors the jobs already handle (capability table)."""
        kind = reaction.kind
        if kind == "safety":
            url = reaction.safety_url or self._base
            raise AccountSafetyStop(reaction.safety_kind or "rate_limited", url, partial=partial())
        if kind == "session_missing":
            raise SessionMissing(f"scraper0:{self._runner_name}", message=self._render(reaction, action))
        if kind in ("unavailable", "bad_input", "cooldown", "busy"):
            if kind == "bad_input":
                # code + the refused field's name only: scraper0's message may quote the input (a keyword, a slug)
                log.error("scraper0_invalid_input", action=action, code=reaction.code,
                          field=invalid_field(reaction.message))
            raise BackendUnavailable(self._render(reaction, action), code=reaction.code,
                                     cooldown_until=reaction.cooldown_until)
        if kind == "lost":
            raise RunnerLost("scraper0 runner stopped answering mid-call — retry later", partial=partial())
        if kind == "cancelled":
            raise CancelledRead(partial=partial())
        # page_error and anything unknown. The jobs prefix "Page error: " themselves, so the message never carries it.
        raise ScrapeError(page_error_detail(reaction.message) or "scraper0 could not read the page", partial=partial())

    def capture_links(self, refs: Sequence[str]) -> LinkCaptureResult:
        """Resolve the copied ``lnkd.in`` links of ``refs`` (of the last scan). No scraper0 call, no page load."""
        cap = self._settings.scrape_permalink_max_per_keyword
        if cap <= 0 or not refs:
            return LinkCaptureResult()
        wanted: dict[str, str] = {}
        for ref in refs:
            if ref in self._short and ref not in wanted:
                wanted[ref] = self._short[ref]
            if len(wanted) >= cap:
                break
        if not wanted:
            return LinkCaptureResult()
        return resolve_links(wanted, base=self._base, budget_s=float(self._settings.scraper0_short_link_budget_s),
                             resolve=self._resolver)

    def search(self, keyword: str, max_posts: int) -> KeywordScrapeResult:
        """``scan`` then ``capture_links`` for every post (old callers)."""
        result = self.scan(keyword, max_posts)
        if not result.posts or self._settings.scrape_permalink_max_per_keyword <= 0:
            return result
        captured = self.capture_links([p.source_ref for p in result.posts])
        return replace(
            result,
            posts=apply_links(result.posts, captured.links),
            permalink_attempts=result.permalink_attempts + captured.attempts,
            permalinks_found=result.permalinks_found + captured.found,
        )

    # ------------------------------------------------------------------ watch / company page
    def scan_profile(self, slug: str, max_posts: int) -> KeywordScrapeResult:
        """One ``recent_activity`` call for ``in/<h>`` | ``company/<s>``. No breaker (``watch_job`` has its own)."""
        self._client_or_raise()
        s = self._settings
        name = f"watch:{slug}"
        if self._runner_exhausted:  # the runner's page loads today were used up at the pre-flight: no call
            log.warning("scraper0_page_budget", loads=self.page_loads, budget=self._page_load_budget,
                        runner_exhausted=True)
            return KeywordScrapeResult(keyword=name, posts=[], scrolls=0, parse_errors=0, drift_warning=False,
                                       stop_reason="page_budget")
        inp = activity_input(slug, max_posts=max(1, min(max_posts, s.watch_max_posts_per_profile)), settings=s)
        reaction = self._call("recent_activity", inp)
        if reaction.kind == "ok":
            return pass_result(reaction.output or {}, keyword=name, usage=reaction.usage,
                               runner_reported=reaction.runner_reported)
        partial = (
            pass_result(reaction.partial, keyword=name, usage=reaction.usage, runner_reported=reaction.runner_reported)
            if isinstance(reaction.partial, dict) else None
        )
        if reaction.kind == "page_budget":
            base = partial or KeywordScrapeResult(keyword=name, posts=[], scrolls=0, parse_errors=0, drift_warning=False)
            return replace(base, stop_reason="page_budget")
        self._raise_for(reaction, "recent_activity", lambda: partial)
        raise AssertionError("unreachable")  # pragma: no cover

    def read_company_page(self, slug: str) -> CompanyPageText:
        """One ``company_page_text`` call (used by the CLI check; research has its own step)."""
        self._client_or_raise()
        if self._budget_exhausted():
            raise ScrapeError("The daily LinkedIn page-load budget is used up")
        reaction = self._call("company_page_text", company_input(slug))
        if reaction.kind != "ok":
            if reaction.kind == "page_budget":
                raise ScrapeError("The daily LinkedIn page-load budget is used up")
            self._raise_for(reaction, "company_page_text", lambda: None)
        page = company_page(reaction.output or {})
        if not (page.text or "").strip():
            raise ScrapeError(f"The company page {slug} had no readable text")
        return page


__all__ = ["INTERVAL_RETRIES", "Scraper0Searcher"]
