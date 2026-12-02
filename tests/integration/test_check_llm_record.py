"""``sales0.cli check-llm --record``: one tiny call to the provider in use, recorded in ``llm_calls`` like the Health
page's AI check (used to prove a provider change end to end on the hosted database)."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from sales0 import cli
from sales0.db.engine import session_scope
from sales0.db.models import LlmCall
from sales0.llm import LLMAuthError, set_llm_client
from tests.support.fake_llm import FakeLLMClient


def test_a_working_provider_is_recorded_and_reported(db_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeLLMClient(script=[])
    set_llm_client(fake)
    try:
        assert cli.main(["check-llm", "--record"]) == 0
    finally:
        set_llm_client(None)
    out = capsys.readouterr().out
    with session_scope() as db:
        row = db.execute(select(LlmCall).where(LlmCall.feature == "ping")).scalar_one()
        assert row.status == "ok" and row.input_tokens == 8 and row.output_tokens == 2
    assert fake.pings == 1 and out.startswith(f"LLM OK recorded llm_calls.id={row.id} ")


class _Down:
    def ping(self):  # noqa: ANN201
        raise LLMAuthError("The AI provider rejected the key (HTTP 401)")


def test_a_failing_provider_is_recorded_as_an_error_and_exits_1(db_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    set_llm_client(_Down())  # type: ignore[arg-type]
    try:
        assert cli.main(["check-llm", "--record"]) == 1
    finally:
        set_llm_client(None)
    assert "LLM ERROR recorded status=error" in capsys.readouterr().err
    with session_scope() as db:
        assert db.execute(select(LlmCall.status).where(LlmCall.feature == "ping")).scalar_one() == "error"
