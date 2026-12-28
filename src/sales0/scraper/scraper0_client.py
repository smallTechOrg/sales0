"""HTTP client for scraper0 (SMA-187 Phase 4: scraper0 as a second LinkedIn read backend).

Binding wire contract: ``web-scraper/spec/sales0-integration.md`` (read only). Design: ``architecture.md`` →
``## scraper0 backend (SMA-187 Phase 4)`` → Client. No database, no LinkedIn: only scraper0's own API.

- Only the three read actions (``ALLOWED_ACTIONS``) can ever be submitted; anything else is a ``ValueError``.
- Every submit uses ``timeout_s`` 0 (the job is followed with :meth:`Scraper0Client.job`).
- Retries (``max_retries``, backoff ``min(2**n, 8)`` s ±25 % jitter, never past ``deadline``): GET on transport
  errors and on 500 / 502 / 504 / a 503 without ``error.code``; a submit with an ``Idempotency-Key`` the same way
  (scraper0 answers the job the first one queued); any other POST only when the request never reached scraper0
  (``ConnectError`` / ``ConnectTimeout``). An answer with an ``error.code`` (any status) and any 429 are answers,
  never retried here.
- The API key lives only in the ``X-API-Key`` header of the one ``httpx.Client``: never logged, never in an
  exception's text or a ``repr``. ``run_as`` (an email) is never logged either.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote, urlsplit

import httpx

from sales0 import __version__
from sales0.logging import get_logger
from sales0.scraper.errors import BackendUnavailable

if TYPE_CHECKING:
    from sales0.config import Settings

log = get_logger("sales0.scraper.scraper0_client")

ALLOWED_ACTIONS: frozenset[str] = frozenset({"search_posts", "recent_activity", "company_page_text"})
SITE_ID = "linkedin-com"
NOT_CONFIGURED_MESSAGE = "scraper0 is not configured (SALES0_SCRAPER0_BASE_URL, SALES0_SCRAPER0_API_KEY)"
KEY_REFUSED_MESSAGE = "scraper0 refused SALES0_SCRAPER0_API_KEY"
JOB_NOT_FOUND = "job_not_found"
BACKOFF_BASE_S = 1.0
BACKOFF_MAX_S = 8.0
_RETRY_STATUSES = frozenset({500, 502, 504})
# The backoff sleep used when a client is built without ``sleep=`` (e.g. ``from_settings``); resolved at call time so a
# test can replace it (``tests/support/fake_scraper0.py``).
SLEEP: Callable[[float], None] = time.sleep


@dataclass(frozen=True)
class Scraper0Target:
    account_id: int
    run_as: str = field(repr=False)  # the person's scraper0 sign-in email: never in a repr / log line


@dataclass(frozen=True)
class RunnerInfo:
    """One Runner of ``GET /v1/runners`` (P3.12), leniently parsed."""

    runner_id: str
    name: str | None
    email: str = field(repr=False)  # never in a repr / log line
    status: str
    busy: bool
    agent_version: str | None
    session_state: str | None  # sessions["linkedin-com"].state
    page_loads_today: int | None
    page_loads_cap: int | None
    cooldown_kind: str | None  # pacing["linkedin-com"].cooldown.kind
    cooldown_until: datetime | None  # pacing["linkedin-com"].cooldown.until
    last_seen_at: datetime | None = None  # tie-break between several runners of one person


@dataclass(frozen=True)
class V2Answer:
    status: int
    body: dict
    retry_after_header: float | None


@dataclass(frozen=True)
class JobAnswer:
    job_id: str
    status: str
    error_code: str | None
    error: str | None
    result: dict | None


class Scraper0Error(Exception):
    """scraper0 could not be used at all: ``unreachable`` (network / timeout / 5xx without a code, after retries)
    or ``auth`` (401 / 403). Raised, never returned. The text never carries the key."""

    def __init__(self, kind: Literal["unreachable", "auth"], message: str) -> None:
        self.kind: Literal["unreachable", "auth"] = kind
        self.message: str = message
        super().__init__(message)

    def __repr__(self) -> str:
        return f"Scraper0Error({self.kind!r}, {self.message!r})"


# ------------------------------------------------------------------ lenient parsing helpers


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def parse_iso(value: Any) -> datetime | None:
    """An ISO 8601 instant → an aware UTC datetime (naive = UTC); anything else → None."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def retry_after_seconds(value: str | None, *, now: datetime | None = None) -> float | None:
    """A ``Retry-After`` header (delta seconds or an HTTP date) → seconds (≥ 0), else None."""
    if not value or not value.strip():
        return None
    text = value.strip()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - (now or datetime.now(timezone.utc))).total_seconds())


def runner_from_json(raw: Any) -> RunnerInfo | None:
    """One Runner dict → ``RunnerInfo``; None when it names no account email (unusable)."""
    if not isinstance(raw, dict):
        return None
    account = _dict(raw.get("account"))
    email = _str(account.get("email"))
    if email is None:
        return None
    session = _dict(_dict(raw.get("sessions")).get(SITE_ID))
    pacing = _dict(_dict(raw.get("pacing")).get(SITE_ID))
    cooldown = _dict(pacing.get("cooldown"))
    return RunnerInfo(
        runner_id=str(raw.get("id") or raw.get("runner_id") or ""),
        name=_str(raw.get("name")) or _str(account.get("name")),
        email=email.strip(),
        status=_str(raw.get("status")) or "unknown",
        busy=raw.get("busy") is True,
        agent_version=_str(raw.get("agent_version")),
        session_state=_str(session.get("state")),
        page_loads_today=_int(pacing.get("page_loads_today")),
        page_loads_cap=_int(pacing.get("page_loads_cap")),
        cooldown_kind=_str(cooldown.get("kind")),
        cooldown_until=parse_iso(cooldown.get("until")),
        last_seen_at=parse_iso(raw.get("last_seen_at")) or parse_iso(raw.get("paired_at")) or parse_iso(raw.get("created_at")),
    )


def _error_code(body: Any) -> str | None:
    return _str(_dict(_dict(body).get("error")).get("code"))


def _json_body(resp: httpx.Response) -> dict:
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


# ------------------------------------------------------------------ the client


def display_host(url: str) -> str:
    """The host of ``url`` for people-facing text ("scraper0 at <host> did not answer"): host[:port] only, never
    any ``user:pass@`` userinfo, path or query (an IPv6 host is bracketed)."""
    raw = (url or "").strip()
    try:
        parts = urlsplit(raw)
        hostname, port = parts.hostname, parts.port
    except ValueError:  # a malformed port or IPv6 bracket
        hostname, port = None, None
    if hostname:
        host = f"[{hostname}]" if ":" in hostname else hostname
        return f"{host}:{port}" if port is not None else host
    netloc = raw.split("//", 1)[-1].split("/", 1)[0]
    return netloc.rpartition("@")[2]


class Scraper0Client:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout_s: float = 15,
        connect_timeout_s: float = 5,
        max_retries: int = 3,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] | None = None,
        rng: random.Random | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        base = (base_url or "").strip().rstrip("/")
        if not base or not api_key:
            raise BackendUnavailable(NOT_CONFIGURED_MESSAGE, code="not_configured")
        self._base = base
        self._host = display_host(base)
        self._timeout_s = float(timeout_s)
        self._connect_timeout_s = float(connect_timeout_s)
        self._max_retries = max(0, int(max_retries))
        self._sleep: Callable[[float], None] = sleep if sleep is not None else (lambda s: SLEEP(s))
        self._rng = rng or random.Random()
        self._clock = clock
        self._http = httpx.Client(
            base_url=base,
            headers={"X-API-Key": api_key, "User-Agent": f"sales0/{__version__}", "Accept": "application/json"},
            timeout=httpx.Timeout(self._timeout_s, connect=self._connect_timeout_s),
            follow_redirects=False,
            transport=transport,
        )

    @classmethod
    def from_settings(cls, settings: Settings, *, transport: httpx.BaseTransport | None = None,
                      clock: Callable[[], float] = time.monotonic) -> Scraper0Client:
        """A client on ``SALES0_SCRAPER0_*``. ``clock`` is the clock every ``deadline=`` of this client is read on
        (the hosted step driver passes its own, so a step's time limit and the client's are one clock)."""
        base = getattr(settings, "scraper0_base_url", None)
        key = getattr(settings, "scraper0_api_key_value", None)
        if key is None:
            secret = getattr(settings, "scraper0_api_key", None)
            key = secret.get_secret_value() if hasattr(secret, "get_secret_value") else secret
        configured = getattr(settings, "scraper0_configured", None)
        if configured is None:
            configured = bool(base) and bool(key)
        if not configured or not base or not key:
            raise BackendUnavailable(NOT_CONFIGURED_MESSAGE, code="not_configured")
        return cls(
            str(base),
            str(key),
            timeout_s=getattr(settings, "scraper0_timeout_s", 15),
            connect_timeout_s=getattr(settings, "scraper0_connect_timeout_s", 5),
            max_retries=getattr(settings, "scraper0_max_retries", 3),
            transport=transport,
            clock=clock,
        )

    def __repr__(self) -> str:
        return f"Scraper0Client(base_url={self._base!r}, api_key_present=True)"

    __str__ = __repr__

    @property
    def host(self) -> str:
        return self._host

    @property
    def clock(self) -> Callable[[], float]:
        """The monotonic clock ``deadline=`` instants of this client are compared with."""
        return self._clock

    def __enter__(self) -> Scraper0Client:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    # -------------------------------------------------------------- transport + retries

    def _unreachable(self) -> Scraper0Error:
        return Scraper0Error("unreachable", f"scraper0 at {self._host} did not answer")

    def _timeout(self, deadline: float | None) -> httpx.Timeout:
        if deadline is None:
            return httpx.Timeout(self._timeout_s, connect=self._connect_timeout_s)
        left = max(0.1, deadline - self._clock())
        return httpx.Timeout(min(self._timeout_s, left), connect=min(self._connect_timeout_s, left))

    def _backoff(self, attempt: int, deadline: float | None) -> bool:
        """Sleep before retry ``attempt`` (1-based); False when the deadline would be passed (no retry)."""
        wait = min(BACKOFF_BASE_S * 2 ** (attempt - 1), BACKOFF_MAX_S) * self._rng.uniform(0.75, 1.25)
        if deadline is not None and self._clock() + wait >= deadline:
            return False
        self._sleep(wait)
        return True

    def _log(self, method: str, path: str, *, status: int | None, code: str | None, attempt: int, started: float,
             action: str | None = None, job_id: str | None = None, error: str | None = None) -> None:
        fields: dict[str, Any] = dict(
            method=method, path=path, action=action, status=status, code=code, job_id=job_id,
            latency_ms=int((self._clock() - started) * 1000), attempt=attempt, api_key_present=True,
        )
        if error:
            fields["error"] = error
        if status is None or status >= 400:
            log.warning("scraper0_call", **fields)
        else:
            log.info("scraper0_call", **fields)

    def _request(self, method: str, path: str, *, json: dict | None = None, deadline: float | None = None,
                 action: str | None = None, job_id: str | None = None, key: str | None = None) -> httpx.Response:
        """One request with the retry policy above. 401 / 403 → ``Scraper0Error("auth")``; exhausted retries or a
        non-retryable transport failure → ``Scraper0Error("unreachable")``. A submit with an ``Idempotency-Key``
        (``key``) is resent like a GET: scraper0 answers the job the first one queued."""
        resend = method == "GET" or key is not None
        headers = {"Idempotency-Key": key} if key is not None else None
        attempt = 0
        while True:
            attempt += 1
            if deadline is not None and self._clock() >= deadline:
                raise self._unreachable()
            started = self._clock()
            try:
                resp = self._http.request(method, path, json=json, headers=headers, timeout=self._timeout(deadline))
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                # never reached scraper0: safe to resend, even a submit
                self._log(method, path, status=None, code=None, attempt=attempt, started=started, action=action,
                          job_id=job_id, error=type(exc).__name__)
                if attempt > self._max_retries or not self._backoff(attempt, deadline):
                    raise self._unreachable() from None
                continue
            except httpx.TransportError as exc:
                self._log(method, path, status=None, code=None, attempt=attempt, started=started, action=action,
                          job_id=job_id, error=type(exc).__name__)
                # a POST without a key may have reached scraper0: never resent
                if not resend or attempt > self._max_retries or not self._backoff(attempt, deadline):
                    raise self._unreachable() from None
                continue
            body = _json_body(resp)
            code = _error_code(body) or _str(_dict(body.get("data")).get("error_code"))
            self._log(method, path, status=resp.status_code, code=code, attempt=attempt, started=started,
                      action=action, job_id=job_id)
            if resp.status_code in (401, 403):
                raise Scraper0Error("auth", KEY_REFUSED_MESSAGE)
            transient = resp.status_code in _RETRY_STATUSES or (resp.status_code == 503 and _error_code(body) is None)
            if not transient:
                return resp
            if not resend or attempt > self._max_retries or not self._backoff(attempt, deadline):
                raise self._unreachable()

    # -------------------------------------------------------------- API

    def runners(self, *, deadline: float | None = None) -> list[RunnerInfo]:
        """``GET /v1/runners``: the tenant's runners (unparseable entries dropped)."""
        resp = self._request("GET", "/v1/runners", deadline=deadline)
        if resp.status_code != 200:
            raise Scraper0Error("unreachable", f"scraper0 at {self._host} did not answer (HTTP {resp.status_code})")
        data = _json_body(resp).get("data")
        rows = data if isinstance(data, list) else []
        return [r for r in (runner_from_json(x) for x in rows) if r is not None]

    def find_runner(self, run_as: str, *, deadline: float | None = None) -> RunnerInfo | None:
        """The runner of ``run_as`` (email compared case-insensitively after strip); several → the online one,
        else the most recently seen; none → None."""
        want = (run_as or "").strip().casefold()
        if not want:
            return None
        mine = [r for r in self.runners(deadline=deadline) if r.email.strip().casefold() == want]
        if not mine:
            return None
        epoch = datetime.min.replace(tzinfo=timezone.utc)
        mine.sort(key=lambda r: (r.status == "online", r.last_seen_at or epoch), reverse=True)
        return mine[0]

    def submit(self, action: str, input: dict, run_as: str, *, key: str | None = None,
               deadline: float | None = None) -> V2Answer:
        """``POST /v2/sites/linkedin-com/actions/{action}/read`` with ``timeout_s`` 0. Every answer that is not a
        transport failure, a 5xx without a code or 401 / 403 is returned as a ``V2Answer`` (callers react to it).
        ``key`` (``scraper0_adapt.read_key``) names this one call: sent again with it, scraper0 answers the job it
        already queued, so a lost answer is asked for again instead of given up."""
        if action not in ALLOWED_ACTIONS:
            raise ValueError(f"scraper0 action not allowed: {action!r}")
        path = f"/v2/sites/{SITE_ID}/actions/{action}/read"
        resp = self._request("POST", path, json={"input": dict(input), "run_as": run_as, "timeout_s": 0},
                             deadline=deadline, action=action, key=key)
        return V2Answer(status=resp.status_code, body=_json_body(resp),
                        retry_after_header=retry_after_seconds(resp.headers.get("retry-after")))

    def job(self, job_id: str, *, deadline: float | None = None) -> JobAnswer:
        """``GET /v1/jobs/{job_id}``; 404 → status ``failed``, error_code ``job_not_found``."""
        path = f"/v1/jobs/{quote(job_id, safe='')}"
        resp = self._request("GET", path, deadline=deadline, job_id=job_id)
        if resp.status_code == 404:
            return JobAnswer(job_id=job_id, status="failed", error_code=JOB_NOT_FOUND,
                             error="scraper0 no longer knows this job", result=None)
        if resp.status_code != 200:
            raise Scraper0Error("unreachable", f"scraper0 at {self._host} did not answer (HTTP {resp.status_code})")
        data = _dict(_json_body(resp).get("data"))
        result = data.get("result")
        return JobAnswer(
            job_id=job_id,
            status=_str(data.get("status")) or "unknown",
            error_code=_str(data.get("error_code")),
            error=_str(data.get("error")),
            result=result if isinstance(result, dict) else None,
        )

    def cancel(self, job_id: str, *, deadline: float | None = None) -> None:
        """``POST /v1/jobs/{job_id}/cancel``: best effort (a failure is logged, never raised). Only ever called for
        sales0's own job on an admin Stop. ``deadline`` bounds it, retries included, like every other call."""
        path = f"/v1/jobs/{quote(job_id, safe='')}/cancel"
        try:
            self._request("POST", path, deadline=deadline, job_id=job_id)
        except Scraper0Error as exc:
            log.warning("scraper0_cancel_failed", job_id=job_id, kind=exc.kind)
