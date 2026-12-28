"""``Scraper0Client``: the wire shape, retries / backoff, timeouts, runners, jobs, and the API key never leaking."""

from __future__ import annotations

import random
from datetime import UTC, datetime
from email.utils import format_datetime
from types import SimpleNamespace

import httpx
import pytest
from structlog.testing import capture_logs

from sales0.scraper.errors import BackendUnavailable
from sales0.scraper.scraper0_client import (
    ALLOWED_ACTIONS,
    KEY_REFUSED_MESSAGE,
    NOT_CONFIGURED_MESSAGE,
    Scraper0Client,
    Scraper0Error,
    display_host,
    retry_after_seconds,
    runner_from_json,
)
from tests.support import fake_scraper0 as _fake_scraper0_module
from tests.support.fake_scraper0 import SENTINEL_KEY, Answer, FakeScraper0, load_fixture

RUN_AS = "asha@acme.example"
fake_scraper0 = _fake_scraper0_module.fake_scraper0  # registers the fixture in this module


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


def _client(fake: FakeScraper0, clock: Clock | None = None, **kw) -> Scraper0Client:
    clock = clock or Clock()
    return fake.client(sleep=clock.sleep, clock=clock, rng=random.Random(7), **kw)


# ------------------------------------------------------------------ wire shape


def test_submit_posts_input_run_as_and_timeout_zero_with_the_key_header() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.accepted("job_1"))
    with _client(fake) as client:
        answer = client.submit("search_posts", {"keywords": "hiring ai trainer", "max_posts": 20}, RUN_AS)
    assert answer.status == 202 and answer.body == {"data": {"job_id": "job_1"}}
    (req,) = fake.requests
    assert (req.method, req.path) == ("POST", "/v2/sites/linkedin-com/actions/search_posts/read")
    assert req.json == {"input": {"keywords": "hiring ai trainer", "max_posts": 20}, "run_as": RUN_AS, "timeout_s": 0}
    assert req.key_present and req.key_ok


def test_only_the_three_read_actions_can_be_submitted() -> None:
    assert ALLOWED_ACTIONS == {"search_posts", "recent_activity", "company_page_text"}
    fake = FakeScraper0()
    with _client(fake) as client:
        for action in ("schedule_post", "delete_scheduled_post", "send_message", "read_profile"):
            with pytest.raises(ValueError):
                client.submit(action, {}, RUN_AS)
    assert fake.requests == []


def test_user_agent_and_no_redirect_following() -> None:
    seen: list[httpx.Request] = []
    fake = FakeScraper0(on_request=seen.append)
    fake.runners_answer(Answer(302, b"", {"Location": "https://evil.example/"}))
    with _client(fake) as client, pytest.raises(Scraper0Error):
        client.runners()
    assert len(seen) == 1 and seen[0].headers["user-agent"].startswith("sales0/")


def test_each_request_carries_the_configured_timeouts() -> None:
    seen: list[httpx.Request] = []
    fake = FakeScraper0(on_request=seen.append).runners(FakeScraper0.runner())
    with _client(fake, timeout_s=12, connect_timeout_s=3) as client:
        client.runners()
    t = seen[0].extensions["timeout"]
    assert (t["connect"], t["read"], t["write"], t["pool"]) == (3, 12, 12, 12)


def test_a_deadline_shortens_the_request_timeout() -> None:
    seen: list[httpx.Request] = []
    clock = Clock()
    fake = FakeScraper0(on_request=seen.append).runners(FakeScraper0.runner())
    with _client(fake, clock, timeout_s=15) as client:
        client.runners(deadline=clock.t + 4)
    assert seen[0].extensions["timeout"]["read"] == 4


# ------------------------------------------------------------------ retries


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.RemoteProtocolError, 502, 500, 504, 503])
def test_get_retries_transient_failures_with_backoff(failure) -> None:
    clock = Clock()
    fake = FakeScraper0().runners(FakeScraper0.runner())
    fake.fail_next(failure, failure)
    with _client(fake, clock) as client:
        runners = client.runners()
    assert [r.email for r in runners] == [RUN_AS]
    assert len(fake.requests) == 3
    assert 0.75 <= clock.sleeps[0] <= 1.25 and 1.5 <= clock.sleeps[1] <= 2.5  # min(2**n, 8) ± 25 %


def test_backoff_is_capped_at_8s() -> None:
    clock = Clock()
    fake = FakeScraper0().runners(FakeScraper0.runner())
    fake.fail_next(*([502] * 6))
    with _client(fake, clock, max_retries=6) as client:
        client.runners()
    assert max(clock.sleeps) <= 10.0 and clock.sleeps[-1] >= 6.0


def test_get_exhausted_retries_is_unreachable_naming_the_host_only() -> None:
    fake = FakeScraper0().runners(FakeScraper0.runner())
    fake.fail_next(*([httpx.ConnectError] * 4))
    with _client(fake, max_retries=3) as client, pytest.raises(Scraper0Error) as exc:
        client.runners()
    assert exc.value.kind == "unreachable"
    assert exc.value.message == "scraper0 at 127.0.0.1:5999 did not answer"
    assert len(fake.requests) == 4
    assert SENTINEL_KEY not in str(exc.value) + repr(exc.value)
    assert exc.value.__cause__ is None and exc.value.__suppress_context__  # no httpx text chained on


def test_no_retry_past_the_deadline() -> None:
    clock = Clock()
    fake = FakeScraper0().runners(FakeScraper0.runner())
    fake.fail_next(502, 502)
    with _client(fake, clock) as client, pytest.raises(Scraper0Error):
        client.runners(deadline=clock.t + 1.5)  # the second backoff (≥ 1.5 s) would pass it
    assert sum(clock.sleeps) < 1.5


def test_a_503_with_a_scraper0_code_is_an_answer_never_retried() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", FakeScraper0.v2_error(503, "runner_offline", "offline"))
    with _client(fake) as client:
        answer = client.submit("search_posts", {"keywords": "x"}, RUN_AS)
    assert answer.status == 503 and answer.body["error"]["code"] == "runner_offline"
    assert len(fake.requests) == 1


def test_a_429_is_an_answer_never_retried_by_the_client() -> None:
    rec = load_fixture("v2_429_interval")
    fake = FakeScraper0().on_submit("search_posts", Answer(rec["status"], rec["body"], rec["headers"]))
    with _client(fake) as client:
        answer = client.submit("search_posts", {"keywords": "x"}, RUN_AS)
    assert (answer.status, answer.retry_after_header) == (429, 14.0)
    assert len(fake.requests) == 1


def test_submit_is_resent_only_when_it_never_reached_scraper0() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.accepted("job_1"))
    fake.fail_next(httpx.ConnectError, httpx.ConnectTimeout)
    with _client(fake) as client:
        assert client.submit("search_posts", {"keywords": "x"}, RUN_AS).status == 202
    assert len(fake.requests) == 3


@pytest.mark.parametrize("failure", [httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.WriteError, 502, 503, 500])
def test_a_submit_with_a_key_is_resent_with_the_same_key(failure) -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.accepted("job_1"))
    fake.fail_next(failure, failure)
    with _client(fake) as client:
        answer = client.submit("search_posts", {"keywords": "x"}, RUN_AS, key="run-1/row-1/pass-1/try-1/abc")
    assert (answer.status, answer.body) == (202, {"data": {"job_id": "job_1"}})
    assert [r.idem_key for r in fake.requests] == ["run-1/row-1/pass-1/try-1/abc"] * 3


def test_a_lost_answer_is_asked_for_again_and_gives_the_job_already_queued() -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.accepted("job_1"), fake.accepted("job_2"))
    fake.lose_answers(httpx.ReadTimeout)
    with _client(fake) as client:
        answer = client.submit("search_posts", {"keywords": "x"}, RUN_AS, key="k")
    assert answer.body == {"data": {"job_id": "job_1", "replayed": True}} and len(fake.requests) == 2


def test_a_submit_with_a_key_gives_up_after_the_retries() -> None:
    fake = FakeScraper0()
    fake.fail_next(*[httpx.ReadTimeout] * 10)
    with _client(fake, max_retries=3) as client, pytest.raises(Scraper0Error) as exc:
        client.submit("search_posts", {"keywords": "x"}, RUN_AS, key="k")
    assert exc.value.kind == "unreachable" and len(fake.requests) == 4


@pytest.mark.parametrize("failure", [httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.WriteError, 502, 503, 500])
def test_a_submit_without_a_key_that_may_have_reached_scraper0_is_never_resent(failure) -> None:
    fake = FakeScraper0()
    fake.on_submit("search_posts", fake.accepted("job_1"))
    fake.fail_next(failure)
    with _client(fake) as client, pytest.raises(Scraper0Error) as exc:
        client.submit("search_posts", {"keywords": "x"}, RUN_AS)
    assert exc.value.kind == "unreachable"
    assert len(fake.requests) == 1 and fake.requests[0].idem_key is None  # no key: it could be a second job


@pytest.mark.parametrize("status", [401, 403])
def test_key_refused_on_any_request(status: int) -> None:
    fake = FakeScraper0()
    fake.fail_next(Answer(status, {"error": {"code": "unauthorized", "message": "no"}}))
    with _client(fake) as client, pytest.raises(Scraper0Error) as exc:
        client.runners()
    assert (exc.value.kind, exc.value.message) == ("auth", KEY_REFUSED_MESSAGE)
    assert len(fake.requests) == 1


def test_a_wrong_key_is_refused_by_the_fake_and_reported_as_auth() -> None:
    fake = FakeScraper0().runners(FakeScraper0.runner())
    client = Scraper0Client(fake.base_url, "s0k_wrong", transport=fake.transport, sleep=lambda s: None)
    with client, pytest.raises(Scraper0Error) as exc:
        client.runners()
    assert exc.value.kind == "auth" and fake.requests[0].key_ok is False


# ------------------------------------------------------------------ runners


def test_runners_parse_the_recorded_answer() -> None:
    rec = load_fixture("runners")
    fake = FakeScraper0().runners_answer(Answer(200, rec["body"]))
    with _client(fake) as client:
        asha, ravi = client.runners()
    assert (asha.runner_id, asha.name, asha.email, asha.status, asha.busy) == (
        "run_fake01", "Asha's laptop", RUN_AS, "online", False)
    assert (asha.session_state, asha.page_loads_today, asha.page_loads_cap, asha.cooldown_until) == ("ok", 0, 2000, None)
    assert asha.agent_version == "0.4.0"
    assert (ravi.status, ravi.session_state, ravi.page_loads_today) == ("offline", "logged_out", 12)
    assert ravi.cooldown_kind == "captcha" and ravi.cooldown_until == datetime(2026, 12, 23, 9, 15, tzinfo=UTC)


def test_runner_parsing_is_lenient() -> None:
    assert runner_from_json({"account": {}}) is None
    assert runner_from_json("nope") is None
    r = runner_from_json({"account": {"email": " x@acme.example "}, "status": 3, "busy": "yes", "sessions": [],
                          "pacing": {"linkedin-com": {"page_loads_today": "12", "cooldown": "soon"}}, "extra": 1})
    assert r is not None
    assert (r.email, r.status, r.busy, r.session_state, r.page_loads_today, r.cooldown_until) == (
        "x@acme.example", "unknown", False, None, None, None)


def test_find_runner_matches_email_case_insensitively_and_prefers_online_then_newest() -> None:
    R = FakeScraper0.runner
    fake = FakeScraper0().runners(
        R(email="ASHA@acme.example ", status="offline", runner_id="old", last_seen_at="2026-12-01T00:00:00+00:00"),
        R(email="asha@acme.example", status="offline", runner_id="new", last_seen_at="2026-12-22T00:00:00+00:00"),
        R(email="ravi@acme.example", runner_id="ravi"),
    )
    with _client(fake) as client:
        assert client.find_runner(" Asha@ACME.example").runner_id == "new"
        assert client.find_runner("nobody@acme.example") is None
        assert client.find_runner("") is None
    fake.runners(R(email=RUN_AS, status="offline", runner_id="a"), R(email=RUN_AS, status="online", runner_id="b",
                                                                     last_seen_at="2026-01-01T00:00:00+00:00"))
    with _client(fake) as client:
        assert client.find_runner(RUN_AS).runner_id == "b"


# ------------------------------------------------------------------ jobs + cancel


def test_job_parses_status_code_error_and_result() -> None:
    rec = load_fixture("job_failed_site_captcha")
    fake = FakeScraper0().job("job_rec0001", Answer(200, rec["body"]))
    with _client(fake) as client:
        j = client.job("job_rec0001")
    assert (j.job_id, j.status, j.error_code) == ("job_rec0001", "failed", "site_captcha")
    assert j.error and isinstance(j.result, dict) and j.result["safety"]["kind"] == "captcha"
    assert fake.polls == ["job_rec0001"]


def test_job_404_is_job_not_found_and_result_null_is_none() -> None:
    fake = FakeScraper0().job("job_x", FakeScraper0.failed("runner_lost", result_null=True))
    with _client(fake) as client:
        gone = client.job("job_missing")
        lost = client.job("job_x")
    assert (gone.status, gone.error_code, gone.result) == ("failed", "job_not_found", None)
    assert (lost.error_code, lost.result) == ("runner_lost", None)


def test_polls_follow_queued_running_succeeded_and_repeat_the_last() -> None:
    fake = FakeScraper0()
    fake.job("job_1", fake.queued(), fake.running(), fake.succeeded(fake.feed()))
    with _client(fake) as client:
        assert [client.job("job_1").status for _ in range(4)] == ["queued", "running", "succeeded", "succeeded"]


def test_cancel_posts_once_and_is_best_effort() -> None:
    fake = FakeScraper0()
    fake.fail_next(httpx.ReadTimeout)
    with _client(fake) as client:
        client.cancel("job_9")  # a failure is logged, never raised
        client.cancel("job_9")
    assert fake.cancels == ["job_9", "job_9"]
    assert len(fake.requests) == 2  # a cancel that may have reached scraper0 is not resent


def test_job_poll_retries_transient_failures() -> None:
    fake = FakeScraper0().job("job_1", FakeScraper0.running())
    fake.fail_next(httpx.ReadTimeout, 502)
    with _client(fake) as client:
        assert client.job("job_1").status == "running"
    assert len(fake.requests) == 3


# ------------------------------------------------------------------ Retry-After, settings, secrets


def test_retry_after_header_seconds_and_http_date() -> None:
    now = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
    assert retry_after_seconds("14") == 14.0
    assert retry_after_seconds(format_datetime(datetime(2026, 12, 23, 9, 0, 30, tzinfo=UTC), usegmt=True), now=now) == 30.0
    assert retry_after_seconds("soon") is None and retry_after_seconds(None) is None and retry_after_seconds("-5") == 0.0


def test_from_settings_refuses_when_not_configured() -> None:
    for s in (SimpleNamespace(scraper0_base_url=None, scraper0_api_key=None),
              SimpleNamespace(scraper0_base_url="http://127.0.0.1:5999", scraper0_api_key=None, scraper0_configured=False)):
        with pytest.raises(BackendUnavailable) as exc:
            Scraper0Client.from_settings(s)  # type: ignore[arg-type]
        assert exc.value.message == NOT_CONFIGURED_MESSAGE


def test_from_settings_uses_the_settings_and_transport() -> None:
    from pydantic import SecretStr

    fake = FakeScraper0().runners(FakeScraper0.runner())
    s = SimpleNamespace(scraper0_base_url="http://127.0.0.1:5999/", scraper0_api_key=SecretStr(SENTINEL_KEY),
                        scraper0_timeout_s=7, scraper0_connect_timeout_s=2, scraper0_max_retries=0)
    with Scraper0Client.from_settings(s, transport=fake.transport) as client:  # type: ignore[arg-type]
        assert len(client.runners()) == 1
    assert fake.requests[0].key_ok


def test_read_backends_factory_builds_the_client_on_the_given_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    from pydantic import SecretStr

    from sales0.services import read_backend

    fake = FakeScraper0().runners(FakeScraper0.runner())
    monkeypatch.setattr(read_backend, "_transport", fake.transport)
    s = SimpleNamespace(scraper0_base_url="http://127.0.0.1:5999/", scraper0_api_key=SecretStr(SENTINEL_KEY),
                        scraper0_timeout_s=7, scraper0_connect_timeout_s=2, scraper0_max_retries=0)
    clock = Clock()
    with read_backend.scraper0_client(s, clock=clock) as client:  # type: ignore[arg-type]
        assert client.clock is clock and client.host == "127.0.0.1:5999"
        assert len(client.runners()) == 1  # through the test seam's transport
    with read_backend.scraper0_client(s) as client:  # type: ignore[arg-type]
        assert client.clock is time.monotonic  # the default
    assert SENTINEL_KEY not in repr(client)


def test_the_key_appears_in_no_log_line_repr_or_error() -> None:
    fake = FakeScraper0().runners(FakeScraper0.runner())
    fake.on_submit("search_posts", FakeScraper0.v2_error(503, "site_captcha", "captcha"))
    fake.fail_next(httpx.ConnectError, 502)
    with capture_logs() as logs:
        with _client(fake) as client:
            text = repr(client) + str(client)
            client.runners()
            client.submit("search_posts", {"keywords": "hiring ai trainer"}, RUN_AS)
            client.job("job_missing")
            client.cancel("job_missing")
            fake.fail_next(*([httpx.ConnectError] * 5))
            with pytest.raises(Scraper0Error) as exc:
                client.runners()
            text += str(exc.value) + repr(exc.value)
    calls = [e for e in logs if e["event"] == "scraper0_call"]
    assert len(calls) >= 6 and all(e["api_key_present"] is True for e in calls)
    dumped = repr(logs) + text
    assert SENTINEL_KEY not in dumped
    assert RUN_AS not in repr(logs)  # run_as (an email) is never logged either
    assert "hiring ai trainer" not in repr(logs)
    submit = next(e for e in calls if e["method"] == "POST" and e.get("action") == "search_posts")
    assert (submit["status"], submit["code"], submit["log_level"]) == (503, "site_captcha", "warning")


def test_the_fake_scraper0_fixture_configures_settings_and_never_waits(fake_scraper0: FakeScraper0) -> None:
    from sales0.config import get_settings

    settings = get_settings()
    assert settings.scraper0_configured and settings.scraper0_poll_s == 1
    fake_scraper0.runners(FakeScraper0.runner())
    fake_scraper0.fail_next(502)
    with Scraper0Client.from_settings(settings, transport=fake_scraper0.transport) as client:
        assert client.find_runner(RUN_AS) is not None
    assert len(fake_scraper0.backoff_sleeps) == 1  # the module-level SLEEP was replaced: nothing really slept
    assert all(r.key_ok for r in fake_scraper0.requests)


# ------------------------------------------------------------------ slice D review: time limit on cancel, one clock, no email in a repr


def test_cancel_takes_the_time_limit_like_every_other_call() -> None:
    seen: list[httpx.Request] = []
    clock = Clock()
    fake = FakeScraper0(on_request=seen.append)
    with _client(fake, clock, timeout_s=15) as client:
        client.cancel("job_9", deadline=clock.t + 3)
    assert seen[0].extensions["timeout"]["read"] == 3  # the request timeout is cut to what is left
    assert fake.cancels == ["job_9"]


def test_a_cancel_past_its_deadline_sends_nothing_and_never_raises() -> None:
    clock = Clock()
    fake = FakeScraper0()
    with capture_logs() as logs, _client(fake, clock) as client:
        client.cancel("job_9", deadline=clock.t - 1)
    assert fake.requests == []
    assert any(e["event"] == "scraper0_cancel_failed" for e in logs)


def test_cancel_retries_a_connect_failure_but_stops_at_the_deadline() -> None:
    clock = Clock()
    fake = FakeScraper0()
    fake.fail_next(*([httpx.ConnectError] * 10))
    with _client(fake, clock, max_retries=10) as client:
        client.cancel("job_9", deadline=clock.t + 4)
    assert 1 <= len(fake.requests) <= 3  # backoff 1, 2, ... never sleeps past the 4 s left
    assert clock.t <= 1004


def test_from_settings_builds_the_client_on_the_given_clock() -> None:
    from pydantic import SecretStr

    clock = Clock()
    s = SimpleNamespace(scraper0_base_url="http://127.0.0.1:5999", scraper0_api_key=SecretStr(SENTINEL_KEY))
    with Scraper0Client.from_settings(s, transport=FakeScraper0().transport, clock=clock) as client:  # type: ignore[arg-type]
        assert client.clock is clock
    with Scraper0Client.from_settings(s, transport=FakeScraper0().transport) as client:  # type: ignore[arg-type]
        import time

        assert client.clock is time.monotonic


def test_the_run_as_email_is_in_no_repr() -> None:
    from sales0.scraper.scraper0_client import Scraper0Target

    target = Scraper0Target(account_id=3, run_as=RUN_AS)
    assert RUN_AS not in repr(target) and "3" in repr(target)
    assert target.run_as == RUN_AS and target == Scraper0Target(3, RUN_AS)
    runner = runner_from_json(FakeScraper0.runner(email=RUN_AS))
    assert runner is not None and runner.email == RUN_AS
    assert RUN_AS not in repr(runner)


# ------------------------------------------------------------------ display host (no userinfo in people-facing text)


@pytest.mark.parametrize(("url", "host"), [
    ("http://u:p@h:5001", "h:5001"),
    ("http://u:p@h:5001/base/?k=v", "h:5001"),
    ("https://user@scraper0.example.test", "scraper0.example.test"),
    ("http://127.0.0.1:5999/", "127.0.0.1:5999"),
    ("http://u:p@[::1]:5001", "[::1]:5001"),
    ("http://[2001:db8::1]", "[2001:db8::1]"),
    ("http://u:p@h:notaport", "h:notaport"),
    ("", ""),
])
def test_display_host_is_host_and_port_only_never_the_userinfo(url: str, host: str) -> None:
    assert display_host(url) == host
    assert "u:p" not in display_host(url) and "@" not in display_host(url)


def test_an_unreachable_message_never_carries_the_base_urls_userinfo() -> None:
    fake = FakeScraper0().runners(FakeScraper0.runner())
    fake.fail_next(*([httpx.ConnectError] * 2))
    client = Scraper0Client("http://u:p@h:5001", SENTINEL_KEY, transport=fake.transport, max_retries=1,
                            sleep=lambda s: None)
    with client, pytest.raises(Scraper0Error) as exc:
        client.runners()
    assert client.host == "h:5001"
    assert exc.value.message == "scraper0 at h:5001 did not answer" and "u:p" not in str(exc.value)
