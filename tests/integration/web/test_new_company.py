"""SMA-286: "New company" on the Companies page: creates a company (on no board), shows a same-name / same-website /
same-LinkedIn company instead of a duplicate, and lets a person create a same-website company anyway."""

from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from sales0.db.engine import session_scope
from sales0.db.models import Company
from sales0.services.crm import companies

HX = {"HX-Request": "true"}


def _count() -> int:
    with session_scope() as db:
        return db.scalar(select(func.count()).select_from(Company)) or 0


def test_companies_page_has_the_new_company_button(client: TestClient) -> None:
    page = client.get("/companies").text
    assert 'id="btn-new-company"' in page and 'action="/companies/new"' in page


def test_new_company_is_created_and_opens(client: TestClient) -> None:
    r = client.post("/companies/new", data={"name": "Zeta Analytics", "website": "zeta.example", "city": "Pune"}, follow_redirects=False)
    assert r.status_code == 303
    with session_scope() as db:
        co = db.scalar(select(Company).where(Company.name == "Zeta Analytics"))
        assert co is not None and co.website == "zeta.example" and co.city == "Pune" and co.stage is None
    assert r.headers["location"] == f"/companies/{co.id}"
    hx = client.post("/companies/new", data={"name": "Eta Labs"}, headers=HX)
    assert hx.status_code == 204 and hx.headers["HX-Redirect"].startswith("/companies/")


def test_a_duplicate_is_shown_instead_of_created(client: TestClient) -> None:
    with session_scope() as db:
        old = companies.get_or_create(db, "Acme Training Pvt Ltd", website="https://acme.example/")
    before = _count()
    same = client.post("/companies/new", data={"name": "acme training pvt ltd"}, headers=HX)
    assert same.status_code == 200 and 'id="new-company-error"' in same.text and f'href="/companies/{old.id}"' in same.text
    web = client.post("/companies/new", data={"name": "Acme Learning", "website": "www.acme.example"}, headers=HX)
    assert "same website" in web.text and f'href="/companies/{old.id}"' in web.text and 'id="nc-allow"' in web.text
    assert _count() == before
    # a person says it is a different company
    ok = client.post("/companies/new", data={"name": "Acme Learning", "website": "www.acme.example", "allow_duplicate": "1"}, headers=HX)
    assert ok.status_code == 204 and _count() == before + 1
    # the exact same name is never created, even "anyway"
    again = client.post("/companies/new", data={"name": "Acme Learning", "allow_duplicate": "1"}, headers=HX)
    assert again.status_code == 200 and _count() == before + 1
    # plain form: the page again, form open, with the match
    page = client.post("/companies/new", data={"name": "Acme Learning"})
    assert page.status_code == 200 and "<html" in page.text.lower() and 'id="new-company" open' in page.text


def test_live_check_lists_look_alikes_while_typing(client: TestClient) -> None:
    with session_scope() as db:
        old = companies.get_or_create(db, "Beta Logistics Private Limited")
    r = client.post("/companies/new/check", data={"name": "beta logistics"}, headers=HX)
    assert f'href="/companies/{old.id}"' in r.text
    assert 'id="new-company-matches"' not in client.post("/companies/new/check", data={"name": "Gamma"}, headers=HX).text
    bad = client.post("/companies/new", data={"name": ""}, headers=HX)
    assert "needs a name" in bad.text
