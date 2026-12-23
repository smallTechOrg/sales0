"""``scraper0-check`` against a fake scraper0 (in-memory transport; no socket, no DB, no LinkedIn).

The live run (real scraper0, real runner, one page load) is manual only: docs/scraper0.md section 3."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest

from sales0 import cli
from sales0.config import Settings
from sales0.scraper.scraper0_client import Scraper0Target
from tests.support.fake_scraper0 import SENTINEL_KEY, FakeScraper0

EMAIL = "asha@acme.example"
NOW = datetime(2026, 12, 23, 8, 0, tzinfo=UTC)


def _settings(**over) -> Settings:  # type: ignore[no-untyped-def]
    base = {"scraper0_base_url": "http://127.0.0.1:5999", "scraper0_api_key": SENTINEL_KEY, "scraper0_poll_s": 1,
            "scrape_date_filters": ("past-week", "past-month"), "timezone": "Asia/Kolkata"}
    return Settings(**{**base, **over})


def _run(fake: FakeScraper0, *, known: set[str] | None = None, target: object = "default", **kw) -> int:  # type: ignore[no-untyped-def]
    seen = known or set()
    tgt = Scraper0Target(1, EMAIL) if target == "default" else target
    return cli.scraper0_check(
        kw.pop("settings", None) or _settings(), 1, client=fake.client(), resolve_target=lambda _aid: tgt,
        known_refs=lambda refs: {r for r in refs if r in seen}, now=NOW, sleep=lambda _s: None, **kw,
    )


_LOG_LINE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[")


def _no_key(capsys: pytest.CaptureFixture[str]) -> tuple[str, str]:
    """(printed stdout without the structlog lines, stderr); the sentinel key is in neither, log lines included."""
    out, err = capsys.readouterr()
    assert SENTINEL_KEY not in out and SENTINEL_KEY not in err
    printed = "".join(line for line in out.splitlines(keepends=True) if not _LOG_LINE.match(line))
    return printed, err


def test_runner_line_only_sends_one_get_runners_and_no_read(capsys) -> None:  # type: ignore[no-untyped-def]
    fake = FakeScraper0().runners(FakeScraper0.runner(email=EMAIL.upper(), page_loads_today=123))
    assert _run(fake) == 0
    out, _ = _no_key(capsys)
    assert out == "Runner 'Asha's laptop' online · LinkedIn signed in · 123 / 2000 page loads today\n"
    assert [(r.method, r.path) for r in fake.requests] == [("GET", "/v1/runners")]
    assert all(r.key_ok for r in fake.requests)


def test_keyword_sends_exactly_one_search_posts_pass_and_prints_counts_only(capsys) -> None:  # type: ignore[no-untyped-def]
    fake = FakeScraper0().runners(FakeScraper0.runner(email=EMAIL))
    posts = [FakeScraper0.post(n) for n in (1, 2, 3)]
    fake.queue_job("search_posts", FakeScraper0.running(), FakeScraper0.succeeded(FakeScraper0.feed(posts=posts)))
    assert _run(fake, keyword="hiring ai trainer", max_posts=500, known={posts[0]["source_ref"]}) == 0
    out, _ = _no_key(capsys)
    lines = out.splitlines()
    assert lines[1] == "search_posts 'hiring ai trainer': posts 3 · new to sales0 2 · page loads 1 · stop no_growth"
    assert "Meera" not in out and "hiring an AI trainer" not in out and EMAIL not in out  # counts only
    assert fake.submitted_actions == ["search_posts"]  # ONE pass although two date filters are configured
    sent = fake.submits[0].json
    assert sent["run_as"] == EMAIL and sent["timeout_s"] == 0
    assert sent["input"]["keywords"] == "hiring ai trainer" and sent["input"]["date_posted"] == "past-week"
    assert sent["input"]["max_posts"] <= 80
    assert not fake.cancels


@pytest.mark.parametrize(
    ("runner", "expected"),
    [
        (FakeScraper0.runner(email=EMAIL, status="offline"), "offline - start `scraper0 agent run` on that machine"),
        (FakeScraper0.runner(email=EMAIL, session="logged_out"), "LinkedIn signed out - run `uv run scraper0 agent login linkedin-com`"),
        (FakeScraper0.runner(email=EMAIL, cooldown={"kind": "captcha", "until": (NOW + timedelta(minutes=5)).isoformat()}),
         "paused until 13:35 (captcha)"),
        (FakeScraper0.runner(email=EMAIL, page_loads_today=2000), "daily page-load budget used up"),
        (FakeScraper0.runner(email="someone@else.example"), "No scraper0 runner is paired"),
    ],
)
def test_a_runner_that_is_not_ready_exits_1_with_the_fix_and_sends_no_read(capsys, runner, expected) -> None:  # type: ignore[no-untyped-def]
    fake = FakeScraper0().runners(runner)
    assert _run(fake, keyword="hiring ai trainer") == 1
    out, _ = _no_key(capsys)
    assert expected in out
    assert fake.submitted_actions == []


def test_a_safety_stop_mid_read_exits_1_with_the_kind_and_the_posts_read_before_it(capsys) -> None:  # type: ignore[no-untyped-def]
    fake = FakeScraper0().runners(FakeScraper0.runner(email=EMAIL))
    partial = FakeScraper0.feed(posts=[FakeScraper0.post(1)])
    safety = {"kind": "captcha", "url": "https://www.linkedin.com/checkpoint/", "cooldown_until": None}
    fake.queue_job("search_posts", FakeScraper0.failed("site_captcha", partial=partial, safety=safety,
                                                       usage={"page_loads": 1}))
    assert _run(fake, keyword="hiring ai trainer") == 1
    out, _ = _no_key(capsys)
    assert "LinkedIn safety stop 'captcha' (posts read before it 1)" in out.splitlines()[1]
    assert fake.submitted_actions == ["search_posts"]


def test_the_runner_lines_are_setups_check_scraper0_wording_without_the_email(capsys) -> None:  # type: ignore[no-untyped-def]
    from sales0.scraper.scraper0_client import RunnerInfo
    from sales0.services import scraper0_status

    for raw in (FakeScraper0.runner(email=EMAIL, status="offline"), FakeScraper0.runner(email=EMAIL, session="logged_out"),
                FakeScraper0.runner(email=EMAIL, page_loads_today=12)):
        fake = FakeScraper0().runners(raw)
        _run(fake)
        out, _ = _no_key(capsys)
        info = fake.client().find_runner(EMAIL)
        assert isinstance(info, RunnerInfo)
        expected = scraper0_status.word_runner(info, "that machine", NOW, tz="Asia/Kolkata").line
        assert out == expected + "\n" and EMAIL not in out


def test_a_stop_line_names_the_account_id_never_the_email(capsys) -> None:  # type: ignore[no-untyped-def]
    fake = FakeScraper0().runners(FakeScraper0.runner(email=EMAIL))
    fake.on_submit("search_posts", FakeScraper0.v2_error(503, "runner_offline"))
    assert _run(fake, keyword="hiring ai trainer") == 1
    out, err = _no_key(capsys)
    assert "Read stopped: LinkedIn account 1's scraper0 runner is offline" in out
    assert EMAIL not in out and EMAIL not in err


def test_an_unknown_account_is_named_apart_from_a_missing_email(capsys) -> None:  # type: ignore[no-untyped-def]
    fake = FakeScraper0().runners(FakeScraper0.runner(email=EMAIL))
    assert _run(fake, target=cli.SCRAPER0_NO_ACCOUNT) == 2
    err = capsys.readouterr().err
    assert "no LinkedIn account 1" in err and "scraper0 email" not in err
    assert fake.requests == []


def test_company_prints_the_text_length_only(capsys) -> None:  # type: ignore[no-untyped-def]
    fake = FakeScraper0().runners(FakeScraper0.runner(email=EMAIL))
    text = FakeScraper0.company_text()
    fake.queue_job("company_page_text", FakeScraper0.succeeded(text))
    assert _run(fake, company="company/acme-example") == 0
    out, _ = _no_key(capsys)
    assert out.splitlines()[1] == f"company_page_text 'company/acme-example': text {len(text['text'])} chars · page loads 1"
    assert "Training and upskilling" not in out


def test_configuration_errors_exit_2_without_any_request(capsys) -> None:  # type: ignore[no-untyped-def]
    fake = FakeScraper0().runners(FakeScraper0.runner(email=EMAIL))
    assert _run(fake, settings=_settings(scraper0_api_key=None)) == 2
    assert "scraper0 is not configured" in capsys.readouterr().err
    assert _run(fake, target=None) == 2
    assert "has no scraper0 email" in capsys.readouterr().err
    assert _run(fake, keyword="a", company="company/x") == 2
    assert fake.requests == []
    assert _run(fake, profile="not-a-slug") == 2  # refused before any read is sent
    assert fake.submitted_actions == []


def test_a_refused_key_exits_1_and_never_echoes_it(capsys) -> None:  # type: ignore[no-untyped-def]
    fake = FakeScraper0()
    fake.refuse_key = True
    assert _run(fake) == 1
    _, err = _no_key(capsys)
    assert "refused SALES0_SCRAPER0_API_KEY" in err


def test_the_subcommand_parses_its_flags(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    got: list[tuple] = []
    monkeypatch.setattr(cli, "_scraper0_check", lambda *a: got.append(a) or 0)
    assert cli.main(["scraper0-check", "--account", "3", "--keyword", "ai trainer", "--max-posts", "5"]) == 0
    assert got == [(3, "ai trainer", None, None, 5)]
    with pytest.raises(SystemExit):
        cli.main(["scraper0-check", "--account", "3", "--keyword", "x", "--profile", "in/y"])
