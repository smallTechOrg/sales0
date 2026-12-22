"""SMA-187 Phase 4: the SALES0_SCRAPER0_* settings (defaults, bounds, URL rule, secrets, properties)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from sales0.config import Settings, check_startup

SENTINEL = "s0k_sentinel_never_logged_0123456789"


def make(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_defaults_leave_scraper0_off_and_the_numbers_at_the_spec_values() -> None:
    s = make()
    assert s.scraper0_base_url is None
    assert s.scraper0_api_key is None
    assert s.scraper0_configured is False
    assert s.scraper0_api_key_value is None
    assert s.scraper0_tick_token_value is None
    assert (s.scraper0_timeout_s, s.scraper0_connect_timeout_s, s.scraper0_max_retries) == (15, 5, 3)
    assert (s.scraper0_poll_s, s.scraper0_step_budget_s, s.scraper0_upload_batch) == (5, 20, 8)
    assert (s.scraper0_short_link_budget_s, s.scraper0_stale_s) == (8, 1800)


def test_configured_needs_both_url_and_key() -> None:
    assert make(scraper0_base_url="https://scraper0.example").scraper0_configured is False
    assert make(scraper0_api_key=SENTINEL).scraper0_configured is False
    s = make(scraper0_base_url="https://scraper0.example", scraper0_api_key=SENTINEL)
    assert s.scraper0_configured is True
    assert s.scraper0_api_key_value == SENTINEL


@pytest.mark.parametrize(
    ("raw", "stored"),
    [
        ("  https://scraper0.example/  ", "https://scraper0.example"),
        ("https://scraper0.example/base//", "https://scraper0.example/base"),
        ("http://127.0.0.1:5001", "http://127.0.0.1:5001"),
        ("http://localhost:5001/", "http://localhost:5001"),
        ("http://[::1]:5001", "http://[::1]:5001"),
        ("HTTPS://Scraper0.Example", "HTTPS://Scraper0.Example"),
    ],
)
def test_base_url_is_trimmed(raw: str, stored: str) -> None:
    assert make(scraper0_base_url=raw).scraper0_base_url == stored


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_base_url_is_unset(blank: str) -> None:
    assert make(scraper0_base_url=blank).scraper0_base_url is None


@pytest.mark.parametrize(
    "bad",
    [
        "http://scraper0.example",  # clear text off loopback: the key would travel in clear
        "http://10.0.0.5:5001",
        "ftp://scraper0.example",
        "scraper0.example",
        "https://",
        "https://user:pw@scraper0.example",
        "https://scraper0.example/?x=1",
    ],
)
def test_a_bad_base_url_is_refused_at_load(bad: str) -> None:
    with pytest.raises(ValidationError) as err:
        make(scraper0_base_url=bad)
    assert "SALES0_SCRAPER0_BASE_URL" in str(err.value)


def test_a_blank_api_key_is_unset_and_the_key_never_shows_in_repr() -> None:
    assert make(scraper0_api_key="  ").scraper0_api_key is None
    s = make(scraper0_base_url="https://scraper0.example", scraper0_api_key=f"  {SENTINEL} ")
    assert s.scraper0_api_key_value == SENTINEL
    assert SENTINEL not in repr(s)
    assert SENTINEL not in str(s.model_dump())


def test_tick_token_uses_the_worker_token_rule() -> None:
    assert make(scraper0_tick_token="").scraper0_tick_token_value is None
    assert make(scraper0_tick_token="t" * 32).scraper0_tick_token_value == "t" * 32
    with pytest.raises(ValidationError) as err:
        make(scraper0_tick_token="short")
    assert "SALES0_SCRAPER0_TICK_TOKEN" in str(err.value)
    assert "t" * 40 not in repr(make(scraper0_tick_token="t" * 40))


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("scraper0_timeout_s", 0),
        ("scraper0_timeout_s", 61),
        ("scraper0_connect_timeout_s", 0),
        ("scraper0_connect_timeout_s", 31),
        ("scraper0_max_retries", -1),
        ("scraper0_max_retries", 11),
        ("scraper0_poll_s", 0),
        ("scraper0_poll_s", 61),
        ("scraper0_step_budget_s", 4),
        ("scraper0_step_budget_s", 26),
        ("scraper0_upload_batch", 0),
        ("scraper0_upload_batch", 51),
        ("scraper0_short_link_budget_s", 0),
        ("scraper0_short_link_budget_s", 21),
        ("scraper0_stale_s", 299),
    ],
)
def test_bounds(field: str, bad: float) -> None:
    with pytest.raises(ValidationError):
        make(**{field: bad})


@pytest.mark.parametrize(
    ("field", "edge"),
    [
        ("scraper0_timeout_s", 60),
        ("scraper0_connect_timeout_s", 30),
        ("scraper0_max_retries", 0),
        ("scraper0_max_retries", 10),
        ("scraper0_poll_s", 1),
        ("scraper0_poll_s", 60),
        ("scraper0_step_budget_s", 5),
        ("scraper0_step_budget_s", 25),
        ("scraper0_upload_batch", 1),
        ("scraper0_upload_batch", 50),
        ("scraper0_short_link_budget_s", 1),
        ("scraper0_short_link_budget_s", 20),
        ("scraper0_stale_s", 300),
    ],
)
def test_bounds_inclusive(field: str, edge: float) -> None:
    assert getattr(make(**{field: edge}), field) == edge


def test_env_variables_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SALES0_SCRAPER0_BASE_URL", "http://127.0.0.1:5999/")
    monkeypatch.setenv("SALES0_SCRAPER0_API_KEY", SENTINEL)
    monkeypatch.setenv("SALES0_SCRAPER0_POLL_S", "1")
    s = Settings(_env_file=None)
    assert s.scraper0_base_url == "http://127.0.0.1:5999"
    assert s.scraper0_configured and s.scraper0_poll_s == 1


def test_scraper0_is_optional_at_boot() -> None:
    """No boot refusal: an unconfigured scraper0 fails only the runs of an account switched to it."""
    key = SecretStr("not-a-real-key")
    check_startup(make(llm_api_key=key, scraper0_base_url="https://scraper0.example"))
    check_startup(make(llm_api_key=key))
