"""SMA-172: the Enquiries tab of /pipeline filters by the company's owner (``owner=<member id>|none``). It combines with
the other filters, rides along in every card's ``next`` URL, ignores unknown values and exists only on the Enquiries
tab; the tab count pills are not narrowed by it."""

from __future__ import annotations

import re
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from sales0.db.engine import session_scope
from sales0.db.models import TeamMember
from sales0.llm import set_llm_client
from sales0.services.crm import lifecycle, prospects
from sales0.services.crm import priority as priority_service
from sales0.web.app import create_app
from tests.integration.web.conftest import make_enquiry, triaged
from tests.support.fake_llm import FakeLLMClient


@pytest.fixture
def web(db_url: str) -> Iterator[TestClient]:
    set_llm_client(FakeLLMClient(responder=lambda req: {"subject": "s", "body": "Hello"}))
    with TestClient(create_app()) as c:
        yield c


def _member(name: str, *, active: bool = True) -> int:
    with session_scope() as db:
        m = TeamMember(name=name, email=f"{name.lower().replace(' ', '.')}@example.test", active=active)
        db.add(m)
        db.flush()
        return m.id


def _enquiry(name: str, post: str, owner: int | None = None, prio: str | None = None) -> int:
    """An accepted on-board enquiry with its own company, optionally owned by ``owner`` and at priority ``prio``."""
    fields = triaged("genuine", "Buyer", summary=f"{name} - GenAI workshop")
    fields.update(review_status="accepted", company=name, email=f"x@{post.lower()}.example", contact_person="Priya",
                  author_profile_url=f"https://www.linkedin.com/in/person-{post.lower()}/")
    eid = make_enquiry("P1", text=f"We need AI training for {name}, ref {post}.", **fields)
    with session_scope() as db:
        p = prospects.ensure_for_enquiry(db, eid)
        if owner is not None:
            lifecycle.set_owner(db, p.company_id, owner)
        if prio:
            priority_service.set_priority(db, p.id, prio)
    return eid


def _no_company_enquiry(post: str) -> int:
    fields = triaged("genuine", "Buyer", summary="Unknown person - needs help")
    fields.update(review_status="accepted", contact_person="Ravi", deal_status="open")
    return make_enquiry("P1", text=f"Need help with AI, ref {post}.", **fields)


def _main(html: str) -> str:
    return html.split('<main id="main"', 1)[1].split("</main>", 1)[0]


def _cards(html: str) -> set[int]:
    return {int(x) for x in re.findall(r'<article class="pcard" id="enquiry-(\d+)"', html)}


def _col_count(html: str, key: str) -> int:
    m = re.search(rf'data-status="{key}".*?<span class="count-pill">(\d+)</span>', html, re.S)
    assert m, key
    return int(m.group(1))


def _tab_count(html: str, key: str) -> int:
    m = re.search(rf'id="tab-{key}"[^>]*>[^<]*<span class="count-pill">(\d+)</span>', html)
    assert m, key
    return int(m.group(1))


def _owner_select(html: str) -> str:
    m = re.search(r'<select[^>]*id="f-owner".*?</select>', html, re.S)
    assert m, "no #f-owner"
    return m.group(0)


def test_filter_by_member_unassigned_and_any(web: TestClient) -> None:
    a, b = _member("Asha"), _member("Bala")
    e1 = _enquiry("Acme Logistics", "P1", owner=a)
    e2 = _enquiry("Globex Insurance", "P2", owner=b)
    e3 = _enquiry("Initech", "P3")
    e4 = _no_company_enquiry("P4")

    everyone = _cards(_main(web.get("/pipeline?tab=enquiries&owner=").text))
    assert {e1, e2, e3, e4} <= everyone

    page = web.get(f"/pipeline?tab=enquiries&owner={a}")
    assert page.status_code == 200
    main = _main(page.text)
    assert _cards(main) == {e1}
    assert re.search(rf'<option value="{a}" selected>Asha</option>', _owner_select(main))

    unassigned = _main(web.get("/pipeline?tab=enquiries&owner=none").text)
    assert _cards(unassigned) == {e3, e4}  # an enquiry with no company counts as Unassigned
    assert re.search(r'<option value="none" selected>Unassigned</option>', _owner_select(unassigned))


def test_options_order_and_inactive_members(web: TestClient) -> None:
    _member("Zed")
    _member("Asha")
    _member("Mo", active=False)
    sel = _owner_select(_main(web.get("/pipeline?tab=enquiries").text))
    labels = re.findall(r"<option[^>]*>([^<]*)</option>", sel)
    assert labels[:2] == ["Any", "Unassigned"]
    members = labels[2:]  # the test app also has its signed-in admin
    assert members == sorted(members, key=lambda x: x.removesuffix(" (inactive)"))
    assert [x for x in members if x in ("Asha", "Mo (inactive)", "Zed")] == ["Asha", "Mo (inactive)", "Zed"]
    assert re.search(r'<option value="" selected>Any</option>', sel)


def test_owner_combines_with_priority_and_search_and_column_counts_follow(web: TestClient) -> None:
    a = _member("Asha")
    b = _member("Bala")
    e1 = _enquiry("Acme Logistics", "P1", owner=a, prio="high")
    e_freight = _enquiry("Acme Freight", "P2", owner=a, prio="low")
    _enquiry("Acme Shipping", "P3", owner=b, prio="high")
    main = _main(web.get(f"/pipeline?tab=enquiries&owner={a}&priority=high").text)
    assert _cards(main) == {e1}
    assert _col_count(main, "open") == 1
    # tab counts are not narrowed by owner
    assert _tab_count(main, "enquiries") == 3
    assert _cards(_main(web.get(f"/pipeline?tab=enquiries&owner={a}&q=freight").text)) == {e_freight}
    assert _cards(_main(web.get(f"/pipeline?tab=enquiries&owner={b}&q=freight").text)) == set()


def test_owner_rides_in_next_and_status_change_keeps_it(web: TestClient) -> None:
    a = _member("Asha")
    e1 = _enquiry("Acme Logistics", "P1", owner=a)
    _enquiry("Initech", "P2")
    main = _main(web.get(f"/pipeline?tab=enquiries&owner={a}").text)
    nexts = re.findall(r'<input type="hidden" name="next" value="([^"]*)"', main)
    assert nexts and all(f"owner={a}" in n for n in nexts)
    # the Enquiries tab link keeps it; the company tabs have no owner filter, so their links drop it
    assert f"owner={a}" in re.search(r'id="tab-enquiries"[^>]*', main).group(0)  # type: ignore[union-attr]
    assert "owner=" not in re.search(r'id="tab-prospects"[^>]*', main).group(0)  # type: ignore[union-attr]
    r = web.post(f"/pipeline/enquiries/{e1}/status", data={"status": "contacted", "next": nexts[0].replace("&amp;", "&")},
                 follow_redirects=False)
    assert r.status_code == 303 and f"owner={a}" in r.headers["location"]
    after = _main(web.get(r.headers["location"]).text)
    assert _cards(after) == {e1}


def test_htmx_body_refresh_keeps_filter(web: TestClient) -> None:
    a = _member("Asha")
    e1 = _enquiry("Acme Logistics", "P1", owner=a)
    _enquiry("Initech", "P2")
    body = web.get(f"/pipeline?tab=enquiries&owner={a}", headers={"HX-Request": "true"}).text
    assert _cards(body) == {e1}


@pytest.mark.parametrize("bogus", ["999999", "abc", "-1", "1e3", "99999999999999999999", "%C2%B2", "%D9%A3"])
def test_unknown_owner_is_ignored(web: TestClient, bogus: str) -> None:
    _member("Asha")
    e1 = _enquiry("Acme Logistics", "P1")
    page = web.get(f"/pipeline?tab=enquiries&owner={bogus}")
    assert page.status_code == 200
    main = _main(page.text)
    assert _cards(main) == _cards(_main(web.get("/pipeline?tab=enquiries").text)) == {e1}
    assert re.search(r'<option value="" selected>Any</option>', _owner_select(main))
    assert "owner=" not in "".join(re.findall(r'name="next" value="([^"]*)"', main))


@pytest.mark.parametrize("bogus", ["%C2%B2", "%D9%A3"])
def test_unicode_digit_characteristic_is_ignored(web: TestClient, bogus: str) -> None:
    # '²' and Arabic-Indic '٣' pass str.isdigit() but int() rejects them: the filter is dropped, not a 500.
    e1 = _enquiry("Acme Logistics", "P1")
    for tab in ("enquiries", "prospects"):
        page = web.get(f"/pipeline?tab={tab}&characteristic={bogus}")
        assert page.status_code == 200
        assert "characteristic=" not in "".join(re.findall(r'name="next" value="([^"]*)"', _main(page.text)))
    assert e1 in _cards(_main(web.get(f"/pipeline?tab=enquiries&characteristic={bogus}").text))


def test_owner_absent_on_company_tabs(web: TestClient) -> None:
    a = _member("Asha")
    _enquiry("Acme Logistics", "P1", owner=a)
    for tab in ("prospects", "leads", "clients"):
        page = web.get(f"/pipeline?tab={tab}&owner={a}")
        assert page.status_code == 200
        main = _main(page.text)
        assert 'id="f-owner"' not in main
        assert f"owner={a}" not in main


def test_owner_with_no_enquiries_says_the_filter_hides_them(web: TestClient) -> None:
    a, b = _member("Asha"), _member("Bala")
    _enquiry("Acme Logistics", "P1", owner=a)
    main = _main(web.get(f"/pipeline?tab=enquiries&owner={b}").text)
    assert _cards(main) == set()
    assert "No enquiries match these filters." in main and "No accepted enquiries yet" not in main
    assert 'href="/pipeline?tab=enquiries"' in main  # "Show every owner"
