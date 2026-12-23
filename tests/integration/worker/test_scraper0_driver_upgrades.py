"""Hosted scraper0 step driver: a later pass upgrading an already-uploaded post (SMA-187 Phase 4 audit blocker).

``PassMerger`` merges sightings of one card by ``source_ref`` or component key; a later sighting gives a kept post its
URN / post permalink / copied short link but is never returned as new. The hosted driver uploads a post under the ref
of its FIRST sighting, so the upgrade must reach that SeenPost row (``upload_links``) and short links must be keyed by
that ref (the server's ``link_refs`` name it). The local path stores ``merger.result()``: both end with the same
stored permalink. All against the in-memory fake scraper0.
"""

# ruff: noqa: F811  (the ``rig`` / ``fake_scraper0`` fixtures are imported from the discovery driver tests)

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from sales0.db.engine import session_scope
from sales0.db.models import Enquiry, EnquirySource, ScrapeRun, ScrapeRunKeyword, Scraper0RunState, SeenPost
from sales0.services import worker_service
from tests.integration.worker.test_scraper0_driver_discovery import (  # noqa: F401
    PERMALINK,
    Rig,
    fake_scraper0,
    queue_run,
    rig,
    run_local,
    seed_keywords,
)

URN1 = "urn:li:activity:7300000000000000001"
POST1 = f"https://www.linkedin.com/feed/update/{URN1}/"


@pytest.fixture
def two_passes(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Rig:
    monkeypatch.setenv("SALES0_SCRAPE_DATE_FILTERS", "past-week,past-month")
    from sales0.config import reset_settings

    reset_settings()
    return rig


def _card(rig: Rig, n: int, *, urn: bool, **fields) -> dict:  # noqa: ANN003
    """The same SDUI card with its URN + permalink, or as ``ck:<KEY>`` with the author's profile as ``url``."""
    post = rig.fake.post(n, **fields)
    key = f"cardKey{n:04d}"
    post["raw_card"] = {**post["raw_card"], "component_key": key}
    if not urn:
        post.update(source_ref=f"ck:{key}", url=post["author_profile_url"], link_kind="profile")
    return post


def _drive(rig: Rig, path: str, run_id: int) -> None:
    if path == "hosted":
        assert rig.drive(run_id) == "succeeded"
        with session_scope() as db:
            st = db.get(Scraper0RunState, run_id)
            assert st.phase == "done" and st.merger is None  # nothing left queued
    else:
        run_local(rig, run_id)


def _stored(n: int) -> tuple[list[str | None], list[str], list[str]]:
    """(SeenPost.post_url of post ``n``, its enquiry's source_url, the EnquirySource refs of that enquiry)."""
    with session_scope() as db:
        rows = list(db.scalars(select(SeenPost).where(SeenPost.author_name == f"Meera Iyer {n}")))
        urls = [r.post_url for r in rows]
        eids = {r.enquiry_id for r in rows if r.enquiry_id is not None}
        sources = [e.source_url for e in db.scalars(select(Enquiry).where(Enquiry.id.in_(eids)))]
        refs = sorted(db.scalars(select(EnquirySource.source_ref).where(EnquirySource.enquiry_id.in_(eids))))
        return urls, sources, refs


@pytest.mark.parametrize("path", ["hosted", "local"])
def test_a_later_pass_with_the_permalink_upgrades_the_already_uploaded_post(two_passes: Rig, path: str) -> None:
    rig = two_passes
    seed_keywords("hiring ai trainer")
    f = rig.fake
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[_card(rig, 1, urn=False)])))
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[_card(rig, 1, urn=True)])))
    _drive(rig, path, queue_run())
    urls, sources, refs = _stored(1)
    assert urls == [POST1]  # one row, the permalink (not the profile link of the first sighting)
    assert sources == [POST1]
    assert URN1 in refs  # the URN source was added to the enquiry
    assert rig.resolved == []  # nothing to resolve: the permalink came with the second sighting


@pytest.mark.parametrize("path", ["hosted", "local"])
def test_a_short_link_seen_only_on_the_second_sighting_is_resolved_for_the_uploaded_post(
    two_passes: Rig, path: str
) -> None:
    rig = two_passes
    seed_keywords("hiring ai trainer")
    f = rig.fake
    second = _card(rig, 2, urn=True)  # the URN, but no permalink: only the copied lnkd.in link
    # its URN is the one the short link resolves to (the fake resolver's code), as on LinkedIn
    second.update(source_ref="urn:li:activity:7300000000000099002", url=second["author_profile_url"],
                  link_kind="profile")
    second["raw_card"] = {**second["raw_card"], "copied_url": "https://lnkd.in/p/fAk3002"}
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[_card(rig, 2, urn=False)])))
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[second])))
    run_id = queue_run()
    _drive(rig, path, run_id)
    assert rig.resolved == ["https://lnkd.in/p/fAk3002"]
    urls, sources, refs = _stored(2)
    assert urls == [PERMALINK.format(n=2)]
    assert sources == [PERMALINK.format(n=2)]
    assert "urn:li:activity:7300000000000099002" in refs


def _permalink_counters(run_id: int) -> tuple[int, list[int]]:
    """(run ``permalinks_found``, every keyword row's ``permalinks_found``)."""
    with session_scope() as db:
        run = db.get(ScrapeRun, run_id)
        assert run is not None
        rows = db.scalars(select(ScrapeRunKeyword).where(ScrapeRunKeyword.run_id == run_id).order_by(ScrapeRunKeyword.id))
        return run.permalinks_found, [r.permalinks_found for r in rows]


def _advance_until_first_pass_uploaded(rig: Rig, run_id: int) -> None:
    """Step the hosted run until pass 1 is uploaded and pass 2 not yet merged (``pass_index`` 1, pass 2 submitted or
    about to be)."""
    for _ in range(40):
        rig.advance()
        with session_scope() as db:
            st = db.get(Scraper0RunState, run_id)
            if st is not None and st.phase in ("submit", "poll") and int(st.pass_index or 0) == 1 and not st.pending:
                return
        rig.now += timedelta(seconds=31)
    raise AssertionError("pass 1 was never uploaded")


@pytest.mark.parametrize("path", ["hosted", "local"])
def test_a_card_seen_twice_in_one_pass_is_stored_with_the_permalink_of_its_later_sighting(
    two_passes: Rig, path: str
) -> None:
    rig = two_passes
    seed_keywords("hiring ai trainer")
    f = rig.fake
    # one pass sees the card first as ``ck:`` (profile link), then again with its URN + permalink
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[_card(rig, 1, urn=False), _card(rig, 1, urn=True)])))
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[])))
    run_id = queue_run()
    _drive(rig, path, run_id)
    urls, sources, refs = _stored(1)
    assert urls == [POST1]  # one row, uploaded in its upgraded form (not the stale first sighting)
    assert sources == [POST1]
    assert URN1 in refs
    assert _permalink_counters(run_id) == (0, [0])  # a permalink that came with the card is never counted


@pytest.mark.parametrize("path", ["hosted", "local"])
def test_a_later_pass_permalink_counts_the_same_permalinks_found_hosted_and_local(two_passes: Rig, path: str) -> None:
    rig = two_passes
    seed_keywords("hiring ai trainer")
    f = rig.fake
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[_card(rig, 1, urn=False)])))
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[_card(rig, 1, urn=True)])))
    run_id = queue_run()
    _drive(rig, path, run_id)
    assert _stored(1)[0] == [POST1]
    # local stores the merged post with its permalink and counts only resolved short links: hosted matches it
    assert _permalink_counters(run_id) == (0, [0])


def test_a_saved_state_from_before_queued_refs_and_upgrade_links_still_upgrades_the_uploaded_post(
    two_passes: Rig,
) -> None:
    rig = two_passes
    seed_keywords("hiring ai trainer")
    f = rig.fake
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[_card(rig, 1, urn=False)])))
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[_card(rig, 1, urn=True)])))
    run_id = queue_run()
    _advance_until_first_pass_uploaded(rig, run_id)
    with session_scope() as db:  # what a row saved by the previous release holds: PassMerger.to_dict() only
        st = db.get(Scraper0RunState, run_id)
        assert st is not None and st.merger is not None
        assert "queued_refs" in st.merger
        st.merger = {k: v for k, v in st.merger.items() if k not in ("queued_refs", "upgrade_links")}
    assert rig.drive(run_id) == "succeeded"
    urls, sources, refs = _stored(1)
    assert urls == [POST1]
    assert sources == [POST1]
    assert URN1 in refs
    assert _permalink_counters(run_id) == (0, [0])
    with session_scope() as db:
        st = db.get(Scraper0RunState, run_id)
        assert st.phase == "done" and st.merger is None


def test_a_crash_inside_the_upgrade_upload_keeps_the_queue_and_the_retry_counts_nothing_twice(
    two_passes: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = two_passes
    seed_keywords("hiring ai trainer")
    f = rig.fake
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[_card(rig, 1, urn=False)])))
    f.queue_job("search_posts", f.succeeded(f.feed(posts=[_card(rig, 1, urn=True)])))
    original = worker_service.upload_links
    crashed: list[bool] = []

    def crash_once(db, run_id, row_id, req, *, on_applied=None, count=True, **kw):  # noqa: ANN001, ANN003, ANN202
        if count or crashed:  # only the driver's upgrade upload (count=False) crashes, once
            return original(db, run_id, row_id, req, on_applied=on_applied, count=count, **kw)

        def applied_then_crash(answer):  # noqa: ANN001, ANN202
            if on_applied is not None:
                on_applied(answer)
            crashed.append(True)
            raise RuntimeError("synthetic crash after the links were attached, before the commit")

        return original(db, run_id, row_id, req, on_applied=applied_then_crash, count=count, **kw)

    monkeypatch.setattr(worker_service, "upload_links", crash_once)
    run_id = queue_run()
    for _ in range(40):
        report = rig.advance()
        if "error" in [s.did for s in report.steps]:
            break
        rig.now += timedelta(seconds=31)
    assert crashed
    with session_scope() as db:
        st = db.get(Scraper0RunState, run_id)
        assert st is not None
        assert st.phase == "upload"
        assert (st.merger or {}).get("upgrade_links")  # the queue survived: nothing was acknowledged
        # (on SQLite the per-link SAVEPOINT in upload_links may already have written the permalink: the retry
        # re-attaches it idempotently, below)
    assert _permalink_counters(run_id) == (0, [0])
    rig.now += timedelta(seconds=31)
    assert rig.drive(run_id) == "succeeded"
    urls, sources, refs = _stored(1)
    assert urls == [POST1]
    assert sources == [POST1]
    assert refs.count(URN1) == 1
    assert _permalink_counters(run_id) == (0, [0])  # the retry counted nothing (and nothing twice)
    with session_scope() as db:
        st = db.get(Scraper0RunState, run_id)
        assert st.phase == "done" and st.merger is None
