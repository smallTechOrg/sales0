"""SMA-196: the company merge picker offers the real duplicate - same name once case, punctuation, invisible characters
and legal words are ignored - first, even when many companies share the first word.
SMA-197: an enquiry's post link is the post (captured, or rebuilt from the post's activity id), never the author's
profile; existing ones are repaired once."""

from __future__ import annotations

from html import unescape

from fastapi.testclient import TestClient
from sqlalchemy import select

from sales0.db.engine import session_scope
from sales0.db.models import Company, Enquiry, EnquirySource
from sales0.services import seen_posts
from sales0.services.crm import companies
from sales0.services.dedupe import post_permalink
from tests.integration.web.conftest import make_enquiry, triaged

PROFILE = "https://www.linkedin.com/in/priya-menon/"


def _company(db, name: str) -> int:  # type: ignore[no-untyped-def]
    return companies.get_or_create_row(db, name).id  # type: ignore[union-attr]


def test_the_real_duplicate_is_offered_first(client: TestClient) -> None:
    with session_scope() as db:
        keep = _company(db, "Tech Mahindra Pvt. Ltd.")
        for i in range(15):  # many companies with the same first word, alphabetically before the duplicate
            _company(db, f"Tech Aaa {i:02d}")
        dup = _company(db, "TECH MAHINDRA PRIVATE LIMITED")
        hidden = _company(db, "Tech​ Mahindra")  # an invisible character in the name
        offered = [c.id for c in companies.merge_candidates(db, keep)]
        assert set(offered[:2]) == {dup, hidden}
        assert [c.id for c in companies.merge_candidates(db, keep, "tech mahindra pvt ltd")][:2] == sorted([dup, hidden], key=lambda i: db.get(Company, i).name_key)
    page = unescape(client.get(f"/companies/{keep}").text)
    assert f'<option value="{dup}">' in page


def test_post_links_are_posts_never_profiles(client: TestClient) -> None:
    assert post_permalink(PROFILE, "urn:li:activity:7300000000000000005") == \
        "https://www.linkedin.com/feed/update/urn:li:activity:7300000000000000005/"
    assert post_permalink(PROFILE, "paste:abc") is None
    eid = make_enquiry("P1", **triaged("genuine", "Buyer", company="Acme"))
    other = make_enquiry("P2", **triaged("genuine", "Buyer", company="Beta"))
    with session_scope() as db:
        e = db.get(Enquiry, eid)
        e.source_url, e.author_profile_url, e.activity_id = PROFILE, None, "7300000000000000007"
        o = db.get(Enquiry, other)
        o.source_url, o.author_profile_url, o.activity_id = PROFILE, None, None
        db.execute(EnquirySource.__table__.update().where(EnquirySource.enquiry_id == other).values(source_ref="search:x", source_url=PROFILE))
        assert seen_posts.repair_post_links(db, force=True) == 2
        e, o = db.get(Enquiry, eid), db.get(Enquiry, other)
        assert e.source_url == "https://www.linkedin.com/feed/update/urn:li:activity:7300000000000000007/"
        assert e.author_profile_url == PROFILE  # the profile is kept in its own field
        assert o.source_url is None and o.author_profile_url == PROFILE
    page = unescape(client.get(f"/enquiries/{eid}").text)
    assert 'id="enquiry-post-link"' in page and "urn:li:activity:7300000000000000007" in page
    assert 'id="enquiry-post-missing"' in unescape(client.get(f"/enquiries/{other}").text)
    with session_scope() as db:
        assert db.scalar(select(Enquiry.id).where(Enquiry.source_url == PROFILE)) is None
