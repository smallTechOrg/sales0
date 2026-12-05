"""SMA-124: a company's own email / phone stay on the company, apart from its people; existing company-only "people" are
folded into the company (unless anything was ever done with them).
SMA-133: every enquiry added by hand carries its LinkedIn post link; the enquiry page's "Post" is the post, never a
profile."""

from __future__ import annotations

from html import unescape

from fastapi.testclient import TestClient
from sqlalchemy import select

from sales0.db.engine import session_scope
from sales0.db.models import Company, Contact, Enquiry, FollowUpNote
from sales0.services.crm import company_contacts, contacts, prospects
from tests.integration.web.conftest import HX, make_enquiry, triaged

POST = "https://www.linkedin.com/posts/acme-hr_genai-workshop-activity-7300000000000000001-abcd/"
PROFILE = "https://www.linkedin.com/in/priya-menon/"


def test_add_company_keeps_its_email_and_phone_on_the_company(client: TestClient) -> None:
    client.post("/pipeline/prospects", data={"company": "Acme Training", "email": "info@acme.example", "phone": "+91 80 1234 5678"})
    with session_scope() as db:
        co = db.scalar(select(Company).where(Company.name == "Acme Training"))
        assert (co.email, co.phone) == ("info@acme.example", "+91 80 1234 5678")
        assert db.scalar(select(Contact).where(Contact.company_id == co.id)) is None  # no "person" named Acme Training
        cid = co.id
    page = unescape(client.get(f"/companies/{cid}").text)
    assert 'id="company-email"' in page and "info@acme.example" in page and 'id="co-email"' in page
    # a named person still becomes a person, with their own details
    client.post("/pipeline/prospects", data={"company": "Beta Labs", "name": "Ravi Kumar", "email": "ravi@beta.example"})
    with session_scope() as db:
        beta = db.scalar(select(Company).where(Company.name == "Beta Labs"))
        ravi = db.scalar(select(Contact).where(Contact.full_name == "Ravi Kumar"))
        assert beta.email is None and ravi is not None and ravi.email == "ravi@beta.example"


def test_edit_the_company_email_and_phone(client: TestClient) -> None:
    with session_scope() as db:
        cid = db.get(Company, prospects.create_manual(db, name="Gamma Co", company="Gamma Co").company_id).id
    client.post(f"/companies/{cid}", data={"email": "hello@gamma.example", "phone": "080 555"}, headers=HX)
    with session_scope() as db:
        co = db.get(Company, cid)
        assert (co.email, co.phone) == ("hello@gamma.example", "080 555")
    bad = client.post(f"/companies/{cid}", data={"email": "not an email"}, headers={"Accept": "application/json"})
    assert bad.status_code == 400


def test_an_enquiry_email_with_no_person_named_is_the_companys(client: TestClient) -> None:
    eid = make_enquiry("P1", **triaged("genuine", "Buyer", company="Delta Learning", email="training@delta.example",
                                       contact_person=None))
    client.post("/inbox/decide", data={"enquiry_ids": str(eid), "decision": "accept"}, headers=HX)
    with session_scope() as db:
        e = db.get(Enquiry, eid)
        co = db.get(Company, e.company_id)
        assert co.email == "training@delta.example"
        assert db.scalar(select(Contact).where(Contact.email == "training@delta.example")) is None


def test_existing_company_only_people_move_to_the_company(client: TestClient) -> None:
    with session_scope() as db:
        p = prospects.create_manual(db, name="Epsilon Co", company="Epsilon Co")
        co = db.get(Company, p.company_id)
        co.email = None
        # the old behaviour: a "person" named after the company, holding the company's details
        old, _ = contacts.upsert_row(db, full_name="Epsilon Co", email="info@epsilon.example", phone="080 111", company_id=co.id)
        theta = prospects.create_manual(db, name="Theta Co", company="Theta Co")
        busy, _ = contacts.upsert_row(db, full_name="Theta Co", email="ops@theta.example", company_id=theta.company_id)
        # another company whose two company-only "people" disagree: left for a person to sort out
        zeta = db.get(Company, prospects.create_manual(db, name="Zeta Co", company="Zeta Co").company_id)
        nameless, _ = contacts.upsert_row(db, full_name=None, email="sales@zeta.example", company_id=zeta.id)
        contacts.upsert_row(db, full_name="Zeta Co", email="hr@zeta.example", company_id=zeta.id)
        db.add(FollowUpNote(prospect_id=theta.id, company_id=theta.company_id, raw_text="Called ops", happened_on=p.created_at.date(),
                            contact_id=busy.id))
        db.flush()
        old_id, nameless_id, busy_id, cid = old.id, nameless.id, busy.id, co.id
        moved = company_contacts.move_company_only_people(db, force=True)
        assert moved == 1
        co = db.get(Company, cid)
        assert (co.email, co.phone) == ("info@epsilon.example", "080 111")
        assert db.get(Contact, old_id) is None
        assert db.get(Contact, nameless_id) is not None and db.get(Contact, busy_id) is not None  # kept: they disagree / activity


def test_a_hand_added_enquiry_needs_its_linkedin_post_link(client: TestClient) -> None:
    text = "We need a two-day GenAI workshop for 40 managers in Pune next month - please send a proposal."
    for link, why in (("", "Add the link to the LinkedIn post"), (PROFILE, "not a LinkedIn post")):
        r = client.post("/enquiries/add", data={"text": text, "link": link}, headers={"Accept": "application/json"})
        assert r.status_code == 400 and why in r.json()["error"]["message"]
    page = unescape(client.get("/pipeline?tab=enquiries").text)
    assert "Link to the LinkedIn post (required)" in page


def test_the_post_label_never_links_a_profile(client: TestClient) -> None:
    eid = make_enquiry("P2", **triaged("genuine", "Buyer", company="Eta Co"))
    with session_scope() as db:
        db.get(Enquiry, eid).source_url = PROFILE  # what some discovered posts carry
    page = unescape(client.get(f"/enquiries/{eid}").text)
    assert 'id="enquiry-post-link"' not in page and 'id="enquiry-post-missing"' in page and "Post link missing" in page
    # editing in a profile link is refused; a post link is kept and shown as the post
    bad = client.post(f"/enquiries/{eid}/edit", data={"source_url": PROFILE + "x"}, headers={"Accept": "application/json"})
    assert bad.status_code == 400
    client.post(f"/enquiries/{eid}/edit", data={"source_url": POST}, headers=HX)
    page = unescape(client.get(f"/enquiries/{eid}").text)
    assert f'id="enquiry-post-link" href="{POST}"' in page and ">LinkedIn post<" in page
