"""SALES0_LLM_BASE_URL + SALES0_LLM_API_KEY (+ SALES0_LLM_MODEL): the deployment sets the AI provider (e.g. router0).

It outranks the AI settings page's stored choice, the page shows it read-only and refuses to save, every model the app
asks for is sent by name and priced with the app's own per-model prices, and the Anthropic key is not needed. A fake
endpoint stands in for the gateway (no network).
"""

from __future__ import annotations

import json
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from sales0.config import check_startup, get_settings, reset_settings
from sales0.db.engine import session_scope
from sales0.db.models import AiProviderConfig, TeamMember
from sales0.llm import StructuredRequest, get_llm_client, health, provider, reset_llm_client, supports_web_search
from sales0.llm.openai_adapter import OpenAICompatibleClient
from sales0.web.app import create_app
from tests.integration.web.test_ai_settings import FORM, _fake_http, _ok

GATEWAY = "https://api.router0.example/v1"
KEY = "r0-sk-deployment-secret-5555"


@pytest.fixture
def deployed(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("SALES0_LLM_BASE_URL", GATEWAY)
    monkeypatch.setenv("SALES0_LLM_API_KEY", KEY)
    monkeypatch.setenv("SALES0_LLM_MODEL", "claude-haiku-5-5")
    reset_settings()
    reset_llm_client()
    yield
    reset_settings()
    reset_llm_client()


@pytest.fixture
def web(db_url: str, deployed: None) -> Iterator[TestClient]:
    with session_scope() as db:
        db.add(TeamMember(name="Ada Admin", email="ada@example.com", role="admin"))
    health.reset()
    with TestClient(create_app()) as c:
        yield c
    health.reset()


def _req(model: str | None = None) -> StructuredRequest:
    return StructuredRequest(feature="research", system="s", messages=[{"role": "user", "content": "u"}],
                             tool_name="record", tool_description="d", input_schema={"type": "object"}, max_tokens=50,
                             prompt_version="t-v1", model=model)  # fmt: skip


def test_the_deployments_endpoint_is_the_provider_and_outranks_the_stored_row(web: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    with session_scope() as db:
        db.add(AiProviderConfig(id=1, provider="openai", base_url="https://other.example/v1", model="gpt-other"))
    provider.reset()

    cfg = provider.current(refresh=True)
    assert cfg.source == "deployment" and cfg.base_url == GATEWAY and cfg.model == "claude-haiku-5-5"
    assert KEY not in repr(cfg)
    assert supports_web_search() is False
    seen = _fake_http(monkeypatch, _ok)
    reset_llm_client()
    client = get_llm_client()
    assert isinstance(client, OpenAICompatibleClient)

    resp = client.structured(_req())
    assert seen[-1].headers["authorization"] == f"Bearer {KEY}" and str(seen[-1].url) == f"{GATEWAY}/chat/completions"
    assert json.loads(seen[-1].content)["model"] == "claude-haiku-5-5"
    s = get_settings()
    assert resp.cost_usd_micros == round(5 * s.llm_price_input_usd_per_mtok + 2 * s.llm_price_output_usd_per_mtok)


def test_research_and_keyword_models_are_sent_by_name_and_priced_as_themselves(web: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _fake_http(monkeypatch, _ok)
    reset_llm_client()
    client = get_llm_client()
    s = get_settings()

    research = client.structured(_req(s.research_model))
    assert json.loads(seen[-1].content)["model"] == s.research_model == "claude-sonnet-5-5"
    assert research.cost_usd_micros == round(5 * s.research_price_input_usd_per_mtok + 2 * s.research_price_output_usd_per_mtok)

    ideas = client.structured(_req(s.keyword_ideas_model))
    assert json.loads(seen[-1].content)["model"] == s.keyword_ideas_model == "claude-opus-5-5"
    assert ideas.cost_usd_micros == round(5 * s.keyword_ideas_price_input_usd_per_mtok + 2 * s.keyword_ideas_price_output_usd_per_mtok)


def test_the_page_says_so_and_saving_is_refused(web: TestClient) -> None:
    page = web.get("/settings/ai")
    assert page.status_code == 200
    assert 'id="ai-managed"' in page.text and "SALES0_LLM_BASE_URL" in page.text and GATEWAY in page.text
    assert 'id="ai-settings-form"' not in page.text and KEY not in page.text

    resp = web.post("/settings/ai", data=FORM, follow_redirects=False)
    assert resp.status_code == 409 and "set by the deployment" in resp.text
    with session_scope() as db:
        assert db.get(AiProviderConfig, 1) is None


def test_the_test_button_checks_the_deployments_endpoint(web: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _fake_http(monkeypatch, _ok)
    page = web.post("/settings/ai/test", data={})
    assert page.status_code == 200 and 'id="ai-test-result"' in page.text and "Working" in page.text
    assert seen and all(str(r.url).startswith(GATEWAY) for r in seen)
    assert KEY not in page.text


def test_the_server_boots_without_an_anthropic_key(deployed: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SALES0_ANTHROPIC_API_KEY", " ")
    reset_settings()
    s = get_settings()
    assert not s.api_key_present and s.llm_from_deployment
    check_startup(s)  # no StartupError about the Anthropic key


def test_partly_set_means_the_page_decides(monkeypatch: pytest.MonkeyPatch, db_url: str) -> None:
    monkeypatch.setenv("SALES0_LLM_BASE_URL", GATEWAY)
    monkeypatch.delenv("SALES0_LLM_API_KEY", raising=False)
    reset_settings()
    reset_llm_client()
    try:
        assert provider.deployment_config() is None
        assert provider.current(refresh=True).source == "server"
    finally:
        reset_settings()
        reset_llm_client()
