"""A fake scraper0 on ``httpx.MockTransport`` (architecture.md → ``## scraper0 backend`` → Fake scraper0).

No socket is ever opened: the transport answers in memory. Shapes follow the binding contract
(``web-scraper/spec/sales0-integration.md``) and scraper0's own server code (``error_response`` →
``{"error": {"code", "message", **extra}}``; ``job_public`` → ``{"data": {"id", "status", "error", "error_code",
"result", …}}``; ``runner_public`` → ``{"data": [Runner]}``). All people are fictional, all hosts ``*.example``
except LinkedIn's own URL shapes (needed for the URL rules) and ``lnkd.in`` short links (never fetched).

Usage::

    fake = FakeScraper0()
    fake.runners(fake.runner(email="asha@acme.example"))
    job_id = fake.queue_job("search_posts", fake.running(), fake.succeeded(fake.feed(posts=[fake.post()])))
    client = Scraper0Client(fake.base_url, fake.api_key, transport=fake.transport, sleep=lambda s: None)

``on_submit(action, *answers)`` queues ``/v2`` answers for an action (``Answer`` from :meth:`FakeScraper0.accepted`,
:meth:`FakeScraper0.v2_error`, :meth:`FakeScraper0.v2_ok`); ``job(job_id, *answers)`` queues successive
``GET /v1/jobs/{id}`` answers (the last one repeats). An action with nothing queued fails the test loudly
(``AssertionError`` out of the transport). ``fail_next(...)`` injects a transport error or a bare status;
``lose_answers(...)`` lets a submit queue its job and loses the answer. A submit repeated with its ``Idempotency-Key``
answers the job it queued before.

Every request is recorded (:attr:`FakeScraper0.requests`: ``method``, ``path``, ``json``, ``key_present``,
``key_ok``). The key itself is only compared with the expected sentinel, never stored.

Fixture: in a test module, ``from tests.support import fake_scraper0 as _fs0`` then ``fake_scraper0 = _fs0.fake_scraper0``
(a plain assignment, so ruff's F811 does not fire on the test argument) registers ``fake_scraper0``, which
sets ``SALES0_SCRAPER0_BASE_URL`` / ``SALES0_SCRAPER0_API_KEY`` (the sentinel) / ``SALES0_SCRAPER0_POLL_S=1``, resets the
settings cache and installs the transport as ``sales0.services.read_backend._transport`` (when that module exists).
"""

from __future__ import annotations

import copy
import itertools
import json
from collections import defaultdict, deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

BASE_URL = "http://127.0.0.1:5999"
# A sentinel tenant key: suites assert it appears in no log line, page or error body.
SENTINEL_KEY = "s0k_SENTINEL_do_not_log_7f3a9c21e5"
SITE = "linkedin-com"
LINKEDIN = "https://www.linkedin.com"
_ABSENT = object()


@dataclass
class Answer:
    status: int
    body: Any
    headers: dict[str, str] = field(default_factory=dict)

    def response(self, request: httpx.Request) -> httpx.Response:
        if isinstance(self.body, (bytes, str)):
            return httpx.Response(self.status, content=self.body, headers=self.headers, request=request)
        return httpx.Response(self.status, json=self.body, headers=self.headers, request=request)


@dataclass(frozen=True)
class Recorded:
    method: str
    path: str
    json: Any
    key_present: bool
    key_ok: bool
    idem_key: str | None = None  # the Idempotency-Key header

    @property
    def action(self) -> str | None:
        """The action of a ``POST /v2/sites/{site}/actions/{action}/read``, else None."""
        parts = self.path.strip("/").split("/")
        if self.method == "POST" and len(parts) == 6 and parts[:2] == ["v2", "sites"] and parts[3] == "actions" \
                and parts[5] == "read":
            return parts[4]
        return None


def load_fixture(name: str) -> dict:
    """A recorded synthetic answer from ``tests/fixtures/scraper0/<name>.json``."""
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "fixtures" / "scraper0" / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))


class FakeScraper0:
    def __init__(self, *, api_key: str = SENTINEL_KEY, base_url: str = BASE_URL,
                 on_request: Callable[[httpx.Request], None] | None = None) -> None:
        self.api_key = api_key
        self.base_url = base_url
        self.requests: list[Recorded] = []
        self.on_request = on_request  # e.g. advance a fake clock per request (latency)
        self.refuse_key = False  # every request → 401
        self._runners: list[dict] = []
        self._runners_answer: Answer | None = None
        self._submits: dict[str, deque[Answer]] = defaultdict(deque)
        self._jobs: dict[str, deque[Answer]] = {}
        self._last_job: dict[str, Answer] = {}
        self._failures: deque[Any] = deque()
        self._by_key: dict[tuple[str, str], tuple[Any, Answer]] = {}  # (action, Idempotency-Key) → (body, its job)
        self._lost: deque[type[Exception]] = deque()
        self._cancel_hook: dict[str, Answer] = {}
        self._ids = itertools.count(1)
        self.backoff_sleeps: list[float] = []
        self.transport = httpx.MockTransport(self._handle)

    # -------------------------------------------------------------- recorded traffic

    @property
    def submitted_actions(self) -> list[str]:
        return [r.action for r in self.requests if r.action is not None]

    @property
    def submits(self) -> list[Recorded]:
        return [r for r in self.requests if r.action is not None]

    @property
    def cancels(self) -> list[str]:
        return [r.path.split("/")[3] for r in self.requests if r.method == "POST" and r.path.endswith("/cancel")]

    @property
    def polls(self) -> list[str]:
        return [r.path.split("/")[3] for r in self.requests
                if r.method == "GET" and r.path.startswith("/v1/jobs/")]

    def new_job_id(self) -> str:
        return f"job_fake{next(self._ids):04d}"

    # -------------------------------------------------------------- configuration

    def runners(self, *runners: dict) -> FakeScraper0:
        """Set the ``GET /v1/runners`` answer (a list of :meth:`runner` dicts)."""
        self._runners = [copy.deepcopy(r) for r in runners]
        self._runners_answer = None
        return self

    def runners_answer(self, answer: Answer) -> FakeScraper0:
        self._runners_answer = answer
        return self

    def on_submit(self, action: str, *answers: Answer) -> FakeScraper0:
        self._submits[action].extend(answers)
        return self

    def job(self, job_id: str, *answers: Answer | dict) -> FakeScraper0:
        """Queue successive poll answers for ``job_id`` (a dict is a job ``data`` → 200; the last answer repeats)."""
        q = self._jobs.setdefault(job_id, deque())
        for a in answers:
            q.append(a if isinstance(a, Answer) else Answer(200, {"data": {**a, "id": job_id}}))
        return self

    def queue_job(self, action: str, *job_answers: Answer | dict, job_id: str | None = None) -> str:
        """Queue a 202 for ``action`` and the job's poll answers; returns the job id."""
        jid = job_id or self.new_job_id()
        self.on_submit(action, self.accepted(jid))
        self.job(jid, *job_answers)
        return jid

    def on_cancel(self, job_id: str, answer: Answer | dict) -> FakeScraper0:
        """After ``POST /v1/jobs/{job_id}/cancel`` the job answers ``answer`` (e.g. :meth:`cancelled`)."""
        self._cancel_hook[job_id] = answer if isinstance(answer, Answer) else Answer(200, {"data": {**answer, "id": job_id}})
        return self

    def fail_next(self, *failures: type[Exception] | Exception | int | Answer) -> FakeScraper0:
        """The next requests fail: an httpx exception (class or instance) is raised, an int answers that bare
        status (no JSON code), an ``Answer`` is sent as is."""
        self._failures.extend(failures)
        return self

    def lose_answers(self, *failures: type[Exception]) -> FakeScraper0:
        """The next submits REACH scraper0 (their job is queued) but their answer is lost on the way back."""
        self._lost.extend(failures)
        return self

    # -------------------------------------------------------------- builders: runners

    @staticmethod
    def runner(*, email: str = "asha@acme.example", name: str = "Asha's laptop", status: str = "online",
               busy: bool = False, session: str | None = "ok", page_loads_today: int = 0, page_loads_cap: int = 2000,
               cooldown: dict | None = None, runner_id: str = "run_fake01", agent_version: str = "0.4.0",
               last_seen_at: str = "2026-12-23T08:00:00+00:00") -> dict:
        sessions = {SITE: {"state": session, "checked_at": last_seen_at}} if session is not None else {}
        return {
            "id": runner_id, "name": name,
            "account": {"user_id": "usr_fake01", "email": email, "name": "Asha Rao"},
            "mine": False, "status": status, "busy": busy, "platform": "darwin", "agent_version": agent_version,
            "token_prefix": "s0r_ab12", "created_at": "2026-12-01T08:00:00+00:00",
            "paired_at": "2026-12-01T08:00:00+00:00", "last_seen_at": last_seen_at,
            "sessions": sessions,
            "pacing": {SITE: {"page_loads_today": page_loads_today, "page_loads_cap": page_loads_cap,
                              "cooldown": cooldown}},
        }

    # -------------------------------------------------------------- builders: FeedResult

    @staticmethod
    def post(n: int = 1, **fields: Any) -> dict:
        """A FeedResult Post (P3.2), fictional. ``short_link=True`` gives the live shape: the copied link is a
        ``lnkd.in/p/<code>`` in ``raw_card.copied_url`` and ``url`` falls back to the author's profile."""
        short = fields.pop("short_link", False)
        handle = f"meera-iyer-{n}"
        profile = f"{LINKEDIN}/in/{handle}"
        search = f"{LINKEDIN}/search/results/content/?keywords=hiring%20ai%20trainer"
        urn = f"urn:li:activity:73000000000000{n:05d}"
        post: dict[str, Any] = {
            "source_ref": urn,
            "url": f"{LINKEDIN}/feed/update/{urn}/",
            "link_kind": "post",
            "author_name": f"Meera Iyer {n}",
            "author_profile_url": profile,
            "author_headline": "L&D lead at Acme Example",
            "posted_relative": "2d",
            "posted_date": "2026-12-21",
            "text": f"We are hiring an AI trainer for a 2-day workshop (post {n}). DM me.",
            "search_url": search,
            "truncated": False,
            "raw_card": {"inner_text": f"Meera Iyer {n}\nWe are hiring an AI trainer", "reactions": 3,
                         "links": [profile], "strategy": "sdui", "card_index": n - 1},
        }
        if short:
            post["source_ref"] = f"ck:fakeKey{n:04d}"
            post["url"] = profile
            post["link_kind"] = "profile"
            post["raw_card"]["copied_url"] = f"https://lnkd.in/p/fAk3{n:03d}"
            post["raw_card"]["component_key"] = f"fakeKey{n:04d}"
        post.update(fields)
        return post

    @staticmethod
    def feed(posts: Sequence[dict] = (), **fields: Any) -> dict:
        """A FeedResult (+ the ``search_posts`` extras); counters are consistent with ``posts`` unless overridden."""
        posts = list(posts)
        shorts = sum(1 for p in posts if isinstance((p.get("raw_card") or {}).get("copied_url"), str))
        out: dict[str, Any] = {
            "search_url": f"{LINKEDIN}/search/results/content/?keywords=hiring%20ai%20trainer",
            "posts": posts, "cards_found": len(posts), "no_results": False, "drift_warning": False,
            "strategy": "sdui" if posts else "none", "scrolls": 3, "expanded": 1, "parse_errors": 0,
            "field_misses": {}, "permalink_attempts": shorts, "permalinks_found": shorts, "short_links": shorts,
            "stop_reason": "no_growth", "keywords": "hiring ai trainer", "date_posted": "past-week",
            "sort": "date_posted", "page_loads": 1,
        }
        out.update(fields)
        return out

    @staticmethod
    def company_text(**fields: Any) -> dict:
        out = {"company": "acme-example", "company_url": f"{LINKEDIN}/company/acme-example/",
               "title": "Acme Example | LinkedIn", "url": f"{LINKEDIN}/company/acme-example/",
               "text": "Acme Example\nTraining and upskilling for teams\n120 employees", "page_loads": 1}
        out.update(fields)
        return out

    # -------------------------------------------------------------- builders: /v2 answers

    @staticmethod
    def accepted(job_id: str) -> Answer:
        return Answer(202, {"data": {"job_id": job_id}})

    @staticmethod
    def v2_ok(output: dict, *, usage: Any = _ABSENT, job_id: str = "job_sync01") -> Answer:
        data: dict[str, Any] = {"site_id": SITE, "action": "search_posts", "version": 1, "output": output,
                                "job_id": job_id, "run_as": "asha@acme.example"}
        if usage is not _ABSENT:
            data["usage"] = usage
        return Answer(200, {"data": data})

    @staticmethod
    def v2_error(status: int, code: str, message: str = "", *, headers: dict[str, str] | None = None,
                 absent: Sequence[str] = (), **extra: Any) -> Answer:
        """``{"error": {"code", "message", **extra}}``; ``job_id`` / ``safety`` / ``partial`` / ``usage`` default to
        an explicit null (the contract's 503 / 422 shape) unless named in ``absent``."""
        err: dict[str, Any] = {"code": code, "message": message or f"fake {code}"}
        if status in (503, 422) or code == "runner_rate_limited":
            for key in ("job_id", "safety", "partial", "usage"):
                err[key] = None
        err.update(extra)
        for key in absent:
            err.pop(key, None)
        return Answer(status, {"error": err}, dict(headers or {}))

    # -------------------------------------------------------------- builders: polled jobs (data of GET /v1/jobs)

    @staticmethod
    def running(**progress: Any) -> dict:
        return {"status": "running", "error": None, "error_code": None, "progress": progress, "result": None}

    @staticmethod
    def queued() -> dict:
        return {"status": "queued", "error": None, "error_code": None, "progress": {}, "result": None}

    @staticmethod
    def succeeded(output: dict, *, usage: Any = _ABSENT) -> dict:
        result: dict[str, Any] = {"data": output,
                                  "runner": {"runner_id": "run_fake01", "agent_version": "0.4.0", "duration_ms": 61000}}
        result["usage"] = ({"page_loads": 1, "scrolls": output.get("scrolls", 0), "expands": output.get("expanded", 0),
                            "menus": output.get("permalink_attempts", 0)} if usage is _ABSENT else usage)
        return {"status": "succeeded", "error": None, "error_code": None, "progress": {}, "result": result}

    @staticmethod
    def failed(code: str, *, message: str | None = None, status: str = "failed", partial: Any = _ABSENT,
               usage: Any = _ABSENT, safety: Any = _ABSENT, absent: Sequence[str] = (), null: Sequence[str] = (),
               result_null: bool = False, evidence_url: str | None = None) -> dict:
        """A failed (or cancelled) job's ``data``. ``partial`` is a FeedResult (wrapped as ``{"output": …}``).
        ``absent`` drops keys of ``result``; ``null`` sets them to null; ``result_null`` → ``data.result`` null (what
        the server records for ``runner_offline`` / ``runner_busy`` / ``runner_lost``)."""
        msg = message or f"fake {code}"
        if result_null:
            return {"status": status, "error": msg, "error_code": code, "progress": {}, "result": None}
        result: dict[str, Any] = {
            "error": {"code": code, "message": msg, "step": "posts",
                      "evidence": {"url": evidence_url or f"{LINKEDIN}/search/results/content/"}},
            "runner": {"runner_id": "run_fake01", "agent_version": "0.4.0", "duration_ms": 12000},
        }
        if partial is not _ABSENT:
            result["partial"] = {"output": partial} if partial is not None else None
        if usage is not _ABSENT:
            result["usage"] = usage
        if safety is not _ABSENT:
            result["safety"] = safety
        for key in absent:
            result.pop(key, None)
        for key in null:
            result[key] = None
        return {"status": status, "error": msg, "error_code": code, "progress": {}, "result": result}

    def cancelled(self, *, partial: Any = _ABSENT, before_start: bool = False) -> dict:
        if before_start:
            return {"status": "cancelled", "error": "cancelled", "error_code": None, "progress": {}, "result": None}
        return self.failed("cancelled", status="cancelled", partial=partial)

    # -------------------------------------------------------------- the transport

    def _handle(self, request: httpx.Request) -> httpx.Response:
        key = request.headers.get("x-api-key")
        body: Any = None
        if request.content:
            try:
                body = json.loads(request.content)
            except ValueError:
                body = request.content.decode("utf-8", "replace")
        path = request.url.path
        idem_key = request.headers.get("idempotency-key")
        self.requests.append(Recorded(request.method, path, body, key_present=bool(key), key_ok=key == self.api_key,
                                      idem_key=idem_key))
        if self.on_request is not None:
            self.on_request(request)
        if self._failures:
            failure = self._failures.popleft()
            if isinstance(failure, type) and issubclass(failure, Exception):
                raise failure("fake transport failure", request=request) if issubclass(failure, httpx.RequestError) \
                    else failure("fake transport failure")
            if isinstance(failure, Exception):
                raise failure
            if isinstance(failure, int):
                return httpx.Response(failure, content=b"<html>Bad gateway</html>", request=request)
            return failure.response(request)
        if self.refuse_key or key != self.api_key:
            return Answer(401, {"error": {"code": "unauthorized", "message": "API key required"}}).response(request)

        if request.method == "GET" and path == "/v1/runners":
            if self._runners_answer is not None:
                return self._runners_answer.response(request)
            return httpx.Response(200, json={"data": copy.deepcopy(self._runners)}, request=request)

        parts = path.strip("/").split("/")
        if request.method == "POST" and len(parts) == 6 and parts[:2] == ["v2", "sites"] and parts[3] == "actions" \
                and parts[5] == "read":
            action = parts[4]
            known = self._by_key.get((action, idem_key)) if idem_key else None
            if known is not None:  # scraper0's P3.15: the job the first call queued; another call is refused
                sent, answer = known
                if sent != body:
                    return self.v2_error(422, "invalid_input", "this Idempotency-Key was already used").response(request)
                data = {**answer.body["data"], "replayed": True}
                return Answer(answer.status, {"data": data}, answer.headers).response(request)
            q = self._submits.get(action)
            if not q:
                raise AssertionError(f"fake scraper0: no answer queued for a {action} submit")
            answer = q.popleft()
            if idem_key and answer.status in (200, 202):  # a refusal queued nothing: its key stays free
                self._by_key[(action, idem_key)] = (body, answer)
            if self._lost:
                lost = self._lost.popleft()
                raise lost("fake lost answer", request=request) if issubclass(lost, httpx.RequestError) else lost("fake lost answer")
            return answer.response(request)

        if len(parts) >= 3 and parts[:2] == ["v1", "jobs"]:
            job_id = parts[2]
            if request.method == "POST" and len(parts) == 4 and parts[3] == "cancel":
                hook = self._cancel_hook.pop(job_id, None)
                if hook is not None:
                    self._jobs[job_id] = deque([hook])
                return httpx.Response(200, json={"data": {"id": job_id, "status": "cancelling"}}, request=request)
            if request.method == "GET" and len(parts) == 3:
                q = self._jobs.get(job_id)
                if q is None:
                    return Answer(404, {"error": {"code": "not_found", "message": "job not found"}}).response(request)
                answer = q.popleft() if q else self._last_job.get(job_id)
                if answer is None:
                    raise AssertionError(f"fake scraper0: no poll answer queued for {job_id}")
                self._last_job[job_id] = answer
                return answer.response(request)

        return Answer(404, {"error": {"code": "not_found", "message": f"no route {request.method} {path}"}}).response(request)

    def client(self, **kwargs: Any):  # noqa: ANN201 - Scraper0Client (imported lazily)
        """A ``Scraper0Client`` on this transport (no sleeping by default)."""
        from sales0.scraper.scraper0_client import Scraper0Client

        kwargs.setdefault("sleep", lambda s: None)
        return Scraper0Client(self.base_url, self.api_key, transport=self.transport, **kwargs)


def set_scraper0_env(monkeypatch: pytest.MonkeyPatch, fake: FakeScraper0, *, poll_s: int = 1) -> None:
    monkeypatch.setenv("SALES0_SCRAPER0_BASE_URL", fake.base_url)
    monkeypatch.setenv("SALES0_SCRAPER0_API_KEY", fake.api_key)
    monkeypatch.setenv("SALES0_SCRAPER0_POLL_S", str(poll_s))
    from sales0.config import reset_settings

    reset_settings()


def install_transport(monkeypatch: pytest.MonkeyPatch, fake: FakeScraper0) -> bool:
    """Install ``fake.transport`` as ``sales0.services.read_backend._transport`` (False when that module is absent)."""
    try:
        from sales0.services import read_backend
    except ImportError:
        return False
    monkeypatch.setattr(read_backend, "_transport", fake.transport, raising=False)
    return True


@pytest.fixture
def fake_scraper0(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeScraper0]:
    """A configured fake scraper0: env set (sentinel key, poll 1 s), transport installed, ``time.sleep`` of the
    client and adapter modules made a no-op so no test waits."""
    fake = FakeScraper0()
    set_scraper0_env(monkeypatch, fake)
    install_transport(monkeypatch, fake)
    import sales0.scraper.scraper0_client as client_mod

    fake.backoff_sleeps = []
    monkeypatch.setattr(client_mod, "SLEEP", fake.backoff_sleeps.append)  # a client built without sleep= never waits
    yield fake
    from sales0.config import reset_settings

    reset_settings()


__all__ = ["Answer", "BASE_URL", "FakeScraper0", "Recorded", "SENTINEL_KEY", "fake_scraper0", "install_transport",
           "load_fixture", "set_scraper0_env"]
