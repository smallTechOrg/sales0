"""SMA-192: a shortened LinkedIn post link (lnkd.in/...) is accepted as the post link and opens the right post: it is
expanded to the full post link when LinkedIn says where it goes, else kept as typed (it still opens the post)."""

from __future__ import annotations

from html import unescape

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from sales0.db.engine import session_scope
from sales0.db.models import Enquiry
from sales0.scraper.urls import is_short_link, link_kind_of
from sales0.services import short_links

SHORT = "https://lnkd.in/gAbC123x"
FULL = "https://www.linkedin.com/posts/acme-hr_genai-workshop-activity-7300000000000000042-AbCd"
TEXT = "We need a two-day GenAI workshop for 40 managers in Pune next month - please send a proposal soon."


def test_short_links_are_post_links() -> None:
    assert is_short_link(SHORT) and link_kind_of(SHORT) == "post"
    assert not is_short_link("https://lnkd.in/") and not is_short_link("https://example.com/lnkd.in/x")


def test_expanding_a_redirect_and_the_leaving_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(short_links, "_fetch", lambda url: (301, FULL + "?utm_source=share", ""))
    assert short_links.expand(SHORT) == FULL
    page = f'<html><a data-tracking-control-name="external_url_click" href="{FULL}?trk=x">Open</a></html>'
    monkeypatch.setattr(short_links, "_fetch", lambda url: (200, None, page))
    assert short_links.expand(SHORT) == FULL

    def boom(url: str):  # type: ignore[no-untyped-def]
        raise OSError("no network")

    monkeypatch.setattr(short_links, "_fetch", boom)
    assert short_links.expand(SHORT) is None and short_links.normalise(SHORT) == SHORT


def test_adding_an_enquiry_with_a_short_link(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(short_links, "_fetch", lambda url: (301, FULL, ""))
    r = client.post("/enquiries/add", data={"text": TEXT, "link": SHORT}, follow_redirects=False)
    assert r.status_code in (200, 303)
    with session_scope() as db:
        e = db.scalar(select(Enquiry).where(Enquiry.raw_text == TEXT))
        assert e is not None and e.source_url == FULL  # expanded to the full post link
        eid = e.id
    # not expandable (offline): accepted as typed, shown as the post
    def boom(url: str):  # type: ignore[no-untyped-def]
        raise OSError("no network")

    monkeypatch.setattr(short_links, "_fetch", boom)
    r = client.post(f"/enquiries/{eid}/edit", data={"source_url": SHORT}, headers={"Accept": "application/json"})
    assert r.status_code == 200
    page = unescape(client.get(f"/enquiries/{eid}").text)
    assert f'id="enquiry-post-link" href="{SHORT}"' in page
