"""The Pipeline page tabs: Enquiries (default) | Prospects | Leads | Clients, their counts and columns (q24: a company is
only ever on ONE board, closed companies on none), the old URLs (``?view=companies``, ``?stage=``, ``/leads`` ...) and
the one enquiry status control on the Enquiries board."""

from __future__ import annotations

import re
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from sales0.db.engine import session_scope
from sales0.db.models import Enquiry, Prospect
from sales0.llm import set_llm_client
from sales0.services.crm import deals as deals_service
from sales0.services.crm import prospects
from sales0.web.app import create_app
from tests.integration.web.conftest import HX, make_enquiry, triaged
from tests.support.fake_llm import FakeLLMClient


@pytest.fixture
def web(db_url: str) -> Iterator[TestClient]:
    set_llm_client(FakeLLMClient(responder=lambda req: {"subject": "s", "body": "Hello"}))
    with TestClient(create_app()) as c:
        yield c


def _company(name: str, post: str) -> tuple[int, int, int]:
    """An accepted enquiry + its prospect + company. Returns (enquiry id, prospect id, company id)."""
    fields = triaged("genuine", "Buyer", summary=f"{name} - GenAI workshop")
    fields.update(review_status="accepted", company=name, email=f"x@{post.lower()}.example", contact_person="Priya",
                  author_profile_url=f"https://www.linkedin.com/in/person-{post.lower()}/")
    eid = make_enquiry("P1", text=f"We need AI training for {name}, ref {post}.", **fields)
    with session_scope() as db:
        p = prospects.ensure_for_enquiry(db, eid)
        return eid, p.id, p.company_id  # type: ignore[return-value]


def _main(html: str) -> str:
    return html.split('<main id="main"', 1)[1].split("</main>", 1)[0]


def _count(html: str, key: str) -> int:
    m = re.search(rf'id="tab-{key}"[^>]*>[^<]*<span class="count-pill">(\d+)</span>', html)
    assert m, key
    return int(m.group(1))


def _col(html: str, key: str) -> str:
    """The inner HTML of one board column (``data-stage`` / ``data-status``)."""
    m = re.search(rf'<section class="board__col[^"]*"[^>]*data-(?:stage|status)="{key}".*?</section>', html, re.S)
    assert m, key
    return m.group(0)


def test_default_tab_is_enquiries_with_four_tabs_and_counts(web: TestClient) -> None:
    _company("Acme Logistics", "P1")
    _, _, lead_cid = _company("Globex Insurance", "P2")
    assert web.post(f"/companies/{lead_cid}/mark-lead", follow_redirects=False).status_code == 303
    _company("Initech", "P3")
    html = web.get("/pipeline").text
    main = _main(html)
    assert 'id="enquiry-board"' in main and 'id="pipeline-board"' not in main
    assert re.search(r'id="tab-enquiries"[^>]*aria-current="page"', main)
    labels = re.findall(r'id="tab-(\w+)"', main)
    assert labels == ["enquiries", "prospects", "leads", "clients"]
    # q24: the lead's enquiry is not on the Enquiries board any more (one board per company)
    assert (_count(main, "enquiries"), _count(main, "prospects"), _count(main, "leads"), _count(main, "clients")) == (2, 0, 1, 0)
    assert 'id="pipeline-help"' in main and "nobody has reached out" in main
    assert "Inbox" in main  # to-review items are not here, the help says where they stay


def test_each_tab_has_its_own_help_text_and_unknown_tab_falls_back(web: TestClient) -> None:
    helps = {}
    for tab in ("enquiries", "prospects", "leads", "clients"):
        page = web.get(f"/pipeline?tab={tab}")
        assert page.status_code == 200
        helps[tab] = re.search(r'<p id="pipeline-help">(.*?)</p>', page.text, re.S).group(1)  # type: ignore[union-attr]
        assert helps[tab].startswith("What is this?")
    assert len(set(helps.values())) == 4
    fallback = web.get("/pipeline?tab=nonsense").text
    assert re.search(r'id="tab-enquiries"[^>]*aria-current="page"', fallback)


def test_old_urls_map_to_the_matching_tab(web: TestClient) -> None:
    for url, tab in (("/pipeline?view=companies", "prospects"), ("/pipeline?view=enquiries", "enquiries"),
                     ("/pipeline?stage=prospect", "prospects"), ("/pipeline?stage=lead", "leads"), ("/pipeline?stage=client", "clients"),
                     ("/pipeline?stage=closed", "prospects"), ("/pipeline?tab=leads", "leads"), ("/pipeline?tab=prospects&view=list", "prospects")):
        r = web.get(url)
        assert r.status_code == 200, url
        assert re.search(rf'id="tab-{tab}"[^>]*aria-current="page"', r.text), url
    for path, target in (("/leads", "/pipeline?tab=leads"), ("/clients", "/pipeline?tab=clients"), ("/prospects", "/pipeline?tab=prospects")):
        assert web.get(path, follow_redirects=False).headers["location"] == target
    assert "Companies</a>" not in _main(web.get("/pipeline?view=companies").text).split('id="pipeline-tabs"', 1)[1].split("</nav>", 1)[0]


def test_prospects_tab_columns_hold_only_prospects(web: TestClient) -> None:
    _, _, cid_a = _company("Acme Logistics", "P1")
    _, pid_b, cid_b = _company("Beta Skills", "P2")
    _, _, cid_lead = _company("Globex Insurance", "P3")
    _, _, cid_client = _company("Old Client Ltd", "P4")
    _, pid_closed, cid_closed = _company("Closed Co", "P5")
    web.post("/pipeline/move", headers=HX, data={"company_id": str(cid_b), "target": "prospect:new", "next": "/pipeline"})  # outreach
    assert web.post(f"/pipeline/prospects/{pid_b}/stage", data={"stage": "follow_up"}, headers=HX).status_code == 200
    web.post(f"/companies/{cid_lead}/mark-lead")
    web.post(f"/companies/{cid_client}/mark-client")
    web.post(f"/pipeline/prospects/{pid_closed}/close", data={"reason": "not_interested"}, headers=HX)
    html = web.get("/pipeline?tab=prospects").text
    keys = re.findall(r'<section class="board__col[^"]*"[^>]*data-stage="(\w+)"', html)
    assert keys == ["new", "contacted", "follow_up", "final_follow_up"]  # no Became lead / Closed lanes
    assert f'id="company-{cid_b}"' in _col(html, "follow_up")
    for cid in (cid_a, cid_lead, cid_client, cid_closed):  # New inbound -> Enquiries; lead, client, closed elsewhere
        assert f'id="company-{cid}"' not in html
    assert 'id="closed-lane"' not in html and "Companies → Archived" in html
    assert 'id="enquiry-' in web.get("/pipeline?tab=enquiries").text


def test_a_lead_is_never_on_the_prospects_board(web: TestClient) -> None:
    _, _, cid = _company("Globex Insurance", "P1")
    web.post(f"/companies/{cid}/mark-lead")
    assert f'id="company-{cid}"' not in web.get("/pipeline?tab=prospects").text
    assert f'id="company-{cid}"' in web.get("/pipeline?tab=leads").text


def test_leads_tab_columns_and_clients_list(web: TestClient) -> None:
    _, _, cid_m = _company("Meet Co", "P1")
    _, _, cid_p = _company("Proposal Co", "P2")
    eid_w, _, cid_w = _company("Won Co", "P3")
    _, _, cid_prospect = _company("Still Prospect", "P4")
    web.post(f"/companies/{cid_m}/mark-lead")
    web.post(f"/companies/{cid_p}/mark-lead")
    web.post(f"/companies/{cid_p}/status", data={"sub_status": "engaged"})
    web.post(f"/companies/{cid_w}/mark-lead")
    assert web.post(f"/pipeline/enquiries/{eid_w}/status", data={"status": "won"}, follow_redirects=False).status_code == 303
    web.post(f"/companies/{cid_w}/suggestion", data={"decision": "accept"})  # q25: Won only suggests Client; a person confirms
    html = web.get("/pipeline?tab=leads").text
    keys = re.findall(r'<section class="board__col[^"]*"[^>]*data-stage="(\w+)"', html)
    assert keys == ["qualified", "engaged", "on_hold"]  # SMA-17
    assert f'id="company-{cid_m}"' in _col(html, "qualified") and f'id="company-{cid_p}"' in _col(html, "engaged")
    assert f'id="company-{cid_w}"' not in html and f'id="company-{cid_prospect}"' not in html  # won -> Clients only
    assert _count(html, "leads") == 2 and _count(html, "clients") == 1 and _count(html, "enquiries") == 1
    clients = web.get("/pipeline?tab=clients").text
    assert 'id="pipeline-list"' in clients and f'id="company-{cid_w}"' in clients and "Next follow-up" in clients
    assert f'id="company-{cid_m}"' not in clients


def test_filters_work_on_every_tab(web: TestClient) -> None:
    _, _, cid_a = _company("Acme Logistics", "P1")
    _, _, cid_b = _company("Beta Skills", "P2")
    _company("Acme Two", "P3")
    web.post(f"/companies/{cid_a}/mark-lead")
    web.post(f"/companies/{cid_b}/mark-lead")
    leads = web.get("/pipeline?tab=leads&q=beta", headers=HX).text
    assert f'id="company-{cid_b}"' in leads and f'id="company-{cid_a}"' not in leads
    clients = web.get("/pipeline?tab=clients&priority=high")
    assert clients.status_code == 200
    enq = web.get("/pipeline?tab=enquiries&q=acme").text
    assert "Acme Two" in enq and "Beta Skills" not in enq


def test_enquiries_board_holds_uncontacted_inbound_with_one_status_control(web: TestClient) -> None:
    eid, _, cid = _company("Acme Logistics", "P1")
    other = make_enquiry("P8", **{**triaged("genuine", "Buyer", summary="Second need"), "review_status": "accepted", "company": "Acme Logistics"})
    with session_scope() as db:
        prospects.ensure_for_enquiry(db, other)
    html = web.get("/pipeline").text
    keys = re.findall(r'<section class="board__col"[^>]*data-status="(\w+)"', html)
    # SMA-31: every status is a column (the parked ones in the collapsed lane), even when empty
    # SMA-138: no Qualified / Engaged / Won columns on the enquiry pipeline
    assert keys == [k for k in deals_service.BOARD_ORDER if k not in ("lost", "no_response", "on_hold", "qualified", "engaged", "won")] + [
        "lost", "no_response", "on_hold"]
    assert 'id="enquiry-' + str(eid) + '"' in _col(html, "open") and 'id="move-strip"' in html
    card = re.search(rf'<article class="pcard" id="enquiry-{eid}".*?</article>', html, re.S).group(0)  # type: ignore[union-attr]
    other_card = re.search(rf'<article class="pcard" id="enquiry-{other}".*?</article>', html, re.S).group(0)  # type: ignore[union-attr]
    # SMA-212: a slim card - no status dropdown, no stage badge, no post / author links; it still drags
    for c in (card, other_card):
        assert "<select" not in c and "<option" not in c and "stage-badge" not in c and "LinkedIn post" not in c
    assert 'draggable="true"' in card and "No follow-up set" in card
    # q25: an enquiry status never moves the company; a person moves it (here: the board move), then it leaves this board
    r = web.post(f"/pipeline/enquiries/{eid}/status", data={"status": "follow_up", "next": "/pipeline?tab=enquiries"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/pipeline?tab=enquiries"
    with session_scope() as db:
        assert db.scalar(select(Prospect.stage)) == "new" and db.scalar(select(Enquiry.deal_status).where(Enquiry.id == eid)) == "follow_up"
    assert f'id="enquiry-{eid}"' in web.get("/pipeline").text
    # SMA-33: moving the company along keeps it on this board (its enquiries follow it forward) ...
    web.post("/pipeline/move", headers=HX, data={"company_id": str(cid), "target": "prospect:final_follow_up", "next": "/pipeline"})
    board = web.get("/pipeline").text
    assert f'id="enquiry-{eid}"' in _col(board, "final_follow_up") and f'id="enquiry-{other}"' in _col(board, "final_follow_up")
    assert f'id="company-{cid}"' not in web.get("/pipeline?tab=prospects").text
    assert 'data-drop-target="prospect:follow_up"' in board and 'data-drop-target="lead:qualified"' in board
    # ... a lead leaves it for the Leads board
    web.post("/pipeline/move", headers=HX, data={"company_id": str(cid), "target": "lead:qualified", "next": "/pipeline"})
    assert f'id="enquiry-{eid}"' not in web.get("/pipeline").text and f'id="enquiry-{other}"' not in web.get("/pipeline").text


def test_company_cards_show_the_people_main_contact_first(web: TestClient) -> None:
    from sales0.db.models import Contact

    with session_scope() as db:
        v = prospects.create_manual(db, name="Priya Menon", company="Peoplecard Co", email="priya@peoplecard.example")
        p = db.get(Prospect, v.id)
        cid = p.company_id
        for name in ("Aaron Early", "Zoe Last", "Mia Third"):
            db.add(Contact(full_name=name, company_id=cid))
        db.flush()
        dup = Contact(full_name="Merged Duplicate", company_id=cid)
        db.add(dup)
        db.flush()
        dup.merged_into_id = p.contact_id
    board = web.get("/pipeline?tab=prospects").text
    card = board[board.index(f'id="company-{cid}"'):]
    card = card[: card.index("</article>")]
    # SMA-212: the card names only the main person (the prospect's contact), linked to their page
    author = re.search(r'<a class="pcard__author" href="/contacts/(\d+)">(.*?)</a>', card).groups()  # type: ignore[union-attr]
    assert author == (str(p.contact_id), "Priya Menon") and "Aaron Early" not in card and "Merged Duplicate" not in card
    listing = web.get("/pipeline?tab=prospects&layout=list").text
    row = listing[listing.index(f'<tr id="company-{cid}"'):]
    assert "Priya Menon, Aaron Early, Zoe Last" in row[: row.index("</tr>")]


def test_slim_card_shows_next_or_overdue_follow_up_and_owner_initial(web: TestClient) -> None:
    """SMA-212: company + priority, the person, the offering, "Next · date" / red "Overdue · date" / "No follow-up set", and the
    owner's initial - nothing else (no stage badge, no Move button, no people list)."""
    from datetime import timedelta

    from sales0.clock import local_today, utcnow
    from sales0.config import get_settings
    from sales0.db.models import Company, FollowUp, TeamMember

    today = local_today(get_settings().tz)
    with session_scope() as db:
        late = prospects.create_manual(db, name="Meera Iyer", company="Cedar Analytics", email="meera@cedar.example")
        soon = prospects.create_manual(db, name="Daniel Cruz", company="Bluepeak Systems", email="dan@bluepeak.example")
        db.query(FollowUp).delete()
        db.add(FollowUp(prospect_id=late.id, kind="custom", due_on=today - timedelta(days=5)))
        db.add(FollowUp(prospect_id=soon.id, kind="custom", due_on=today + timedelta(days=1)))
        db.add(FollowUp(prospect_id=soon.id, kind="custom", due_on=today - timedelta(days=9), done_at=utcnow()))
        g = TeamMember(name="Gita Rao", email="gita@team.example", role="member")
        db.add(g)
        db.flush()
        db.get(Company, db.get(Prospect, late.id).company_id).owner_member_id = g.id
        late_cid, soon_cid = db.get(Prospect, late.id).company_id, db.get(Prospect, soon.id).company_id
    html = web.get("/pipeline?tab=prospects").text

    def card(cid: int) -> str:
        return re.search(rf'<article class="pcard" id="company-{cid}".*?</article>', html, re.S).group(0)  # type: ignore[union-attr]

    a, b = card(late_cid), card(soon_cid)
    assert f'href="/companies/{late_cid}"' in a and ">Meera Iyer</a>" in a
    assert 'class="pcard__due is-overdue">Overdue · ' + (today - timedelta(days=5)).strftime("%-d %b") in a
    assert 'class="pcard__owner"' in a and ">G</span>" in a
    assert '<span class="pcard__due">Next · ' + (today + timedelta(days=1)).strftime("%-d %b") in b  # the done one is ignored
    assert 'class="pcard__owner"' not in b
    for c in (a, b):
        assert "stage-badge" not in c and "Move…" not in c and "pcard__people" not in c and "enquir" not in c
