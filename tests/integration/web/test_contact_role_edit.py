"""SMA-134: a person's role at a company is edited on the person's page (``#contact-roles``); the company page's People
section shows it read-only with a "Change role" link, and the old company-page role route is gone."""

from __future__ import annotations

import re
from html import unescape

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from sales0.config import reset_settings

from sales0.db.engine import session_scope
from sales0.db.models import ContactLink
from sales0.services.crm import companies, lifecycle
from sales0.web.app import create_app
from tests.support.fake_zer0 import FakeZer0, set_zer0_env

JSON = {"Accept": "application/json"}
EVIL = "https://evil.example"


def _company_with_person(name: str = "Acme Logistics", person: str = "Hari HR", role: str | None = "HR / L&D") -> tuple[int, int]:
    with session_scope() as db:
        cid = companies.get_or_create_row(db, name).id
        view = lifecycle.add_person(db, cid, full_name=person, email=f"{person.split()[0].lower()}@{name.split()[0].lower()}.example",
                                    role=role)
        return cid, view.id


def _company_link_role(contact_id: int, company_id: int) -> str | None:
    with session_scope() as db:
        return db.scalar(select(ContactLink.role).where(ContactLink.contact_id == contact_id, ContactLink.entity_type == "company",
                                                        ContactLink.entity_id == company_id))


def _people_section(html: str) -> str:
    return html.split('id="company-people"', 1)[1].split("</section>", 1)[0]


def _role_row(html: str, company_id: int) -> str:
    part = html.split(f'id="contact-role-{company_id}"', 1)[1]
    return part.split("</form>", 1)[0]


# ---------------------------------------------------------------------- company page: read-only
def test_company_page_shows_role_read_only_with_change_role_link(client: TestClient) -> None:
    cid, pid = _company_with_person()
    page = client.get(f"/companies/{cid}").text
    people = _people_section(page)
    assert "HR / L&amp;D" in people and 'data-role="HR / L&amp;D"' in people
    assert f'href="/contacts/{pid}#contact-roles"' in people and "role-edit-link" in people and "Change role" in people
    assert f"/people/{pid}/role" not in page
    # the only role_other / role select left in People is the Add person form's
    assert people.count('name="role_other"') == 1
    add_form = people.split('id="add-company-person"', 1)[1]
    assert 'name="role_other"' in add_form and 'name="role"' in add_form
    assert "Save role" not in people


def test_company_page_person_without_role_shows_role_not_set(client: TestClient) -> None:
    cid, pid = _company_with_person(person="Nora None", role=None)
    people = _people_section(client.get(f"/companies/{cid}").text)
    row = people.split(f'id="company-contact-{pid}"', 1)[1]
    assert "Role not set" in row.split("</a>", 2)[1] or "Role not set" in row[:800]
    assert f'href="/contacts/{pid}#contact-roles"' in row


# ---------------------------------------------------------------------- person page: the Roles card
def test_person_page_roles_card_lists_each_company_and_preselects(client: TestClient) -> None:
    cid, pid = _company_with_person()
    with session_scope() as db:
        other = companies.get_or_create_row(db, "Beta Labs").id
        lifecycle.set_person_role(db, other, pid, "Procurement lead")
    page = client.get(f"/contacts/{pid}").text
    assert 'id="contact-roles"' in page
    acme, beta = _role_row(page, cid), _role_row(page, other)
    assert f'href="/companies/{cid}"' in acme and f'action="/contacts/{pid}/companies/{cid}/role"' in acme
    assert re.search(r'<option value="hr_ld" selected>', acme)
    assert 'value="Procurement lead"' in beta and " selected>" not in beta.split('name="role"', 1)[1].split("</select>", 1)[0]
    # ordered by company name
    assert page.index(f'id="contact-role-{cid}"') < page.index(f'id="contact-role-{other}"')


def test_person_with_no_company_sees_the_hint(client: TestClient) -> None:
    created = client.post("/contacts", data={"full_name": "Solo Person", "email": "solo@nowhere.example"}, headers=JSON)
    pid = created.json()["data"]["id"]
    page = unescape(client.get(f"/contacts/{pid}").text)
    roles = page.split('id="contact-roles"', 1)[1].split("</section>", 1)[0]
    assert "Not at any company yet. Add them from a company page's People section." in roles
    assert "<form" not in roles


# ---------------------------------------------------------------------- saving
def test_save_other_role_redirects_and_shows_everywhere(client: TestClient) -> None:
    cid, pid = _company_with_person()
    r = client.post(f"/contacts/{pid}/companies/{cid}/role", data={"role": "other", "role_other": "Procurement lead"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/contacts/{pid}#contact-roles"
    person = client.get(f"/contacts/{pid}").text
    assert "Role saved." in person
    assert 'value="Procurement lead"' in _role_row(person, cid)
    assert "Procurement lead" in _people_section(client.get(f"/companies/{cid}").text)
    assert _company_link_role(pid, cid) == "Procurement lead"


def test_known_key_saves_label_and_json_envelope(client: TestClient) -> None:
    cid, pid = _company_with_person()
    r = client.post(f"/contacts/{pid}/companies/{cid}/role", data={"role": "influencer"}, headers=JSON)
    assert r.status_code == 200
    assert r.json()["data"] == {"contact_id": pid, "company_id": cid, "role": "Influencer"}
    assert _company_link_role(pid, cid) == "Influencer"


def test_blank_role_clears_it(client: TestClient) -> None:
    cid, pid = _company_with_person()
    assert client.post(f"/contacts/{pid}/companies/{cid}/role", data={"role": ""}, follow_redirects=False).status_code == 303
    assert _company_link_role(pid, cid) is None
    with session_scope() as db:
        assert pid not in lifecycle.person_roles(db, cid)
    assert "Role not set" in _people_section(client.get(f"/companies/{cid}").text)


def test_other_with_blank_text_clears_and_text_is_capped(client: TestClient) -> None:
    cid, pid = _company_with_person()
    client.post(f"/contacts/{pid}/companies/{cid}/role", data={"role": "other", "role_other": "   "}, headers=JSON)
    assert _company_link_role(pid, cid) == "Other"  # the old mapping: "Other" with no text saves the label
    long = "x" * 60
    r = client.post(f"/contacts/{pid}/companies/{cid}/role", data={"role": "other", "role_other": long}, headers=JSON)
    assert r.status_code == 200
    saved = _company_link_role(pid, cid)
    assert saved is not None and len(saved) <= 40


def test_two_companies_saving_one_leaves_the_other(client: TestClient) -> None:
    cid, pid = _company_with_person()
    with session_scope() as db:
        other = companies.get_or_create_row(db, "Beta Labs").id
        lifecycle.set_person_role(db, other, pid, "Decision maker")
    client.post(f"/contacts/{pid}/companies/{cid}/role", data={"role": "influencer"}, follow_redirects=False)
    assert _company_link_role(pid, cid) == "Influencer"
    assert _company_link_role(pid, other) == "Decision maker"
    page = client.get(f"/contacts/{pid}").text
    assert page.count('id="contact-role-') == 2


def test_employer_without_a_company_link_gets_a_row_and_saving_creates_the_link(client: TestClient) -> None:
    created = client.post("/contacts", data={"full_name": "Emp Loyee", "email": "emp@gamma.example", "company": "Gamma Co"},
                          headers=JSON)
    pid = created.json()["data"]["id"]
    with session_scope() as db:
        cid = companies.get_or_create_row(db, "Gamma Co").id
        db.query(ContactLink).filter(ContactLink.contact_id == pid, ContactLink.entity_type == "company").delete()
    page = client.get(f"/contacts/{pid}").text
    assert f'id="contact-role-{cid}"' in page
    client.post(f"/contacts/{pid}/companies/{cid}/role", data={"role": "decision_maker"}, follow_redirects=False)
    assert _company_link_role(pid, cid) == "Decision maker"


# ---------------------------------------------------------------------- errors / security
def test_unknown_company_or_contact_is_404(client: TestClient) -> None:
    cid, pid = _company_with_person()
    r = client.post(f"/contacts/{pid}/companies/999999/role", data={"role": "influencer"}, headers=JSON)
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"
    r = client.post(f"/contacts/999999/companies/{cid}/role", data={"role": "influencer"}, headers=JSON)
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"
    with session_scope() as db:
        assert db.scalar(select(ContactLink).where(ContactLink.contact_id == 999999)) is None


def test_old_company_role_route_is_gone(client: TestClient) -> None:
    cid, pid = _company_with_person()
    r = client.post(f"/companies/{cid}/people/{pid}/role", data={"role": "other", "role_other": "Hacked"}, headers=JSON)
    assert r.status_code in (404, 405)
    assert _company_link_role(pid, cid) == "HR / L&D"


def test_cross_origin_post_is_rejected_and_role_unchanged(client: TestClient) -> None:
    cid, pid = _company_with_person()
    r = client.post(f"/contacts/{pid}/companies/{cid}/role", data={"role": "influencer"}, headers={"Origin": EVIL})
    assert r.status_code == 403
    assert _company_link_role(pid, cid) == "HR / L&D"


def test_signed_out_post_redirects_to_login_and_role_unchanged(db_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    cid, pid = _company_with_person()
    FakeZer0().install(monkeypatch)
    set_zer0_env(monkeypatch)
    monkeypatch.setenv("SALES0_SECRET_KEY", "integration-test-secret")
    reset_settings()
    try:
        with TestClient(create_app(), follow_redirects=False) as locked:
            r = locked.post(f"/contacts/{pid}/companies/{cid}/role", data={"role": "influencer"})
            assert r.status_code == 303 and r.headers["location"] == "/login"
    finally:
        reset_settings()
    assert _company_link_role(pid, cid) == "HR / L&D"
