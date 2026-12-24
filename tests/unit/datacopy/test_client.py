"""DataClient (pull-data / push-data): bearer header, typed payloads, retry/backoff on outages, no retry on 4xx."""

from __future__ import annotations

import httpx
import pytest

from sales0.datacopy import protocol as p
from sales0.datacopy.client import ServerUnavailable, DataApiError, DataAuthError, DataClient

IMPORTED = {"ok": True, "data": {"received": 1, "inserted": 1, "updated": 0}}


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make(handler, ft: FakeTime | None = None, **kw) -> DataClient:
    ft = ft or FakeTime()
    return DataClient(
        "https://hosted.example/",
        "tok-123",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=ft.sleep,
        clock=ft.clock,
        **kw,
    )


def rows() -> p.ImportBatchRequest:
    return p.ImportBatchRequest(table="keywords", rows=[{"id": 1, "text": "ai workshop"}])


def test_sends_bearer_token_and_json_and_parses_the_typed_reply() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=IMPORTED)

    assert make(handler).import_batch(rows()).inserted == 1
    req = seen[0]
    assert req.url == "https://hosted.example/api/data/import/batch"
    assert req.headers["authorization"] == "Bearer tok-123"
    assert req.headers["content-type"] == "application/json"
    assert b'"table":"keywords"' in req.content


def test_retries_outages_with_exponential_backoff_then_succeeds() -> None:
    ft = FakeTime()
    outcomes = iter([httpx.ConnectError("down"), httpx.Response(503), httpx.Response(502), httpx.Response(200, json=IMPORTED)])

    def handler(request: httpx.Request) -> httpx.Response:
        item = next(outcomes)
        if isinstance(item, Exception):
            raise item
        return item

    client = make(handler, ft)
    assert client.import_batch(rows()).inserted == 1
    assert ft.sleeps == [1.0, 2.0, 4.0]


def test_gives_up_after_the_outage_budget() -> None:
    ft = FakeTime()

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow")

    client = make(handler, ft, outage_budget_s=10.0)
    with pytest.raises(ServerUnavailable):
        client.import_batch(rows())
    assert sum(ft.sleeps) <= 10.0 and len(ft.sleeps) >= 2


def test_4xx_is_permanent_and_carries_the_envelope_message() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(409, json={"error": {"code": "table_not_importable", "message": "member_sessions is not importable."}})

    with pytest.raises(DataApiError) as exc:
        make(handler).import_batch(rows())
    assert exc.value.code == "table_not_importable" and "member_sessions" in exc.value.message and len(calls) == 1


def test_401_is_an_auth_error_and_not_retried() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(401, json={"error": {"code": "unauthorized", "message": "bad token"}})

    with pytest.raises(DataAuthError):
        make(handler).export_manifest()
    assert len(calls) == 1
