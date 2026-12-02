"""The wire shape of every request sales0 sends to router0 (Chat Completions).

claude-haiku-5-5 rejects (HTTP 400) any sampling or extended-thinking parameter: temperature, top_p, top_k,
thinking / budget_tokens. These tests drive the router0 client over an ``httpx.MockTransport`` and inspect the exact
JSON body it would put on the wire, so a stray kwarg anywhere in the stack is caught.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from sales0.config import ROUTER0_BASE_URL, Settings
from sales0.llm import LLMAuthError, StructuredRequest
from sales0.llm.openai_adapter import OpenAICompatibleClient
from sales0.llm.provider import deployment_config, server_config

FORBIDDEN_KEYS = frozenset({"temperature", "top_p", "top_k", "thinking", "budget_tokens"})


def _all_keys(value: Any) -> set[str]:
    """Every dict key at any depth of a decoded JSON body."""
    if isinstance(value, dict):
        keys = set(value)
        for child in value.values():
            keys |= _all_keys(child)
        return keys
    if isinstance(value, list):
        return set().union(*(_all_keys(v) for v in value)) if value else set()
    return set()


def _tool_reply(model: str = "claude-haiku-5-5") -> dict[str, Any]:
    return {
        "id": "chatcmpl-test", "object": "chat.completion", "model": model,
        "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "call_1", "type": "function",
                            "function": {"name": "record_echo", "arguments": json.dumps({"word": "hi"})}}]}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
    }  # fmt: skip


def _text_reply() -> dict[str, Any]:
    return {"id": "chatcmpl-ping", "model": "claude-haiku-5-5", "usage": {"prompt_tokens": 9, "completion_tokens": 2},
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "OK"}}]}  # fmt: skip


def _settings() -> Settings:
    return Settings(_env_file=None, llm_api_key=SecretStr("r0-not-a-real-key"))


def _client(reply: dict[str, Any]) -> tuple[OpenAICompatibleClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=reply)

    settings = _settings()
    http = httpx.Client(transport=httpx.MockTransport(handler))
    return OpenAICompatibleClient(deployment_config(settings), settings, http=http, sleep=lambda _s: None), seen


def _request(**overrides: Any) -> StructuredRequest:
    values: dict[str, Any] = dict(
        feature="triage",
        system="sys",
        messages=[{"role": "user", "content": "hi"}],
        tool_name="record_echo",
        tool_description="Echo",
        input_schema={"type": "object", "properties": {"word": {"type": "string"}}, "required": ["word"]},
        max_tokens=50,
        prompt_version="t-v1",
    )
    return StructuredRequest(**{**values, **overrides})


def test_every_call_goes_to_router0_with_sales0s_key() -> None:
    client, seen = _client(_tool_reply())
    client.structured(_request())
    assert str(seen[0].url) == f"{ROUTER0_BASE_URL}/chat/completions"
    assert seen[0].headers["authorization"] == "Bearer r0-not-a-real-key"


def test_structured_body_has_no_sampling_or_thinking_params() -> None:
    client, seen = _client(_tool_reply())
    resp = client.structured(_request())
    assert resp.tool_input == {"word": "hi"}
    body = json.loads(seen[0].content)
    assert set(body) == {"model", "messages", "tools", "tool_choice", "max_tokens"}
    assert body["model"] == "claude-haiku-5-5"
    assert body["tool_choice"] == {"type": "function", "function": {"name": "record_echo"}}
    assert not (_all_keys(body) - {"word"}) & FORBIDDEN_KEYS


def test_ping_body_has_no_sampling_or_thinking_params() -> None:
    client, seen = _client(_text_reply())
    assert client.ping().text == "OK"
    body = json.loads(seen[0].content)
    assert set(body) == {"model", "messages", "max_tokens"}
    assert not _all_keys(body) & FORBIDDEN_KEYS


def test_effort_is_never_sent() -> None:
    client, seen = _client(_tool_reply())
    client.structured(_request(effort="low"))
    body = json.loads(seen[0].content)
    assert "output_config" not in body and not _all_keys(body) & FORBIDDEN_KEYS


@pytest.mark.parametrize("bad", ["minimal", "", "LOW", 3])
def test_effort_rejects_values_outside_the_allowed_set(bad: Any) -> None:
    with pytest.raises(ValidationError):
        _request(effort=bad)


def test_research_model_override_is_sent_and_priced_with_the_research_price() -> None:
    client, seen = _client(_tool_reply("claude-sonnet-5-5"))
    base = client.structured(_request())
    over = client.structured(_request(model="claude-sonnet-5-5"))
    assert json.loads(seen[0].content)["model"] == "claude-haiku-5-5"
    assert json.loads(seen[1].content)["model"] == "claude-sonnet-5-5"
    s = Settings(_env_file=None)
    assert base.cost_usd_micros == round(100 * s.llm_price_input_usd_per_mtok + 20 * s.llm_price_output_usd_per_mtok)
    assert over.cost_usd_micros == round(100 * s.research_price_input_usd_per_mtok + 20 * s.research_price_output_usd_per_mtok)
    assert over.cost_usd_micros > base.cost_usd_micros


def test_without_sales0s_router0_key_no_client_is_built() -> None:
    with pytest.raises(LLMAuthError, match="SALES0_LLM_API_KEY"):
        OpenAICompatibleClient(server_config(Settings(_env_file=None, llm_api_key=None)), Settings(_env_file=None))
