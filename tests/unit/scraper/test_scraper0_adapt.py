"""Pure adapters: inputs, FeedResult → ScrapedPost / KeywordScrapeResult, the multi-pass merge, page loads, the
company page, and short links (resolved after triage; the redirect's ``rcm=`` is never stored)."""

from __future__ import annotations

import copy
import json
import threading
import time
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest

from sales0.scraper import permalink
from sales0.scraper import scraper0_adapt as A
from sales0.scraper.search import apply_links
from sales0.scraper.types import KeywordScrapeResult
from sales0.scraper.variants import SearchPass
from tests.support.fake_scraper0 import Answer, FakeScraper0, load_fixture

F = FakeScraper0
NOW = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
SETTINGS = SimpleNamespace(scrape_max_scrolls=20, scrape_expand_max_per_keyword=40)


# ------------------------------------------------------------------ inputs


def test_search_input_maps_sort_and_clamps() -> None:
    p = SearchPass("hiring ai trainer", "past-week", "latest", "baseline")
    assert A.search_input(p, max_posts=20, settings=SETTINGS, permalinks_left=15) == {  # type: ignore[arg-type]
        "keywords": "hiring ai trainer", "date_posted": "past-week", "sort": "date_posted", "max_posts": 20,
        "max_scrolls": 20, "max_expands": 40, "max_permalinks": 15,
    }
    big = SimpleNamespace(scrape_max_scrolls=99, scrape_expand_max_per_keyword=500)
    q = SearchPass("x" * 300, "past-month", "relevance", "other_sort")
    got = A.search_input(q, max_posts=500, settings=big, permalinks_left=-3)  # type: ignore[arg-type]
    assert (len(got["keywords"]), got["sort"], got["max_posts"], got["max_scrolls"], got["max_expands"],
            got["max_permalinks"]) == (200, "relevance", 80, 20, 40, 0)
    assert A.search_input(q, max_posts=0, settings=big, permalinks_left=40)["max_posts"] == 1  # type: ignore[arg-type]
    assert A.search_input(q, max_posts=0, settings=big, permalinks_left=40)["max_permalinks"] == 15  # type: ignore[arg-type]


def test_activity_input_profile_vs_company_and_never_a_menu() -> None:
    assert A.activity_input("in/meera-iyer-1", max_posts=30, settings=SETTINGS) == {  # type: ignore[arg-type]
        "profile": "in/meera-iyer-1", "max_posts": 15, "max_scrolls": 20, "max_expands": 40}
    got = A.activity_input("company/acme-example", max_posts=5, settings=SETTINGS)  # type: ignore[arg-type]
    assert got["company"] == "company/acme-example" and "profile" not in got and "max_permalinks" not in got
    assert A.activity_input("in/josé-garcía", max_posts=1, settings=SETTINGS)["profile"] == "in/josé-garcía"  # type: ignore[arg-type]
    for bad in ("meera", "school/acme", "in/", "", "https://www.linkedin.com/in/x"):
        with pytest.raises(ValueError):
            A.activity_input(bad, max_posts=5, settings=SETTINGS)  # type: ignore[arg-type]


def test_company_input() -> None:
    assert A.company_input("company/acme-example") == {"company": "company/acme-example"}
    for bad in ("in/meera", "acme", "company/"):
        with pytest.raises(ValueError):
            A.company_input(bad)


# ------------------------------------------------------------------ FeedResult → ScrapedPost


def test_scraped_post_maps_every_field_and_keeps_raw_card() -> None:
    raw = F.post(3, short_link=True)
    raw["raw_card"]["trimmed"] = True
    post = A.scraped_post(raw)
    assert post is not None
    assert (post.source_ref, post.url, post.link_kind) == ("ck:fakeKey0003", "https://www.linkedin.com/in/meera-iyer-3", "profile")
    assert (post.author_name, post.author_headline, post.posted_relative, post.posted_date) == (
        "Meera Iyer 3", "L&D lead at Acme Example", "2d", date(2026, 12, 21))
    assert post.author_profile_url == "https://www.linkedin.com/in/meera-iyer-3"
    assert post.text.startswith("We are hiring") and post.truncated is False
    assert post.search_url and post.search_url.startswith("https://www.linkedin.com/search/")
    assert post.raw_card["copied_url"] == "https://lnkd.in/p/fAk3003" and post.raw_card["trimmed"] is True


@pytest.mark.parametrize(("value", "expected"), [("2026-12-21", date(2026, 12, 21)), (None, None), ("2d", None),
                                                  ("2026-13-40", None), (20261221, None), ("20261221", None)])
def test_posted_date_iso_null_or_garbage(value, expected) -> None:
    assert A.scraped_post(F.post(posted_date=value)).posted_date == expected  # type: ignore[union-attr]


def test_scraped_post_is_lenient() -> None:
    assert A.scraped_post({"url": "x"}) is None
    assert A.scraped_post({"source_ref": 5}) is None
    assert A.scraped_post("nope") is None
    p = A.scraped_post({"source_ref": "ck:k", "link_kind": "weird", "search_url": "https://s.example/q",
                        "truncated": "yes", "raw_card": [1], "text": None, "new_field": {"x": 1}})
    assert p is not None
    assert (p.url, p.link_kind, p.text, p.truncated, p.raw_card, p.author_name) == (
        "https://s.example/q", "other", "", False, None, None)
    assert A.scraped_post({"source_ref": "ck:k"}).url == ""  # type: ignore[union-attr]


# ------------------------------------------------------------------ one pass → KeywordScrapeResult


def test_pass_result_is_the_contract_construction() -> None:
    out = F.feed(posts=[F.post(1), F.post(2)], scrolls=6, expanded=9, parse_errors=1, cards_found=11,
                 field_misses={"author_headline": 1, "bogus": "x", "zero": 0}, permalink_attempts=4, permalinks_found=2,
                 stop_reason="deadline", keywords='"ai trainer"')
    r = A.pass_result(out, keyword="ai trainer", usage={"page_loads": 1, "scrolls": 6})
    assert r.keyword == "ai trainer"  # the phrase, not the variant query (contract gap 9)
    assert [p.source_ref for p in r.posts] == ["urn:li:activity:7300000000000000001", "urn:li:activity:7300000000000000002"]
    assert (r.scrolls, r.expanded, r.parse_errors, r.cards_found, r.permalink_attempts, r.permalinks_found) == (6, 9, 1, 11, 4, 2)
    assert r.field_misses == {"author_headline": 1}
    assert (r.stop_reason, r.passes, r.page_loads, r.strategy, r.layout_sample) == ("max_scrolls", 1, 1, "sdui", None)


def test_pass_result_drops_posts_without_source_ref_into_parse_errors() -> None:
    out = F.feed(posts=[F.post(1), {"url": "x"}, {"source_ref": None}], parse_errors=2)
    r = A.pass_result(out, keyword="k", usage=None)
    assert len(r.posts) == 1 and r.parse_errors == 4


def test_pass_result_defaults_and_unknown_stop_reason() -> None:
    r = A.pass_result({"posts": "nope", "stop_reason": "aliens", "strategy": "magic", "scrolls": -2, "no_results": 1},
                      keyword="k", usage=None, runner_reported=False)
    assert (r.posts, r.stop_reason, r.strategy, r.scrolls, r.no_results, r.page_loads) == ([], "no_growth", "none", 0, False, 0)
    assert A.pass_result(None, keyword="k", usage=None).page_loads == 1


@pytest.mark.parametrize(("usage", "out", "reported", "expected"), [
    ({"page_loads": 2}, {"page_loads": 1}, True, 2),
    ({"page_loads": "2"}, {"page_loads": 1}, True, 1),
    (None, {"page_loads": 0}, True, 0),
    (None, None, True, 1),
    (None, {}, False, 0),
    ({"page_loads": -1}, None, False, 0),
])
def test_page_loads_of(usage, out, reported, expected) -> None:
    assert A.page_loads_of(usage, out, runner_reported=reported) == expected


def test_a_recorded_job_maps_through_react_and_pass_result() -> None:
    fake = FakeScraper0().job("job_rec0001", Answer(200, load_fixture("job_succeeded_deadline")["body"]))
    with fake.client() as client:
        r = A.react_job(client.job("job_rec0001"), now=NOW)
    result = A.pass_result(r.output, keyword="hiring ai trainer", usage=r.usage, runner_reported=r.runner_reported)
    assert (result.stop_reason, result.page_loads, len(result.posts)) == ("max_scrolls", 1, 1)


def test_company_page() -> None:
    page = A.company_page(F.company_text())
    assert (page.title, page.url) == ("Acme Example | LinkedIn", "https://www.linkedin.com/company/acme-example/")
    assert page.text.startswith("Acme Example")
    empty = A.company_page({"company_url": "https://www.linkedin.com/company/x/", "title": None})
    assert (empty.title, empty.url, empty.text) == ("", "https://www.linkedin.com/company/x/", "")


# ------------------------------------------------------------------ merging passes


def _pass(posts, **fields) -> KeywordScrapeResult:
    return A.pass_result(F.feed(posts=posts, **fields), keyword="hiring ai trainer", usage=None)


def test_merger_first_sighting_wins_cap_and_sums() -> None:
    m = A.PassMerger("hiring ai trainer", cap=3)
    first = F.post(1, text="first sighting")
    new1 = m.add(_pass([first, F.post(2)], scrolls=4, expanded=2, permalink_attempts=1, field_misses={"text": 1}))
    again = F.post(1, text="second sighting")
    new2 = m.add(_pass([again, F.post(3), F.post(4)], scrolls=5, expanded=1, permalink_attempts=2, cards_found=20,
                       field_misses={"text": 2}))
    assert [p.source_ref[-1] for p in new1] == ["1", "2"] and [p.source_ref[-1] for p in new2] == ["3"]
    assert m.full and len(m.posts) == 3 and m.posts[0].text == "first sighting"
    r = m.result()
    assert (r.passes, r.scrolls, r.expanded, r.page_loads, r.permalink_attempts, r.cards_found) == (2, 9, 3, 2, 3, 20)
    assert r.field_misses == {"text": 3} and r.stop_reason == "cap"


def test_merger_stop_reasons_match_the_browser_scan() -> None:
    m = A.PassMerger("k", cap=5)
    m.add(_pass([F.post(1)], stop_reason="no_growth"))
    assert m.result().stop_reason == "no_growth"
    assert m.result(budget_hit=True).stop_reason == "page_budget"
    nothing = A.PassMerger("k", cap=5)
    nothing.add(_pass([], no_results=True, cards_found=0, stop_reason="no_results"))
    assert nothing.result().stop_reason == "no_results" and not nothing.drift
    drift = A.PassMerger("k", cap=5)
    drift.add(_pass([], drift_warning=True, cards_found=9))
    assert drift.drift and drift.result().stop_reason == "drift" and drift.result().drift_warning
    late = A.PassMerger("k", cap=5)
    late.add(_pass([F.post(1)]))
    late.add(_pass([], drift_warning=True))
    assert late.drift and late.result().stop_reason == "no_growth" and not late.result().drift_warning  # posts exist
    assert A.PassMerger("k", cap=0).full


def _card(n: int, *, urn: bool, **fields) -> dict:
    """The same SDUI card as scraper0 reports it: with its URN + permalink (a pass that copied the link) or as
    ``ck:<KEY>`` with the author's profile as ``url`` (a pass with ``max_permalinks`` 0)."""
    post = F.post(n, **fields)
    key = f"cardKey{n:04d}"
    post["raw_card"] = {**post["raw_card"], "component_key": key}
    if not urn:
        post.update(source_ref=f"ck:{key}", url=post["author_profile_url"], link_kind="profile")
    return post


def test_merger_same_card_under_urn_and_ck_refs_is_one_post_and_keeps_the_permalink() -> None:
    # Live finding: passes 1..3 send max_permalinks 15, 3, 0, so one card comes back as urn:… then as ck:… (or the
    # reverse); merging by source_ref alone counted 12 distinct posts as "scanned 18 · already seen 6".
    m = A.PassMerger("hiring ai trainer", cap=10)
    new1 = m.add(_pass([_card(1, urn=True), _card(2, urn=False, text="first sighting")]))
    new2 = m.add(_pass([_card(1, urn=False), _card(2, urn=True, text="second sighting"), _card(3, urn=False)]))
    assert [p.source_ref for p in new1] == ["urn:li:activity:7300000000000000001", "ck:cardKey0002"]
    assert [p.source_ref for p in new2] == ["ck:cardKey0003"]  # never returned twice
    r = m.result()
    assert len(r.posts) == 3 and r.passes == 2
    one, two, three = r.posts
    assert one.source_ref == "urn:li:activity:7300000000000000001" and one.link_kind == "post"
    # first sighting wins (text), the URN / permalink of the later sighting is kept
    assert two.text == "first sighting"
    assert two.source_ref == "urn:li:activity:7300000000000000002"
    assert two.url.endswith("/feed/update/urn:li:activity:7300000000000000002/") and two.link_kind == "post"
    assert three.source_ref == "ck:cardKey0003" and three.link_kind == "profile"
    # a third pass seeing card 2 as ck: again matches the upgraded post (by component key), and the state survives JSON
    back = A.PassMerger.from_dict(json.loads(json.dumps(m.to_dict())))
    assert back.add(_pass([_card(2, urn=False), _card(1, urn=True)])) == []
    assert len(back.posts) == 3


def test_merger_returns_a_card_seen_twice_in_one_pass_once_in_its_upgraded_form() -> None:
    # the hosted driver uploads what add() returns: the stale first sighting would lose the permalink
    m = A.PassMerger("hiring ai trainer", cap=10)
    new = m.add(_pass([_card(1, urn=False, text="first sighting"), _card(1, urn=True, text="second sighting")]))
    assert len(new) == 1 and new[0] is m.posts[0]
    assert new[0].source_ref == "urn:li:activity:7300000000000000001" and new[0].link_kind == "post"
    assert new[0].url.endswith("/feed/update/urn:li:activity:7300000000000000001/")
    assert new[0].text == "first sighting"  # first sighting still wins the rest


def test_merger_component_key_merge_ignores_missing_or_bad_keys_and_respects_the_cap() -> None:
    m = A.PassMerger("k", cap=2)
    a, b = F.post(1), F.post(2)
    a["raw_card"] = {**a["raw_card"], "component_key": "bad key"}  # whitespace: not a usable key
    b["raw_card"] = {**b["raw_card"], "component_key": "bad key"}
    assert len(m.add(_pass([a, b]))) == 2  # distinct URNs, an invalid shared key never merges them
    # at the cap, a later URN sighting of a kept ck: card still upgrades it
    capped = A.PassMerger("k", cap=1)
    capped.add(_pass([_card(5, urn=False)]))
    assert capped.add(_pass([_card(6, urn=True), _card(5, urn=True)])) == []
    assert [p.source_ref for p in capped.posts] == ["urn:li:activity:7300000000000000005"]


def test_merger_never_merges_two_sightings_with_different_urns() -> None:
    # a shared component key is not proof: two different post URNs are two posts
    m = A.PassMerger("k", cap=5)
    a, b = _card(1, urn=True), _card(2, urn=True)
    b["raw_card"] = {**b["raw_card"], "component_key": a["raw_card"]["component_key"]}
    assert len(m.add(_pass([a]))) == 1
    new = m.add(_pass([b]))
    assert [p.source_ref for p in new] == ["urn:li:activity:7300000000000000002"]
    assert [p.source_ref for p in m.posts] == ["urn:li:activity:7300000000000000001",
                                                "urn:li:activity:7300000000000000002"]
    # a ck: sighting of that key (no URN) still merges into the first kept post
    assert m.add(_pass([_card(1, urn=False)])) == [] and len(m.posts) == 2


def test_merger_json_round_trip() -> None:
    m = A.PassMerger("hiring ai trainer", cap=4)
    m.add(_pass([F.post(1), F.post(3, short_link=True)], scrolls=3, field_misses={"truncated": 1}, cards_found=7))
    d = json.loads(json.dumps(m.to_dict()))
    back = A.PassMerger.from_dict(d)
    assert back.result() == m.result()
    assert back.posts == m.posts and back.posts[0].posted_date == date(2026, 12, 21)
    assert A.post_from_dict(A.post_to_dict(m.posts[1])) == m.posts[1]


# ------------------------------------------------------------------ short links (live finding, rcm never stored)

REDIRECT = load_fixture("short_link_redirect")


def _recorded_resolver(calls: list[str]):
    """``permalink.resolve_short_link`` with the recorded 301 Location injected (no network)."""

    def fetch(url: str) -> str | None:
        calls.append(url)
        return REDIRECT["location"] if url == REDIRECT["request"] else None

    return lambda link: permalink.resolve_short_link(link, fetch=fetch)


def test_short_links_picks_lnkd_in_copied_urls_only() -> None:
    posts = [A.scraped_post(F.post(1)), A.scraped_post(F.post(3, short_link=True)),
             A.scraped_post(F.post(4, raw_card={"copied_url": "https://www.linkedin.com/feed/update/urn:li:activity:1/"})),
             A.scraped_post(F.post(5, raw_card=None))]
    assert A.short_links([p for p in posts if p]) == {"ck:fakeKey0003": "https://lnkd.in/p/fAk3003"}


def test_resolved_short_link_becomes_the_post_permalink_and_rcm_is_never_stored() -> None:
    assert "rcm=" in REDIRECT["location"]  # the recorded live shape carries the sharer's member id
    fake = FakeScraper0().job("job_rec0001", Answer(200, load_fixture("job_succeeded")["body"]))
    with fake.client() as client:
        r = A.react_job(client.job("job_rec0001"), now=NOW)
    result = A.pass_result(r.output, keyword="hiring ai trainer", usage=r.usage)
    short = A.short_links(result.posts)
    assert list(short) == ["ck:fakeKey0003"]
    before = next(p for p in result.posts if p.source_ref == "ck:fakeKey0003")
    assert (before.link_kind, before.url) == ("profile", "https://www.linkedin.com/in/meera-iyer-3")
    calls: list[str] = []
    got = A.resolve_links(short, budget_s=5, resolve=_recorded_resolver(calls))
    assert calls == ["https://lnkd.in/p/fAk3003"]
    assert (got.attempts, got.found) == (1, 1)
    url = got.links["ck:fakeKey0003"]
    assert url == "https://www.linkedin.com/feed/update/urn:li:activity:7300000000000000003/"
    posts = apply_links(result.posts, got.links)
    resolved = next(p for p in posts if p.url == url)
    assert (resolved.source_ref, resolved.link_kind) == ("urn:li:activity:7300000000000000003", "post")
    stored = json.dumps([A.post_to_dict(p) for p in posts]) + json.dumps(got.links)
    assert "rcm" not in stored and "ACoAAFAKEsharer" not in stored and "utm_" not in stored


def test_a_resolved_posts_path_keeps_the_path_only() -> None:
    loc = "https://www.linkedin.com/posts/meera-iyer-3_hiring-share-AbCd/?utm_source=share&rcm=ACoAAFAKEsharer"
    got = A.resolve_links({"ck:k": "https://lnkd.in/p/x1"}, budget_s=5,
                          resolve=lambda link: permalink.resolve_short_link(link, fetch=lambda u: loc))
    assert got.links == {"ck:k": "https://www.linkedin.com/posts/meera-iyer-3_hiring-share-AbCd/"}


def test_an_unresolved_short_link_is_a_miss_and_the_post_keeps_its_profile_link() -> None:
    post = A.scraped_post(F.post(3, short_link=True))
    assert post is not None
    for resolver in (lambda link: link,  # resolve_short_link returns the input when it cannot resolve
                     lambda link: permalink.resolve_short_link(link, fetch=lambda u: None),
                     lambda link: "https://evil.example/posts/x",
                     lambda link: (_ for _ in ()).throw(RuntimeError("boom"))):
        got = A.resolve_links(A.short_links([post]), budget_s=5, resolve=resolver)
        assert (got.links, got.attempts, got.found) == ({}, 1, 0)
        (kept,) = apply_links([post], got.links)
        assert (kept.url, kept.link_kind) == ("https://www.linkedin.com/in/meera-iyer-3", "profile")


def test_resolution_over_budget_is_a_miss_and_does_not_wait() -> None:
    release = threading.Event()

    def slow(link: str) -> str:
        release.wait(5)
        return "https://www.linkedin.com/feed/update/urn:li:activity:9/"

    wanted = {f"ck:{i}": f"https://lnkd.in/p/s{i}" for i in range(3)}
    started = time.monotonic()
    try:
        got = A.resolve_links(wanted, budget_s=0.2, resolve=slow, max_workers=2)
    finally:
        release.set()
    assert time.monotonic() - started < 2
    assert (got.links, got.found) == ({}, 0) and got.attempts == 2  # two started, the third never did


def test_resolve_links_empty_is_free() -> None:
    def boom(link: str) -> str:
        raise AssertionError("never called")

    assert A.resolve_links({}, budget_s=1, resolve=boom).attempts == 0


def test_non_genuine_posts_short_links_are_never_resolved() -> None:
    """Resolution is per wanted ref (discovery asks only for the posts triage kept): others never get a HEAD."""
    posts = [A.scraped_post(F.post(n, short_link=True)) for n in (3, 4, 5)]
    short = A.short_links([p for p in posts if p])
    calls: list[str] = []

    def resolver(link: str) -> str:
        calls.append(link)
        return link

    wanted_refs = ["ck:fakeKey0004"]  # e.g. only post 4 was triaged genuine
    A.resolve_links({r: short[r] for r in wanted_refs if r in short}, budget_s=5, resolve=resolver)
    assert calls == ["https://lnkd.in/p/fAk3004"]


def test_fixtures_never_mutated_by_loading() -> None:
    a = load_fixture("job_succeeded")
    b = copy.deepcopy(a)
    a["body"]["data"]["status"] = "x"
    assert load_fixture("job_succeeded") == b


# ------------------------------------------------------------------ review fixes (SMA-187 Phase 4 fix pass)
def _v2_err(status: int, err: dict | None, header: float | None = None) -> A.Reaction:
    from sales0.scraper.scraper0_client import V2Answer

    body = {"error": err} if err is not None else {}
    return A.react_v2(V2Answer(status, body, header), now=NOW)


def _cooldown(**extra: object) -> dict:
    return {"code": "runner_rate_limited", "message": "paused", "limit": "cooldown", "cooldown_kind": "captcha",
            "job_id": None, "partial": None, "usage": None, **extra}


def test_cooldown_429_without_retry_after_s_uses_safety_cooldown_until() -> None:
    until = "2026-12-23T09:40:00Z"
    r = _v2_err(429, _cooldown(safety={"kind": "captcha", "url": None, "cooldown_until": until}))
    assert r.kind == "cooldown" and r.cooldown_until == datetime(2026, 12, 23, 9, 40, tzinfo=UTC)
    assert A.unavailable_message(r, run_as="asha@acme.example", action="search_posts", tz=UTC) == (
        "scraper0 is pausing asha@acme.example's LinkedIn reads until 09:40 (captcha)")


def test_cooldown_429_without_retry_after_s_uses_safety_retry_after_s_then_the_header() -> None:
    from datetime import timedelta

    r = _v2_err(429, _cooldown(safety={"kind": "captcha", "url": None, "retry_after_s": 300, "cooldown_until": None}))
    assert r.cooldown_until == NOW + timedelta(seconds=300) and r.retry_after_s == 300
    r2 = _v2_err(429, _cooldown(safety=None), header=120.0)  # only the Retry-After header names the end
    assert r2.cooldown_until == NOW + timedelta(seconds=120) and r2.retry_after_s == 120.0
    r3 = _v2_err(429, _cooldown(retry_after_s=60, safety={"cooldown_until": "2026-12-23T11:00:00Z"}), header=9.0)
    assert r3.cooldown_until == NOW + timedelta(seconds=60)  # error.retry_after_s wins over everything else


def test_cooldown_429_with_no_end_at_all_is_still_a_cooldown_with_no_until() -> None:
    r = _v2_err(429, _cooldown(safety=None))
    assert (r.kind, r.cooldown_until) == ("cooldown", None)
    assert "until later (captcha)" in A.unavailable_message(r, run_as="a@b.example", action="search_posts", tz=UTC)


@pytest.mark.parametrize("status", [400, 404, 418, 429, 500, 502])
def test_an_error_answer_without_a_scraper0_code_is_scraper0_unreachable(status: int) -> None:
    for err in (None, {"message": "Bad gateway"}, {"code": None, "message": "nginx"}):
        r = _v2_err(status, err)
        assert (r.kind, r.code, r.http_status) == ("unavailable", A.UNREACHABLE_CODE, status)
        msg = A.unavailable_message(r, run_as="a@b.example", action="search_posts", host="scraper0.example")
        assert msg == f"scraper0 at scraper0.example did not answer (HTTP {status})"
        assert A.unavailable_message(r, run_as="a@b.example", action="search_posts") == (
            f"scraper0 did not answer (HTTP {status})")


@pytest.mark.parametrize("limit", [None, "hourly", 7])
def test_a_429_rate_limit_with_a_missing_or_unknown_limit_is_an_error_not_a_wait(limit: object) -> None:
    err = {"code": "runner_rate_limited", "message": "slow down", "retry_after_s": 5}
    if limit is not None:
        err["limit"] = limit
    r = _v2_err(429, err)
    assert (r.kind, r.code) == ("page_error", "runner_rate_limited")
    assert r.retry_after_s is None


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("HTTP 500 on search", "Page error: HTTP 500 on search"),
        ("Page error: HTTP 500 on search", "Page error: HTTP 500 on search"),
        ("page error: Page Error:  HTTP 500", "Page error: HTTP 500"),
        ("Page errors happen", "Page error: Page errors happen"),
        ("Page error:", "Page error"),
        ("", "Page error"),
    ],
)
def test_page_error_wording_never_doubles_the_prefix(message: str, expected: str) -> None:
    r = A.Reaction("page_error", "plan_failed", message)
    assert A.unavailable_message(r, run_as="a@b.example", action="search_posts") == expected
    assert not A.page_error_detail(message).lower().startswith("page error:")
