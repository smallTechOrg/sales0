"""The record/replay layer (tests/llm_cassette.py) driven by a fake "real" router0: no network, no key."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from sales0.config import Settings
from sales0.llm import LLMAuthError, LLMTransientError, StructuredRequest
from sales0.llm.openai_adapter import OpenAICompatibleClient
from sales0.llm.provider import deployment_config
from tests import llm_cassette as lc


def _reply(tool_input: dict[str, Any], *, rid: str = "chatcmpl-1", prompt_tokens: int = 10) -> dict[str, Any]:
    return {
        "id": rid, "object": "chat.completion", "model": "claude-haiku-5-5",
        "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "call_1", "type": "function",
                            "function": {"name": "record_word", "arguments": json.dumps(tool_input)}}]}}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 5},
    }  # fmt: skip


class FakeRouter0(httpx.BaseTransport):
    """Stands in for the real router0 when recording."""

    def __init__(self, script: list[Any]) -> None:
        self.script, self.calls = list(script), []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(json.loads(request.read()))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, tuple):
            return httpx.Response(item[0], json=item[1])
        return httpx.Response(200, json=item)


def _req(word: str = "hello", system: str = "sys 2026-10-29T10:00:00Z") -> StructuredRequest:
    return StructuredRequest(
        feature="ping", system=system, messages=[{"role": "user", "content": f"Word: {word}"}],
        tool_name="record_word", tool_description="d",
        input_schema={"type": "object", "properties": {"word": {"type": "string"}}}, max_tokens=50, prompt_version="t-v1",
    )


def _client(path: Path, *, record: bool, script: list[Any] | None = None, key: str = "r0-real") -> OpenAICompatibleClient:
    settings = Settings(_env_file=None, llm_api_key=SecretStr(key), llm_max_retries=0)
    cassette = lc.Cassette(path, record=record, fresh=record)
    transport = lc.CassetteTransport(cassette, real=FakeRouter0(script or []))
    http = httpx.Client(transport=transport)
    return OpenAICompatibleClient(deployment_config(settings), settings, http=http, sleep=lambda _s: None)


def test_record_then_replay_round_trips_through_the_real_adapter(tmp_path: Path) -> None:
    path = tmp_path / "c.json"
    first = _client(path, record=True, script=[_reply({"word": "hello"})]).structured(_req())
    assert first.tool_input == {"word": "hello"} and path.exists()

    second = _client(path, record=False).structured(_req())  # nothing scripted: must not call out
    assert second.tool_input == {"word": "hello"}
    assert (second.input_tokens, second.output_tokens, second.cost_usd_micros) == (
        first.input_tokens, first.output_tokens, first.cost_usd_micros)
    assert second.request_id == "chatcmpl-1" and second.stop_reason == "tool_calls" and second.latency_ms > 0


def test_replay_ignores_dates_and_uuids_but_not_real_prompt_changes(tmp_path: Path) -> None:
    path = tmp_path / "c.json"
    _client(path, record=True, script=[_reply({"word": "a"})]).structured(_req())
    replay = _client(path, record=False)
    assert replay.structured(_req(system="sys 2031-01-02T03:04:05Z")).tool_input == {"word": "a"}
    with pytest.raises(lc.CassetteMiss):
        replay.structured(_req(word="different"))
    assert len(lc.MISSES) == 1 and "record_llm_cassettes.sh" in lc.MISSES[0]
    lc.MISSES.clear()


def test_repeated_identical_requests_replay_in_order_and_the_last_repeats(tmp_path: Path) -> None:
    path = tmp_path / "c.json"
    rec = _client(path, record=True, script=[_reply({"word": "x"}, prompt_tokens=700), _reply({"word": "x"}, prompt_tokens=7)])
    rec.structured(_req())
    rec.structured(_req())
    replay = _client(path, record=False)
    assert [replay.structured(_req()).input_tokens for _ in range(3)] == [700, 7, 7]


def test_errors_are_recorded_and_replayed_as_the_same_mapped_error(tmp_path: Path) -> None:
    path = tmp_path / "c.json"
    denied = (401, {"error": {"message": "invalid service token", "type": "auth"}})
    with pytest.raises(LLMAuthError):
        _client(path, record=True, script=[denied], key="r0-invalid-x").structured(_req())
    with pytest.raises(LLMAuthError, match="rejected the key"):
        _client(path, record=False, key="r0-invalid-x").structured(_req())


def test_transport_errors_are_recorded_and_replayed(tmp_path: Path) -> None:
    path = tmp_path / "c.json"
    with pytest.raises(LLMTransientError, match="could not be reached"):
        _client(path, record=True, script=[httpx.ConnectError("unreachable")]).structured(_req())
    assert json.loads(path.read_text())["entries"][0]["error"]["type"] == "ConnectError"
    with pytest.raises(LLMTransientError, match="could not be reached"):
        _client(path, record=False).structured(_req())


def test_a_bad_key_does_not_collide_with_the_good_key(tmp_path: Path) -> None:
    path = tmp_path / "c.json"
    _client(path, record=True, script=[_reply({"word": "ok"})]).structured(_req())
    with pytest.raises(lc.CassetteMiss):
        _client(path, record=False, key="r0-invalid").structured(_req())
    assert len(lc.MISSES) == 1
    lc.MISSES.clear()


def test_digit_only_differences_fall_back_to_the_loose_key(tmp_path: Path) -> None:
    path = tmp_path / "c.json"
    _client(path, record=True, script=[_reply({"word": "n"})]).structured(_req(word="run 41"))
    assert _client(path, record=False).structured(_req(word="run 4242")).tool_input == {"word": "n"}


def test_module_cassette_path_and_refresh_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    p = lc.cassette_path_for("tests/integration/suggest/test_real_haiku.py::test_x[a-b]")
    assert p == lc.CASSETTE_ROOT / "integration" / "suggest" / "test_real_haiku.json"
    monkeypatch.delenv(lc.REFRESH_ENV, raising=False)
    assert lc.refresh_mode() is False
    monkeypatch.setenv(lc.REFRESH_ENV, "1")
    assert lc.refresh_mode() is True


def test_install_swaps_and_restores_the_adapters_http_client(tmp_path: Path) -> None:
    from sales0.llm import openai_adapter

    real = openai_adapter.new_http_client
    undo = lc.install(tmp_path / "c.json", record=False)
    try:
        http = openai_adapter.new_http_client(timeout=1.0, headers={})
        assert isinstance(http._transport, lc.CassetteTransport)
    finally:
        undo()
    assert openai_adapter.new_http_client is real


def test_a_subprocess_gets_the_cassette_through_sitecustomize(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    env = {
        **os.environ,
        lc.FILE_ENV: str(tmp_path / "c.json"),
        lc.REFRESH_ENV: "0",
        "PYTHONPATH": os.pathsep.join([str(lc.BOOT_DIR), str(lc.REPO_ROOT)]),
    }
    code = ("from sales0.llm import openai_adapter; "
            "print(type(openai_adapter.new_http_client(timeout=1.0, headers={})._transport).__name__)")
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60, cwd=tmp_path)
    assert out.stdout.strip() == "CassetteTransport", out.stderr[-500:]
