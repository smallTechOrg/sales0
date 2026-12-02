"""Record/replay for the real-model ("llm"-marked) tests.

The seam is the HTTP client of the router0 adapter (``sales0.llm.openai_adapter.new_http_client``):
everything the app does around the HTTP call (retries, cost, ``llm_calls`` rows, error mapping, logging)
still runs for real; only ``POST {SALES0_LLM_BASE_URL}/chat/completions`` is answered from a cassette.

* Default (replay): the test's cassette ``tests/fixtures/llm_cassettes/<test module path>.json``
  (shared by the module's tests) answers each request, keyed by a hash of the exact request body. No key, no network, ~0 s.
  A request the cassette does not hold FAILS with the command to re-record.
  A module with no cassette file at all is skipped (reason names the recorder) unless ``SALES0_TEST_LLM_STRICT=1``.
* ``SALES0_TEST_LLM_REFRESH=1`` (record): router0 is called for real (needs sales0's router0 key in
  ``SALES0_LLM_API_KEY``) and the cassette is rewritten. Use ``scripts/record_llm_cassettes.sh``.

Wiring (tests/conftest.py)::

    pytest_plugins = ["tests.llm_cassette"]

The plugin swaps ``new_http_client`` for every test marked ``llm`` (not ``eval``, not ``e2e``), so
``get_llm_client()``, ``OpenAICompatibleClient(...)`` and monkeypatched keys all go through the cassette.
Subprocesses (``python -m sales0.cli check-llm``) are covered through ``sitecustomize`` (see
``tests/llm_cassette_boot``): the plugin exports the cassette path/mode and a PYTHONPATH to it.

Keying: sha256 of the canonical JSON of the request body with ISO dates/timestamps and UUIDs masked, plus a key
class ("ok" or "bad" for a key containing "invalid"), so the bad-key tests do not collide with the good ones.
A second, looser key (all digits masked) is the fallback so ids / counters in prompts do not break replay.
Repeated identical requests replay the recorded responses in order (the last one repeats).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CASSETTE_ROOT = REPO_ROOT / "tests" / "fixtures" / "llm_cassettes"
BOOT_DIR = Path(__file__).resolve().parent / "llm_cassette_boot"
REFRESH_ENV = "SALES0_TEST_LLM_REFRESH"
STRICT_ENV = "SALES0_TEST_LLM_STRICT"  # 1: a module without a cassette FAILS (CI) instead of skipping
FILE_ENV = "SALES0_LLM_CASSETTE_FILE"  # exported for subprocesses
RECORD_HINT = (
    "re-record locally with sales0's router0 key in SALES0_LLM_API_KEY: scripts/record_llm_cassettes.sh "
    "(SALES0_TEST_LLM_REFRESH=1)"
)

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|\b[0-9a-f]{32}\b")
_DIGITS = re.compile(r"\d+")


def refresh_mode() -> bool:
    return os.environ.get(REFRESH_ENV, "") in {"1", "true", "yes"}


def key_class(api_key: str | None) -> str:
    """'bad' for a key containing 'invalid' (the bad-key tests), else 'ok'. Takes a key or an Authorization header."""
    return "bad" if api_key and "invalid" in api_key.lower() else "ok"


def tool_of(params: dict[str, Any]) -> str | None:
    """The forced function's name (Chat Completions ``tool_choice``), for the cassette entry and miss messages."""
    choice = params.get("tool_choice")
    if isinstance(choice, dict):
        return (choice.get("function") or {}).get("name")
    tools = params.get("tools") or []
    return ((tools[0] or {}).get("function") or {}).get("name") if tools else None


def _canonical(params: dict[str, Any], kclass: str) -> str:
    raw = json.dumps({"k": kclass, "p": params}, sort_keys=True, default=str, ensure_ascii=False)
    return _UUID.sub("<uuid>", _DATE.sub("<date>", raw))


_LOOPBACK_PORT = re.compile(r"127\.0\.0\.1:(\d{2,5})")


def loopback_port(params: dict[str, Any]) -> str | None:
    """The first ``127.0.0.1:<port>`` in the request (a fixture site on a per-run port), else None."""
    m = _LOOPBACK_PORT.search(json.dumps(params, default=str, ensure_ascii=False))
    return m.group(1) if m else None


def request_keys(params: dict[str, Any], kclass: str = "ok") -> tuple[str, str]:
    """(exact key, loose key). The loose key also masks every run of digits."""
    canon = _canonical(params, kclass)
    return (
        hashlib.sha256(canon.encode()).hexdigest()[:24],
        hashlib.sha256(_DIGITS.sub("#", canon).encode()).hexdigest()[:24],
    )


# ---------------------------------------------------------------------------- serialisation
def _response_record(response: httpx.Response) -> dict[str, Any]:
    try:
        body: Any = response.json()
    except ValueError:
        body = response.text
    rec: dict[str, Any] = {"status": response.status_code, "body": body}
    retry_after = response.headers.get("retry-after")
    if retry_after is not None:
        rec["retry_after"] = retry_after
    return {"response": rec}


def _error_record(exc: Exception) -> dict[str, Any]:
    return {"error": {"type": type(exc).__name__, "message": str(exc)}}


def _rebuild_error(rec: dict[str, Any], request: httpx.Request) -> Exception:
    cls = getattr(httpx, rec["type"], None)
    if isinstance(cls, type) and issubclass(cls, httpx.TransportError):
        return cls(rec["message"], request=request)
    return httpx.ConnectError(rec["message"], request=request)


# ---------------------------------------------------------------------------- the cassette
class CassetteMiss(AssertionError):
    pass


MISSES: list[str] = []  # callers may swallow the miss (e.g. a broad except): the fixture fails the test on any


class Cassette:
    def __init__(self, path: Path, *, record: bool, fresh: bool = False) -> None:
        self.path = path
        self.record = record
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}
        self.entries: list[dict[str, Any]] = []
        if not record:
            self.entries = self._read()
        elif fresh:
            self.path.unlink(missing_ok=True)

    def reset_counters(self) -> None:
        with self._lock:
            self._counts.clear()

    def _read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        return list(json.loads(self.path.read_text())["entries"])

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"entries": self.entries}, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
        tmp.replace(self.path)

    def add(self, params: dict[str, Any], kclass: str, result: dict[str, Any]) -> None:
        exact, loose = request_keys(params, kclass)
        summary = (params.get("messages") or [{}])[-1].get("content", "")
        entry = {"key": exact, "loose": loose, "model": params.get("model"), "tool": tool_of(params),
                 "lport": loopback_port(params),
                 "preview": (summary if isinstance(summary, str) else json.dumps(summary))[:120], **result}
        with self._lock:
            self.entries = [*self._read(), entry] if self.path.exists() else [*self.entries, entry]
            self._write()

    def lookup(self, params: dict[str, Any], kclass: str) -> dict[str, Any]:
        exact, loose = request_keys(params, kclass)
        with self._lock:
            for field, key in (("key", exact), ("loose", loose)):
                hits = [e for e in self.entries if e[field] == key]
                if hits:
                    n = self._counts.get(key, 0)
                    self._counts[key] = n + 1
                    return hits[min(n, len(hits) - 1)]
        miss = CassetteMiss(
            f"no recorded LLM response for this request in {self.path.as_posix().replace(REPO_ROOT.as_posix() + '/', '')} "
            f"(key {exact}, model {params.get('model')}, tool {tool_of(params)}); {RECORD_HINT}"
        )
        MISSES.append(str(miss))
        raise miss


class CassetteTransport(httpx.BaseTransport):
    """Answers the router0 adapter's ``POST .../chat/completions`` from the cassette (or, recording, from router0)."""

    def __init__(self, cassette: Cassette, *, real: httpx.BaseTransport | None = None) -> None:
        self.cassette = cassette
        self._real = real

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        params = json.loads(request.read() or b"{}")
        kclass = key_class(request.headers.get("authorization"))
        if self.cassette.record:
            return self._record(request, params, kclass)
        rec = self.cassette.lookup(params, kclass)
        time.sleep(0.002)  # the adapter reports latency_ms from a monotonic clock; keep it > 0
        if "error" in rec:
            raise _rebuild_error(rec["error"], request)
        data = rec["response"]
        body = data["body"]
        # A fixture site listens on a different port every run: point the recorded URLs at this run's port.
        old, new = rec.get("lport"), loopback_port(params)
        if old and new and old != new:
            body = json.loads(json.dumps(body).replace(f"127.0.0.1:{old}", f"127.0.0.1:{new}"))
        headers = {"retry-after": "0"} if data["status"] >= 400 else {}
        if isinstance(body, str):
            return httpx.Response(data["status"], text=body, headers=headers, request=request)
        return httpx.Response(data["status"], json=body, headers=headers, request=request)

    def _record(self, request: httpx.Request, params: dict[str, Any], kclass: str) -> httpx.Response:
        if self._real is None:
            self._real = httpx.HTTPTransport()
        try:
            response = self._real.handle_request(request)
            response.read()
        except Exception as exc:  # noqa: BLE001 - recorded, then re-raised unchanged
            self.cassette.add(params, kclass, _error_record(exc))
            raise
        self.cassette.add(params, kclass, _response_record(response))
        return response


# ---------------------------------------------------------------------------- patching
def cassette_path_for(nodeid: str) -> Path:
    """One cassette per test MODULE (tests/integration/suggest/test_real_haiku.py ->
    <root>/integration/suggest/test_real_haiku.json). Tests share it (order- and xdist-independent
    lookup by request hash); the per-test replay counters make repeated identical requests replay in order."""
    rel = Path(nodeid.partition("::")[0]).with_suffix("")
    if rel.parts and rel.parts[0] == "tests":
        rel = Path(*rel.parts[1:])
    return CASSETTE_ROOT / rel.with_suffix(".json")


ACTIVE: Cassette | None = None  # the cassette installed for the running module
_RESET: set[Path] = set()  # record mode: cassettes already wiped in this process


def install(path: Path, *, record: bool, fresh: bool = True) -> Any:
    """Swap the router0 adapter's ``new_http_client`` process-wide; returns an undo callable."""
    from sales0.llm import openai_adapter

    real_factory = openai_adapter.new_http_client
    fresh = record and fresh and path not in _RESET
    _RESET.add(path)
    cassette = Cassette(path, record=record, fresh=fresh)

    def factory(*, timeout: float, headers: dict[str, str]) -> httpx.Client:
        return httpx.Client(timeout=timeout, headers=headers, transport=CassetteTransport(cassette))

    global ACTIVE
    openai_adapter.new_http_client = factory  # type: ignore[assignment]
    ACTIVE = cassette

    def undo() -> None:
        global ACTIVE
        openai_adapter.new_http_client = real_factory  # type: ignore[assignment]
        ACTIVE = None

    return undo


def install_from_env() -> None:
    """Called by tests/llm_cassette_boot/sitecustomize.py inside a test's subprocess."""
    path = os.environ.get(FILE_ENV)
    if path:
        install(Path(path), record=refresh_mode(), fresh=False)


# ---------------------------------------------------------------------------- pytest plugin
def _eligible(item: pytest.Item) -> bool:
    if item.get_closest_marker("llm") is None or item.get_closest_marker("eval") is not None:
        return False
    parts = Path(str(item.path)).parts
    return "e2e" not in parts and "eval" not in parts


def _missing_cassette_skips(path: Path) -> bool:
    return not path.exists() and os.environ.get(STRICT_ENV, "") not in {"1", "true"}


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Transition aid: an eligible llm test whose module has no cassette file yet is skipped (reason names the
    recorder). Decided at collection because module-scoped fixtures would otherwise run (and miss) first.
    CI sets SALES0_TEST_LLM_STRICT=1 to fail instead."""
    if refresh_mode():
        return
    for item in items:
        if _eligible(item) and _missing_cassette_skips(cassette_path_for(item.nodeid)):
            item.add_marker(pytest.mark.skip(reason=f"no LLM cassette yet for this module; {RECORD_HINT}"))


@pytest.fixture(autouse=True, scope="module")
def _llm_cassette_module(request: pytest.FixtureRequest) -> Any:
    """Swaps the router0 adapter's HTTP client for the whole module (module-scoped fixtures of real-model tests run
    before any function fixture) when it holds at least one eligible ``llm`` test."""
    module = request.node
    if not any(_eligible(i) for i in request.session.items if getattr(i, "module", None) is getattr(module, "obj", None)):
        yield None
        return
    record = refresh_mode()
    path = cassette_path_for(str(module.nodeid))
    mp = pytest.MonkeyPatch()
    MISSES.clear()
    if record:
        from sales0.config import get_settings, reset_settings

        reset_settings()
        if not get_settings().api_key_present:
            mp.undo()
            pytest.fail(f"{REFRESH_ENV}=1 needs sales0's real router0 key in SALES0_LLM_API_KEY")
    elif not os.environ.get("SALES0_LLM_API_KEY"):
        mp.setenv("SALES0_LLM_API_KEY", "r0-replay-dummy")  # replay needs no real key
    mp.setenv(FILE_ENV, str(path))
    mp.setenv(REFRESH_ENV, "1" if record else "0")
    mp.setenv("PYTHONPATH", os.pathsep.join(p for p in (str(BOOT_DIR), str(REPO_ROOT), os.environ.get("PYTHONPATH", "")) if p))
    undo = install(path, record=record)
    try:
        yield path
    finally:
        undo()
        mp.undo()


@pytest.fixture(autouse=True)
def _llm_cassette(request: pytest.FixtureRequest, _llm_cassette_module: Any) -> Any:
    """Per test: fresh replay counters, a clean settings/client, and the test FAILS on any cassette miss
    (a caller that swallows errors would otherwise hide it)."""
    if _llm_cassette_module is None or not _eligible(request.node):
        yield None
        return
    if ACTIVE is not None:
        ACTIVE.reset_counters()
    from sales0.config import reset_settings
    from sales0.llm import reset_llm_client

    reset_settings()
    reset_llm_client()
    MISSES.clear()
    yield _llm_cassette_module
    if MISSES:
        pytest.fail("; ".join(MISSES), pytrace=False)
