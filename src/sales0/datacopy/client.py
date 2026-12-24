"""HTTP client for ``/api/data/*``: bearer auth, retry with exponential backoff, typed payloads.

The hosted app scales to zero and can be redeployed half way, so a connection error, timeout or 429/5xx is retried
(1, 2, 4 ... 60 s) until ``outage_budget_s`` is used up; only then does ``ServerUnavailable`` escape. Any other 4xx is a
permanent ``DataApiError``. Every call is idempotent, which is what makes retrying safe.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any, TypeVar
from urllib.parse import urlencode

import httpx
from pydantic import BaseModel

from sales0.logging import get_logger
from sales0.datacopy import protocol as p

log = get_logger("sales0.datacopy.client")

T = TypeVar("T", bound=BaseModel)
RETRY_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})


class DataApiError(RuntimeError):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message = status, code, message


class DataAuthError(DataApiError):
    """401/403: the token is wrong. Retrying cannot help."""


class ServerUnavailable(RuntimeError):
    """The hosted app stayed unreachable for the whole outage budget."""


class DataClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        http: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        timeout_s: float = 120.0,
        outage_budget_s: float = 1800.0,
        backoff_max_s: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._http = http or httpx.Client(timeout=timeout_s)
        self._headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        self._sleep = sleep
        self._outage_budget_s = outage_budget_s
        self._backoff_max_s = backoff_max_s
        self._clock = clock

    def close(self) -> None:
        self._http.close()

    # ------------------------------------------------------------------ transport
    def _call(
        self, method: str, path: str, body: BaseModel | None, model: type[T],
    ) -> T:
        budget = self._outage_budget_s
        started = self._clock()
        delay = 1.0
        attempt = 0
        while True:
            attempt += 1
            try:
                response = self._send(method, path, body)
            except httpx.TransportError as exc:
                failure = f"{type(exc).__name__}"
            else:
                if response.status_code < 400:
                    body = response.json()
                    # the app's envelope is {"ok": true, "data": {...}}; accept a bare object too
                    return model.model_validate(body["data"] if isinstance(body, dict) and "data" in body else body)
                if response.status_code not in RETRY_STATUSES:
                    raise self._error(response)
                failure = f"HTTP {response.status_code}"
            elapsed = self._clock() - started
            if elapsed + delay > budget:
                raise ServerUnavailable(f"{self._base}{path} unreachable ({failure}) after {attempt} attempt(s)")
            log.warning("data_api_retry", path=path, failure=failure, attempt=attempt, wait_s=delay)
            self._sleep(delay)
            delay = min(delay * 2, self._backoff_max_s)

    def _send(self, method: str, path: str, body: BaseModel | None) -> httpx.Response:
        headers = dict(self._headers)
        content: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            content = body.model_dump_json().encode("utf-8")
        return self._http.request(method, self._base + path, headers=headers, content=content)

    @staticmethod
    def _error(response: httpx.Response) -> DataApiError:
        code, message = "error", response.text[:200]
        try:
            data: Any = response.json()
            err = data.get("error") if isinstance(data, dict) else None
            if isinstance(err, dict):
                code, message = str(err.get("code", code)), str(err.get("message", message))
            elif isinstance(data, dict) and "detail" in data:
                message = str(data["detail"])[:300]
        except ValueError:
            pass
        cls = DataAuthError if response.status_code in (401, 403) else DataApiError
        return cls(response.status_code, code, message)

    # ------------------------------------------------------------------ endpoints
    def import_batch(self, request: p.ImportBatchRequest) -> p.ImportBatchResponse:
        return self._call("POST", "/api/data/import/batch", request, p.ImportBatchResponse)

    def import_deck_chunk(self, request: p.ImportDeckChunkRequest) -> p.ImportDeckChunkResponse:
        return self._call("POST", "/api/data/import/deck-chunk", request, p.ImportDeckChunkResponse)

    def export_manifest(self) -> p.ExportManifest:
        return self._call("GET", "/api/data/export/manifest", None, p.ExportManifest)

    def export_batch(self, table: str, after: str | None = None, limit: int = 500) -> p.ExportBatch:
        query = {"table": table, "limit": str(limit), **({"after": after} if after else {})}
        return self._call("GET", "/api/data/export/batch?" + urlencode(query), None, p.ExportBatch)

    def import_finalize(self, request: p.ImportFinalizeRequest) -> p.ImportFinalizeResponse:
        return self._call("POST", "/api/data/import/finalize", request, p.ImportFinalizeResponse)
