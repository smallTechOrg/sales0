"""Pure scaffold checks: settings, pricing, clock, filters, envelope, LLM adapter logic.

No network: the adapter is exercised with a fake SDK object.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from sales0.clock import local_day_bounds_utc, local_month_bounds_utc, local_today
from sales0.config import REPO_ROOT, Settings, StartupError, check_startup
from sales0.errors import DomainError
from sales0.llm import LLMAuthError, LLMBadResponse, LLMModelNotFound, LLMTransientError
from sales0.llm.pricing import cost_usd_micros
from sales0.web.envelope import err, ok
from sales0.web.templating import ago, usd, verdict_label

FAKE_KEY = SecretStr("not-a-real-key")


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {"llm_api_key": FAKE_KEY, **overrides}
    return Settings(_env_file=None, **values)


# --------------------------------------------------------------------------- settings
def test_settings_defaults_match_the_configuration_table(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("SALES0_"):
            monkeypatch.delenv(key)
    s = Settings(_env_file=None)
    assert s.llm_model == "claude-haiku-5-5"
    assert (s.host, s.port) == ("127.0.0.1", 8765)
    assert s.llm_max_output_tokens == 900 and s.llm_max_retries == 3 and s.llm_timeout_s == 30
    assert (s.llm_price_input_usd_per_mtok, s.llm_price_output_usd_per_mtok) == (0.10, 0.50)
    assert s.database_url == "sqlite:///data/sales0.db"
    assert s.resolved_database_url == f"sqlite:///{(REPO_ROOT / 'data/sales0.db').as_posix()}"
    assert s.data_path == REPO_ROOT / "data"
    assert s.timezone == "Asia/Kolkata" and s.linkedin_mode == "live" and s.log_format == "json"
    assert s.linkedin_browser_channel == "auto" and s.scrape_date_filter == "past-week"
    assert (s.scrape_max_keywords_per_run, s.scrape_max_posts_per_keyword) == (40, 80)
    assert (s.scrape_max_posts_per_day, s.scrape_max_runs_per_day) == (2000, 2)  # fixscrape D: conservative default (was 4)
    assert (s.fewshot_max_examples, s.fewshot_text_chars, s.triage_max_input_chars) == (6, 600, 4000)
    assert s.api_key_present is False


def test_enum_env_values_strip_inline_comments_and_whitespace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SALES0_LINKEDIN_MODE", "  fixture   # offline demo")
    monkeypatch.setenv("SALES0_LOG_FORMAT", "Console # dev")
    s = make_settings()
    assert s.linkedin_mode == "fixture"
    assert s.log_format == "console"


def test_invalid_linkedin_mode_fails_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SALES0_LINKEDIN_MODE", "staging")
    with pytest.raises(ValidationError):
        make_settings()


def test_inverted_delay_range_is_rejected() -> None:
    with pytest.raises(ValidationError):
        make_settings(scrape_delay_min_s=10, scrape_delay_max_s=2)


def test_api_key_is_never_rendered_by_repr_or_dump() -> None:
    s = make_settings()
    assert "not-a-real-key" not in repr(s)
    assert "not-a-real-key" not in str(s.model_dump())
    assert s.api_key_present is True


def test_startup_refuses_missing_key_and_public_host() -> None:
    with pytest.raises(StartupError, match="SALES0_LLM_API_KEY"):
        check_startup(Settings(_env_file=None, llm_api_key=None))
    with pytest.raises(StartupError, match="SALES0_ZER0_ISSUER"):
        check_startup(make_settings(host="0.0.0.0"))
    check_startup(make_settings(host="localhost"))


# --------------------------------------------------------------------------- pricing / clock / filters
def test_cost_formula_is_tokens_times_price_per_mtok_in_micros() -> None:
    s = make_settings()
    assert cost_usd_micros(1500, 200, s) == 250  # 1500 x $0.10 + 200 x $0.50 per MTok
    assert cost_usd_micros(0, 0, s) == 0
    with pytest.raises(ValueError):
        cost_usd_micros(-1, 0, s)


def test_local_today_uses_the_configured_timezone() -> None:
    late_utc = datetime(2026, 10, 27, 20, 0, tzinfo=UTC)  # 01:30 next day in Kolkata
    assert local_today("Asia/Kolkata", late_utc) == date(2026, 10, 28)
    start, end = local_day_bounds_utc("Asia/Kolkata", late_utc)
    assert end - start == timedelta(days=1) and start <= late_utc < end
    m_start, m_end = local_month_bounds_utc("Asia/Kolkata", datetime(2026, 12, 15, tzinfo=UTC))
    assert m_start.month == 11 and m_end.year == 2026 and m_end.month == 12  # IST midnight is previous UTC day


def test_usd_filter_shows_four_decimals_below_one_cent() -> None:
    assert usd(1200) == "$0.0012"
    assert usd(0) == "$0.00"
    assert usd(1_234_567) == "$1.23"
    assert usd(None) == "—"


def test_ago_and_verdict_label_filters() -> None:
    now = datetime(2026, 10, 27, 12, 0, tzinfo=UTC)
    assert ago(now - timedelta(seconds=5), now) == "just now"
    assert ago(now - timedelta(hours=3), now) == "3h ago"
    assert ago(None, now) == "never"
    assert verdict_label("genuine") == "Genuine" and verdict_label(None) == "Not triaged"


def test_envelope_shapes_and_domain_error() -> None:
    assert json.loads(ok({"a": 1}).body) == {"ok": True, "data": {"a": 1}}
    bad = err("not_found", "Gone.", 404)
    assert bad.status_code == 404
    assert json.loads(bad.body) == {"ok": False, "error": {"code": "not_found", "message": "Gone."}}
    exc = DomainError("job_busy", "LinkedIn is busy.", 409)
    assert (exc.code, exc.message, exc.http_status) == ("job_busy", "LinkedIn is busy.", 409)


# --------------------------------------------------------------------------- check-llm CLI
class _FakePingClient:
    outcome: Any = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.args = args

    def ping(self) -> Any:
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


@pytest.mark.parametrize(
    ("exc", "label"),
    [
        (LLMAuthError("The AI provider rejected the key (HTTP 401)"), "auth"),
        (LLMModelNotFound("Model 'x' not found — check SALES0_LLM_MODEL"), "model-not-found"),
        (LLMTransientError("LLM unavailable — retry later (APITimeoutError)"), "transient"),
        (LLMBadResponse("The AI provider rejected the request (HTTP 400)"), "bad-response"),
    ],
)
def test_check_llm_prints_typed_error_line_and_exits_1(
    exc: Exception, label: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sales0.llm.openai_adapter as adapter
    from sales0 import cli

    fake = type("Fake", (_FakePingClient,), {"outcome": exc})
    monkeypatch.setattr(adapter, "OpenAICompatibleClient", fake)
    assert cli.main(["check-llm"]) == 1
    out = capsys.readouterr()
    assert out.out == ""
    error_line = [x for x in out.err.splitlines() if x.startswith("LLM ERROR")]
    assert error_line == [f"LLM ERROR type={label} {exc}"]


def test_check_llm_success_line_is_unchanged(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import sales0.llm.openai_adapter as adapter
    from sales0 import cli
    from sales0.config import get_settings

    monkeypatch.setenv("SALES0_LLM_API_KEY", "r0-not-a-real-key")
    fake = type("Fake", (_FakePingClient,), {"outcome": SimpleNamespace(input_tokens=9, output_tokens=2)})
    monkeypatch.setattr(adapter, "OpenAICompatibleClient", fake)
    assert cli.main(["check-llm"]) == 0
    assert capsys.readouterr().out == f"LLM OK provider=openai model={get_settings().llm_model} input_tokens=9 output_tokens=2\n"
