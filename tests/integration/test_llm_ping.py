"""Real router0 calls with sales0's key from .env: the key and Haiku slug are alive, forced
tool use returns structured input, and bad key / unknown model map to clear errors."""

from __future__ import annotations

import subprocess
import sys

import pytest
from pydantic import SecretStr

from sales0.config import REPO_ROOT, get_settings
from sales0.llm import LLMAuthError, LLMModelNotFound, StructuredRequest, get_llm_client
from sales0.llm.openai_adapter import OpenAICompatibleClient
from sales0.llm.pricing import cost_usd_micros
from sales0.llm.provider import deployment_config

pytestmark = pytest.mark.llm


def test_ping_reaches_the_configured_haiku_model_and_costs_tokens() -> None:
    settings = get_settings()
    resp = get_llm_client().ping()
    assert resp.input_tokens > 0 and resp.output_tokens > 0
    assert resp.cost_usd_micros == cost_usd_micros(resp.input_tokens, resp.output_tokens, settings) > 0
    assert resp.model.startswith(settings.llm_model)
    assert resp.text and "ok" in resp.text.lower()
    assert resp.latency_ms > 0


def test_structured_call_returns_the_forced_tool_input() -> None:
    req = StructuredRequest(
        feature="ping",
        system="You classify short phrases. Always answer by calling the tool.",
        messages=[{"role": "user", "content": "Classify the phrase 'red apple': give the colour word and the fruit word."}],
        tool_name="record_phrase",
        tool_description="Record the colour and fruit mentioned in the phrase.",
        input_schema={
            "type": "object",
            "properties": {"colour": {"type": "string"}, "fruit": {"type": "string"}},
            "required": ["colour", "fruit"],
        },
        max_tokens=100,
        prompt_version="scaffold-test-v1",
        log_context={"input_summary": "red apple"},
    )
    resp = get_llm_client().structured(req)
    assert resp.tool_input is not None
    assert resp.tool_input["colour"].lower() == "red"
    assert resp.tool_input["fruit"].lower() == "apple"
    assert resp.stop_reason == "tool_calls"


def test_invalid_key_maps_to_llm_auth_error() -> None:
    bad = get_settings().model_copy(update={"llm_api_key": SecretStr("r0-invalid-scaffold-test")})
    with pytest.raises(LLMAuthError, match="SALES0_LLM_API_KEY"):
        OpenAICompatibleClient(deployment_config(bad), bad).ping()


def test_unknown_model_maps_to_llm_model_not_found() -> None:
    bad = get_settings().model_copy(update={"llm_model": "claude-haiku-does-not-exist-0"})
    with pytest.raises(LLMModelNotFound, match="claude-haiku-does-not-exist-0"):
        OpenAICompatibleClient(deployment_config(bad), bad).ping()


def test_check_llm_cli_prints_ok_with_the_model() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "sales0.cli", "check-llm"], cwd=REPO_ROOT, capture_output=True, text=True, timeout=90
    )
    assert result.returncode == 0, result.stderr[-1000:]
    assert result.stdout.startswith(f"LLM OK provider=openai model={get_settings().llm_model} input_tokens=")


def test_check_llm_cli_reports_a_typed_auth_error_for_a_bad_key() -> None:
    import os

    env = {**os.environ, "SALES0_LLM_API_KEY": "r0-invalid-cli-test"}
    result = subprocess.run(
        [sys.executable, "-m", "sales0.cli", "check-llm"], cwd=REPO_ROOT, capture_output=True, text=True, timeout=90, env=env
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert "LLM ERROR type=auth The AI provider rejected the key (HTTP 401) - check SALES0_LLM_API_KEY" in result.stderr
    assert "r0-invalid-cli-test" not in result.stderr


def test_check_llm_cli_reports_model_not_found_for_an_unknown_slug() -> None:
    import os

    env = {**os.environ, "SALES0_LLM_MODEL": "claude-haiku-does-not-exist-0"}
    result = subprocess.run(
        [sys.executable, "-m", "sales0.cli", "check-llm"], cwd=REPO_ROOT, capture_output=True, text=True, timeout=90, env=env
    )
    assert result.returncode == 1
    assert "LLM ERROR type=model-not-found Model 'claude-haiku-does-not-exist-0'" in result.stderr
