"""Every row of BOTH contract reaction tables (the ``/v2`` answers and the polled job codes) → the sales0 outcome
(``capabilities/scraper0-backend.md`` → Errors), each recorded answer served through the fake scraper0 and the real
client, and each run again with ``usage`` / ``partial`` / ``safety`` absent and null (and ``data.result`` null)."""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta

import pytest

from sales0.scraper import scraper0_adapt as A
from sales0.scraper.scraper0_client import KEY_REFUSED_MESSAGE, Scraper0Error
from tests.support.fake_scraper0 import Answer, FakeScraper0, load_fixture

NOW = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
UNTIL = datetime(2026, 12, 23, 9, 15, tzinfo=UTC)
RUN_AS = "asha@acme.example"

# fixture → (kind, code)
V2_ROWS: dict[str, tuple[str, str | None]] = {
    "v2_200_ok": ("ok", None),
    "v2_202_queued": ("pending", None),
    "v2_429_interval": ("wait", "runner_rate_limited"),
    "v2_429_interval_header_only": ("wait", "runner_rate_limited"),
    "v2_429_page_loads": ("page_budget", "runner_rate_limited"),
    "v2_429_daily": ("page_budget", "runner_rate_limited"),
    "v2_429_cooldown": ("cooldown", "runner_rate_limited"),
    "v2_503_site_rate_limited": ("safety", "site_rate_limited"),
    "v2_503_site_captcha": ("safety", "site_captcha"),
    "v2_503_site_checkpoint": ("safety", "site_checkpoint"),
    "v2_503_runner_needs_login": ("safety", "runner_needs_login"),
    "v2_503_runner_session_missing": ("session_missing", "runner_session_missing"),
    "v2_503_runner_offline": ("unavailable", "runner_offline"),
    "v2_503_runner_busy": ("busy", "runner_busy"),
    "v2_503_runner_lost": ("lost", "runner_lost"),
    "v2_503_runner_outdated": ("unavailable", "runner_outdated"),
    "v2_404_runner_not_found": ("unavailable", "runner_not_found"),
    "v2_404_action_not_available": ("unavailable", "action_not_available"),
    "v2_422_action_failed_site_http_error": ("page_error", "site_http_error"),
    "v2_422_action_failed_job_timeout": ("page_error", "job_timeout"),
    "v2_422_action_failed_plan_failed": ("page_error", "plan_failed"),
    "v2_422_action_failed_off_site_redirect": ("page_error", "off_site_redirect"),
    "v2_422_action_failed_url_blocked": ("page_error", "url_blocked"),
    "v2_422_action_failed_result_too_large": ("page_error", "result_too_large"),
    "v2_422_action_failed_invalid_result": ("page_error", "invalid_result"),
    "v2_422_action_failed_cancelled": ("cancelled", "cancelled"),
    "v2_422_invalid_input": ("bad_input", "invalid_input"),
    "v2_503_unknown_code": ("page_error", "runner_on_fire"),
    "v2_418_unknown_code": ("page_error", "teapot"),
}

JOB_ROWS: dict[str, tuple[str, str | None]] = {
    "job_queued": ("pending", None),
    "job_running": ("pending", None),
    "job_succeeded": ("ok", None),
    "job_failed_page_budget": ("page_budget", "page_budget"),
    "job_failed_site_rate_limited": ("safety", "site_rate_limited"),
    "job_failed_site_captcha": ("safety", "site_captcha"),
    "job_failed_site_checkpoint": ("safety", "site_checkpoint"),
    "job_failed_runner_needs_login": ("safety", "runner_needs_login"),
    "job_failed_runner_session_missing": ("session_missing", "runner_session_missing"),
    "job_failed_runner_offline": ("unavailable", "runner_offline"),
    "job_failed_runner_busy": ("busy", "runner_busy"),
    "job_failed_runner_lost": ("lost", "runner_lost"),
    "job_failed_runner_outdated": ("unavailable", "runner_outdated"),
    "job_failed_site_http_error": ("page_error", "site_http_error"),
    "job_failed_job_timeout": ("page_error", "job_timeout"),
    "job_failed_plan_failed": ("page_error", "plan_failed"),
    "job_failed_off_site_redirect": ("page_error", "off_site_redirect"),
    "job_failed_url_blocked": ("page_error", "url_blocked"),
    "job_failed_result_too_large": ("page_error", "result_too_large"),
    "job_failed_invalid_result": ("page_error", "invalid_result"),
    "job_failed_brand_new_code": ("page_error", "brand_new_code"),
    "job_cancelled": ("cancelled", "cancelled"),
    "job_cancelled_before_start": ("cancelled", "cancelled"),
    "job_failed_cancelled": ("cancelled", "cancelled"),
}

SAFETY_OF = {"site_rate_limited": "rate_limited", "site_captcha": "captcha", "site_checkpoint": "checkpoint",
             "runner_needs_login": "logout"}
VARIANTS = ("as_recorded", "absent", "null")
EXTRAS = ("usage", "partial", "safety")


def _mutate(holder: dict | None, variant: str) -> None:
    if not isinstance(holder, dict) or variant == "as_recorded":
        return
    for key in EXTRAS:
        if variant == "absent":
            holder.pop(key, None)
        else:
            holder[key] = None


def _v2(name: str, variant: str) -> A.Reaction:
    rec = copy.deepcopy(load_fixture(name))
    _mutate(rec["body"].get("error"), variant)
    _mutate(rec["body"].get("data"), variant)  # a 200's usage
    fake = FakeScraper0()
    fake.on_submit("search_posts", Answer(rec["status"], rec["body"], rec["headers"]))
    with fake.client() as client:
        answer = client.submit("search_posts", {"keywords": "hiring ai trainer"}, RUN_AS)
    assert fake.submitted_actions == ["search_posts"] and len(fake.requests) == 1  # an answer is never retried
    return A.react_v2(answer, now=NOW)


def _job(name: str, variant: str, *, result_null: bool = False) -> A.Reaction:
    rec = copy.deepcopy(load_fixture(name))
    data = rec["body"]["data"]
    _mutate(data.get("result"), variant)
    if result_null:
        data["result"] = None
    fake = FakeScraper0()
    fake.job("job_rec0001", Answer(200, rec["body"]))
    with fake.client() as client:
        answer = client.job("job_rec0001")
    return A.react_job(answer, now=NOW)


# ------------------------------------------------------------------ /v2 table


@pytest.mark.parametrize("variant", VARIANTS)
@pytest.mark.parametrize("name", sorted(V2_ROWS))
def test_every_v2_row_maps_to_its_sales0_outcome(name: str, variant: str) -> None:
    kind, code = V2_ROWS[name]
    r = _v2(name, variant)
    assert (r.kind, r.code) == (kind, code)
    assert isinstance(r.message, str) and r.message
    if variant != "as_recorded":
        assert r.partial is None and r.usage is None
    if kind == "safety":
        assert r.safety_kind == SAFETY_OF[code]  # type: ignore[index]
        assert r.cooldown_until == NOW + timedelta(seconds=900)  # retry_after_s, else the Retry-After header
        if variant == "as_recorded":
            assert r.safety_url == "https://www.linkedin.com/checkpoint/challenge/"
        else:
            assert r.safety_url == A.DEFAULT_SAFETY_URL  # contract gap 6: no safety → the fallback, never a raise
    if variant == "as_recorded" and name in ("v2_503_site_captcha", "v2_429_page_loads",
                                             "v2_422_action_failed_site_http_error", "v2_422_action_failed_cancelled"):
        assert r.partial is not None and len(r.partial["posts"]) == 2  # partial posts kept on a stop
        assert r.page_loads == 1


def test_v2_ok_carries_the_output_and_usage() -> None:
    r = _v2("v2_200_ok", "as_recorded")
    assert r.output is not None and len(r.output["posts"]) == 3
    assert r.usage == {"page_loads": 1, "scrolls": 2, "expands": 1, "menus": 1}
    assert r.job_id == "job_sync01"


def test_v2_202_carries_the_job_id() -> None:
    assert _v2("v2_202_queued", "as_recorded").job_id == "job_rec0001"


@pytest.mark.parametrize(("name", "wait"), [("v2_429_interval", 14.0), ("v2_429_interval_header_only", 9.0)])
def test_interval_429_waits_retry_after_s_else_the_header(name: str, wait: float) -> None:
    assert _v2(name, "as_recorded").retry_after_s == wait


def test_interval_429_without_retry_after_s_or_header_waits_20s() -> None:
    answer = FakeScraper0.v2_error(429, "runner_rate_limited", "slow down", limit="interval", absent=("retry_after_s",))
    fake = FakeScraper0().on_submit("search_posts", answer)
    with fake.client() as client:
        r = A.react_v2(client.submit("search_posts", {"keywords": "x"}, RUN_AS), now=NOW)
    assert (r.kind, r.retry_after_s) == ("wait", 20.0)


def test_cooldown_429_stores_now_plus_retry_after_and_the_kind() -> None:
    r = _v2("v2_429_cooldown", "as_recorded")
    assert r.cooldown_until == NOW + timedelta(seconds=900)
    assert r.cooldown_kind == "captcha"
    msg = A.unavailable_message(r, run_as=RUN_AS, action="search_posts", tz=UTC)
    assert msg == "scraper0 is pausing asha@acme.example's LinkedIn reads until 09:15 (captcha)"


@pytest.mark.parametrize("name", ["v2_401_unauthorized", "v2_403_forbidden"])
def test_401_403_are_the_key_refused_error_never_an_answer(name: str) -> None:
    rec = load_fixture(name)
    fake = FakeScraper0().on_submit("search_posts", Answer(rec["status"], rec["body"]))
    with fake.client() as client, pytest.raises(Scraper0Error) as exc:
        client.submit("search_posts", {"keywords": "x"}, RUN_AS)
    assert (exc.value.kind, exc.value.message) == ("auth", KEY_REFUSED_MESSAGE)
    assert len(fake.requests) == 1  # never retried


def test_401_403_reaction_if_ever_reacted_names_the_key() -> None:
    from sales0.scraper.scraper0_client import V2Answer

    r = A.react_v2(V2Answer(403, load_fixture("v2_403_forbidden")["body"], None), now=NOW)
    assert r.kind == "unavailable"
    assert A.unavailable_message(r, run_as=RUN_AS, action="search_posts") == KEY_REFUSED_MESSAGE


def test_a_body_that_is_not_json_or_has_no_error_is_unreachable_or_a_page_error() -> None:
    from sales0.scraper.scraper0_client import V2Answer

    # an error status without a scraper0 code is scraper0 not answering (run-level), not a keyword page error
    assert (A.react_v2(V2Answer(400, {}, None), now=NOW).kind, A.react_v2(V2Answer(400, {}, None), now=NOW).code) == (
        "unavailable", A.UNREACHABLE_CODE)
    assert A.react_v2(V2Answer(202, {"data": None}, None), now=NOW).kind == "page_error"  # no job id
    assert A.react_v2(V2Answer(200, {"data": {"output": None}}, None), now=NOW).kind == "page_error"


# ------------------------------------------------------------------ polled job table


@pytest.mark.parametrize("variant", VARIANTS)
@pytest.mark.parametrize("name", sorted(JOB_ROWS))
def test_every_polled_job_row_maps_to_its_sales0_outcome(name: str, variant: str) -> None:
    kind, code = JOB_ROWS[name]
    r = _job(name, variant)
    assert (r.kind, r.code) == (kind, code)
    assert r.job_id == "job_rec0001"
    if variant != "as_recorded":
        assert r.partial is None and r.usage is None
    if kind == "safety":
        assert r.safety_kind == SAFETY_OF[code]  # type: ignore[index]
        if variant == "as_recorded":
            assert r.cooldown_until == UNTIL  # safety.cooldown_until (no retry_after_s on a polled job)
            assert r.safety_url == "https://www.linkedin.com/checkpoint/challenge/"
        else:
            assert r.cooldown_until is None
            assert r.safety_url == "https://www.linkedin.com/search/results/content/"  # result.error.evidence.url


@pytest.mark.parametrize("name", sorted(n for n, (k, _) in JOB_ROWS.items() if k not in ("pending", "ok")))
def test_every_failed_job_row_survives_data_result_null(name: str) -> None:
    kind, code = JOB_ROWS[name]
    r = _job(name, "as_recorded", result_null=True)
    assert (r.kind, r.code) == (kind, code)
    assert r.partial is None and r.usage is None and r.output is None
    assert r.runner_reported is False and r.page_loads == 0  # the server recorded it: nothing was opened
    if kind == "safety":
        assert r.safety_url == A.DEFAULT_SAFETY_URL and r.cooldown_until is None


@pytest.mark.parametrize("name", ["job_failed_runner_offline", "job_failed_runner_busy", "job_failed_runner_lost"])
def test_server_recorded_failures_have_result_null_as_recorded(name: str) -> None:
    assert load_fixture(name)["body"]["data"]["result"] is None
    assert _job(name, "as_recorded").page_loads == 0


def test_succeeded_job_carries_output_usage_and_page_loads() -> None:
    r = _job("job_succeeded", "as_recorded")
    assert r.output is not None and len(r.output["posts"]) == 3
    assert r.runner_reported and r.page_loads == 1


def test_succeeded_job_without_result_is_a_page_error_not_a_crash() -> None:
    r = _job("job_succeeded", "as_recorded", result_null=True)
    assert (r.kind, r.code) == ("page_error", "invalid_result")


def test_runner_reported_failure_without_usage_costs_one_page_load() -> None:
    r = _job("job_failed_site_http_error", "absent")
    assert r.runner_reported and r.usage is None and r.page_loads == 1


def test_partial_posts_are_kept_on_page_budget_safety_page_error_and_cancel() -> None:
    for name in ("job_failed_page_budget", "job_failed_site_captcha", "job_failed_site_http_error", "job_cancelled",
                 "job_failed_cancelled"):
        r = _job(name, "as_recorded")
        assert r.partial is not None and [p["source_ref"] for p in r.partial["posts"]][:1] == [
            "urn:li:activity:7300000000000000001"], name


def test_error_code_cancelled_is_cancelled_whatever_the_status() -> None:
    from sales0.scraper.scraper0_client import JobAnswer

    for status in ("failed", "succeeded", "running", "cancelled"):
        assert A.react_job(JobAnswer("j", status, "cancelled", None, None), now=NOW).kind == "cancelled"


def test_job_not_found_and_unknown_status_are_page_errors() -> None:
    fake = FakeScraper0()
    with fake.client() as client:
        r = A.react_job(client.job("job_gone"), now=NOW)
    assert (r.kind, r.code) == ("page_error", "job_not_found")
    from sales0.scraper.scraper0_client import JobAnswer

    assert A.react_job(JobAnswer("j", "exploded", None, None, None), now=NOW).kind == "page_error"


# ------------------------------------------------------------------ the capability's wording


@pytest.mark.parametrize(
    ("reaction", "expected"),
    [
        (A.Reaction("unavailable", "runner_offline", "x"),
         "asha@acme.example's scraper0 runner is offline — open the scraper0 runner app on that machine"),
        (A.Reaction("busy", "runner_busy", "x"), "another scraper0 call for asha@acme.example is still running"),
        (A.Reaction("unavailable", "runner_outdated", "x"),
         "the scraper0 runner app on asha@acme.example's machine is too old for this: keep it open so it updates itself"),
        (A.Reaction("unavailable", "runner_not_found", "x"),
         "no scraper0 runner is paired for asha@acme.example in this workspace — pair the scraper0 runner app, "
         "or fix the scraper0 email in Setup"),
        (A.Reaction("unavailable", "action_not_available", "x"),
         "scraper0 has no locked version of search_posts — ask a scraper0 admin to lock it"),
        (A.Reaction("bad_input", "invalid_input", "company: invalid value"),
         "sales0 sent scraper0 an input it refused (company: invalid value) — report this"),
        (A.Reaction("page_error", "plan_failed", "the plan failed"), "Page error: the plan failed"),
        (A.Reaction("lost", "runner_lost", "x"), "scraper0 runner stopped answering mid-call — retry later"),
    ],
)
def test_unavailable_message_wording(reaction: A.Reaction, expected: str) -> None:
    assert A.unavailable_message(reaction, run_as=RUN_AS, action="search_posts") == expected


def test_login_wording_for_session_missing_and_logout() -> None:
    for r in (_job("job_failed_runner_session_missing", "as_recorded"), _job("job_failed_runner_needs_login", "null")):
        msg = A.unavailable_message(r, run_as=RUN_AS, action="search_posts")
        assert "press Sign in in the scraper0 runner app on asha@acme.example's machine" in msg


def test_invalid_input_is_logged_at_error_with_the_field_name_only() -> None:
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        r = _v2("v2_422_invalid_input", "as_recorded")
    assert r.kind == "bad_input"
    errors = [e for e in logs if e["event"] == "scraper0_invalid_input"]
    assert errors and errors[0]["log_level"] == "error" and errors[0]["field"] == "company"
