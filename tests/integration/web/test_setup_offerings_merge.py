"""SMA-139 routes: Setup > Offerings > Merge offerings. Review (preview) changes nothing and shows the counts; Merge
needs confirm=1, moves everything, deletes the sources, answers htmx / plain form / JSON, re-points the admin's own
offering-filter cookie; members get 403."""

from __future__ import annotations

from html import unescape
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from sales0.db.engine import session_scope
from sales0.db.models import (
    Company,
    CompanyOffering,
    Deck,
    Enquiry,
    Keyword,
    MessageTemplate,
    Offering,
    TeamMember,
    TriageCriterion,
)
from sales0.web.offering_filter import COOKIE_NAME
from tests.integration.web.conftest import HX, make_enquiry

JSON = {"Accept": "application/json"}
A_NAME, B_NAME = "AI corporate workshops", "Technical AI training"


def _oid(name: str) -> int:
    with session_scope() as db:
        return int(db.scalar(select(Offering.id).where(Offering.name == name)))


@pytest.fixture
def seeded(client: TestClient) -> dict[str, int]:
    """A and B with references (the spec's success-criteria shape); C = Products, untouched."""
    a, b, c = _oid(A_NAME), _oid(B_NAME), _oid("Products")
    e1 = make_enquiry("P1", text="Acme wants an AI workshop for its managers next quarter")
    e2 = make_enquiry("P1", text="Globex needs a generative AI training for engineers")
    e3 = make_enquiry("P1", text="Initech looks for a hands-on LLM bootcamp")
    with session_scope() as db:
        for eid, (off, ai) in zip((e1, e2, e3), ((a, a), (a, None), (None, b)), strict=True):
            row = db.get(Enquiry, eid)
            row.offering_id, row.ai_offering_id = off, ai
        db.add_all([
            Keyword(text="ai workshop for teams", offering_id=a, group_name=A_NAME),
            Keyword(text="genai workshop", offering_id=a, group_name=A_NAME),
            Keyword(text="llm bootcamp", offering_id=b, group_name=B_NAME),
            TriageCriterion(kind="exclude", text="Exclude: recruiters", position=900, offering_id=a),
            TriageCriterion(kind="exclude", text="Exclude: recruiters", position=910, offering_id=b),
            TriageCriterion(kind="include", text="Include: L&D heads", position=900, offering_id=b),
        ])
        x = Company(name="Merge X Ltd", name_key="merge x ltd")
        y = Company(name="Merge Y Ltd", name_key="merge y ltd")
        db.add_all([x, y])
        db.flush()
        db.add_all([
            CompanyOffering(company_id=x.id, offering_id=a, source="ai"),
            CompanyOffering(company_id=x.id, offering_id=b, source="manual"),
            CompanyOffering(company_id=y.id, offering_id=b, source="ai"),
            MessageTemplate(offering_id=a, name="A intro", subject="Hi", body="Hello"),
            Deck(offering_id=b, name="B deck", filename="b.pdf", stored_path="decks/b.pdf", sha256="0" * 64, size_bytes=10),
        ])
        return {"a": a, "b": b, "c": c, "x": x.id, "y": y.id}


def _rows() -> dict[str, Any]:
    with session_scope() as db:
        return {
            "offerings": sorted(db.execute(select(Offering.id, Offering.name, Offering.active)).all()),
            "enquiries": sorted(db.execute(select(Enquiry.id, Enquiry.offering_id, Enquiry.ai_offering_id)).all()),
            "keywords": sorted(db.execute(select(Keyword.id, Keyword.offering_id, Keyword.group_name)).all()),
            "rules": sorted(db.execute(select(TriageCriterion.id, TriageCriterion.offering_id)).all()),
            "tags": sorted(db.execute(select(CompanyOffering.company_id, CompanyOffering.offering_id, CompanyOffering.source)).all()),
            "templates": sorted(db.execute(select(MessageTemplate.id, MessageTemplate.offering_id)).all()),
            "decks": sorted(db.execute(select(Deck.id, Deck.offering_id)).all()),
        }


def _form(ids: list[int], target: str, **extra: str) -> dict[str, Any]:
    return {"offering_ids": [str(i) for i in ids], "target": target, **extra}


# ------------------------------------------------------------------------------------------------- page
def test_offerings_page_has_the_closed_merge_card_with_every_offering(client: TestClient, seeded: dict[str, int]) -> None:
    html = unescape(client.get("/setup/offerings").text)
    card = html.split('id="offering-merge"', 1)[1].split("</details>", 1)[0]
    assert html.split('id="offering-merge"', 1)[0].rstrip().endswith("<details class=\"card\"")  # closed by default
    assert "Merge offerings" in card and "Review merge" in card and 'value="new"' in card
    for oid in (seeded["a"], seeded["b"], seeded["c"]):
        assert f'name="offering_ids" value="{oid}"' in card and f'name="target" value="{oid}"' in card
    assert "· 2 enquiries" in card  # A: two enquiries (offering or AI pick)
    assert 'id="offering-merge-confirm"' in card


# ------------------------------------------------------------------------------------------------- preview
def test_preview_shows_the_confirm_card_with_counts_and_changes_nothing(client: TestClient, seeded: dict[str, int]) -> None:
    before = _rows()
    r = client.post("/setup/offerings/merge/preview", data=_form([seeded["a"], seeded["b"]], str(seeded["a"])), headers=HX)
    assert r.status_code == 200
    html = unescape(r.text)
    assert html.strip().startswith('<div id="offering-merge-confirm"')
    assert f"Merge {B_NAME} into {A_NAME}" in html
    assert "1 enquiry" in html and "1 by AI pick" in html
    assert "1 keyword" in html and "2 triage rules" in html and "(1 duplicate will be dropped)" in html
    assert "1 company tag" in html and "0 email templates" in html and "1 deck" in html
    assert f"{B_NAME} will be deleted. This cannot be undone." in html
    assert 'name="confirm" value="1"' in html and 'hx-post="/setup/offerings/merge"' in html and "Cancel" in html
    assert _rows() == before


def test_preview_into_a_new_offering_names_both_sources(client: TestClient, seeded: dict[str, int]) -> None:
    r = client.post("/setup/offerings/merge/preview", headers=HX,
                    data=_form([seeded["a"], seeded["b"]], "new", new_name="AI enablement", new_group="Training"))
    html = unescape(r.text)
    assert f"Merge {A_NAME}, {B_NAME} into AI enablement" in html and "(a new offering in Training)" in html
    assert f"{A_NAME} and {B_NAME} will be deleted." in html
    assert 'name="new_name" value="AI enablement"' in html


def test_plain_form_preview_renders_the_page_with_the_open_confirm_card(client: TestClient, seeded: dict[str, int]) -> None:
    r = client.post("/setup/offerings/merge/preview", data=_form([seeded["a"], seeded["b"]], str(seeded["a"])))
    html = unescape(r.text)
    assert r.status_code == 200 and '<details class="card" id="offering-merge" open>' in html
    assert f"Merge {B_NAME} into {A_NAME}" in html and "Offerings by group" in html


def test_preview_json_has_the_counts(client: TestClient, seeded: dict[str, int]) -> None:
    body = client.post("/setup/offerings/merge/preview", data=_form([seeded["a"], seeded["b"]], str(seeded["a"])), headers=JSON).json()
    assert body["ok"] and body["data"]["rules_dropped"] == 1 and body["data"]["merged_names"] == [B_NAME]


# ------------------------------------------------------------------------------------------------- merge
def test_merge_without_confirm_is_refused_and_changes_nothing(client: TestClient, seeded: dict[str, int]) -> None:
    before = _rows()
    data = _form([seeded["a"], seeded["b"]], str(seeded["a"]))
    r = client.post("/setup/offerings/merge", data=data, headers=JSON)
    assert r.status_code == 400 and r.json()["error"]["code"] == "confirm_required"
    assert client.post("/setup/offerings/merge", data={**data, "confirm": "0"}).status_code == 400
    assert _rows() == before


def test_htmx_merge_into_existing_moves_everything_and_toasts(client: TestClient, seeded: dict[str, int]) -> None:
    a, b = seeded["a"], seeded["b"]
    r = client.post("/setup/offerings/merge", data={**_form([a, b], str(a)), "confirm": "1"}, headers=HX)
    assert r.status_code == 200
    html = unescape(r.text)
    listing = html.split('<div id="offering-list"', 1)[1].split('<details class="card" id="offering-merge"', 1)[0]
    assert B_NAME not in listing and A_NAME in listing
    assert (f"Merged {B_NAME} into {A_NAME}: 1 enquiry, 1 keyword, 2 rules (1 duplicate dropped), "
            "1 company tag (1 duplicate dropped), 0 templates, 1 deck moved.") in html
    merge_card = html.split('id="offering-merge" hx-swap-oob="true"', 1)[1]
    assert f'value="{b}"' not in merge_card.split("</details>", 1)[0]
    with session_scope() as db:
        assert db.get(Offering, b) is None
        assert db.scalar(select(func.count()).select_from(Enquiry).where(
            (Enquiry.offering_id == a) | (Enquiry.ai_offering_id == a))) == 3
        assert db.scalar(select(func.count()).select_from(Keyword).where(Keyword.offering_id == a, Keyword.group_name == A_NAME)) == 3
        assert db.scalar(select(func.count()).select_from(TriageCriterion).where(TriageCriterion.offering_id == a)) == 2
        assert sorted(db.execute(select(CompanyOffering.company_id, CompanyOffering.source).where(CompanyOffering.offering_id == a)).all()) == sorted(
            [(seeded["x"], "manual"), (seeded["y"], "ai")])
        assert db.scalar(select(Deck.offering_id)) == a and db.scalar(select(MessageTemplate.offering_id)) == a
    page = unescape(client.get("/setup/offerings").text)
    assert B_NAME not in page and "· 3 enquiries" in page


def test_plain_form_merge_into_new_redirects_with_a_flash(client: TestClient, seeded: dict[str, int]) -> None:
    a, b = seeded["a"], seeded["b"]
    r = client.post("/setup/offerings/merge", follow_redirects=False,
                    data={**_form([a, b], "new", new_name="AI enablement", new_group="Training"), "confirm": "1"})
    assert r.status_code == 303 and r.headers["location"] == "/setup/offerings"
    page = unescape(client.get("/setup/offerings").text)
    assert f"Merged {A_NAME}, {B_NAME} into AI enablement: 3 enquiries" in page
    listing = page.split('<div id="offering-list"', 1)[1].split("</datalist>", 1)[0]
    assert "AI enablement" in listing and A_NAME not in listing and B_NAME not in listing
    with session_scope() as db:
        assert db.get(Offering, a) is None and db.get(Offering, b) is None


def test_json_merge_returns_the_merge_result(client: TestClient, seeded: dict[str, int]) -> None:
    a, b = seeded["a"], seeded["b"]
    body = client.post("/setup/offerings/merge", data={**_form([a, b], str(a)), "confirm": "1"}, headers=JSON).json()
    assert body["ok"]
    data = body["data"]
    assert data["target"]["id"] == a and data["target"]["enquiry_count"] == 3
    assert data["merged_names"] == [B_NAME] and data["source_ids"] == [b] and data["target_new"] is False
    assert (data["keywords"], data["rules_moved"], data["rules_dropped"], data["company_tags_dropped"], data["decks"]) == (1, 2, 1, 1, 1)


def test_the_admins_offering_cookie_follows_the_merge(client: TestClient, seeded: dict[str, int]) -> None:
    a, b = seeded["a"], seeded["b"]
    client.cookies.set(COOKIE_NAME, str(b))
    r = client.post("/setup/offerings/merge", data={**_form([a, b], str(a)), "confirm": "1"}, headers=HX)
    cookie = r.headers.get("set-cookie", "")
    assert f"{COOKIE_NAME}={a}" in cookie and "Path=/" in cookie and "samesite=lax" in cookie.lower()


def test_a_cookie_on_another_offering_is_left_alone(client: TestClient, seeded: dict[str, int]) -> None:
    a, b, c = seeded["a"], seeded["b"], seeded["c"]
    client.cookies.set(COOKIE_NAME, str(c))
    r = client.post("/setup/offerings/merge", data={**_form([a, b], str(a)), "confirm": "1"}, headers=HX)
    assert COOKIE_NAME not in r.headers.get("set-cookie", "")


# ------------------------------------------------------------------------------------------------- refusals
@pytest.mark.parametrize(
    ("case", "code", "status", "message"),
    [
        ("one", "offering_merge_invalid", 400, "Pick two or more offerings to merge."),
        ("untickedtarget", "offering_merge_invalid", 400, "Choose which offering to merge into."),
        ("clash", "offering_duplicate", 409, "An offering named 'Products' already exists. Tick it to merge it too, or pick another name."),
        ("unknown", "not_found", 404, None),
        # R2-a: '²'.isdigit() is True but int('²') raises; a 30-digit id overflows the DB integer. Neither may 500.
        ("superscriptid", "offering_merge_invalid", 400, "Pick two or more offerings to merge."),
        ("fullwidthid", "offering_merge_invalid", 400, "Pick two or more offerings to merge."),
        ("superscripttarget", "offering_merge_invalid", 400, "Choose which offering to merge into."),
        ("hugeid", "not_found", 404, None),
        ("int32edgeid", "not_found", 404, None),
        ("zeroid", "not_found", 404, None),
        ("hugetarget", "offering_merge_invalid", 400, "Choose which offering to merge into."),
    ],
)
def test_refusals_change_nothing_on_both_routes(
    client: TestClient, seeded: dict[str, int], case: str, code: str, status: int, message: str | None
) -> None:
    a, b, c = seeded["a"], seeded["b"], seeded["c"]
    data = {
        "one": _form([a], str(a)),
        "untickedtarget": _form([a, b], str(c)),
        "clash": _form([a, b], "new", new_name="products"),
        "unknown": _form([a, 999999], str(a)),
        "superscriptid": {"offering_ids": [str(a), "\u00b2"], "target": str(a)},
        "fullwidthid": {"offering_ids": [str(a), "\uff11"], "target": str(a)},
        "superscripttarget": _form([a, b], "\u00b2"),
        "hugeid": {"offering_ids": [str(a), "1" * 30], "target": str(a)},
        "int32edgeid": {"offering_ids": [str(a), str(2**31)], "target": str(a)},
        "zeroid": {"offering_ids": [str(a), "0"], "target": str(a)},
        "hugetarget": _form([a, b], "1" * 30),
    }[case]
    before = _rows()
    for path, extra in (("/setup/offerings/merge/preview", {}), ("/setup/offerings/merge", {"confirm": "1"})):
        r = client.post(path, data={**data, **extra}, headers=JSON)
        assert r.status_code == status and r.json()["error"]["code"] == code
        if message:
            assert r.json()["error"]["message"] == message
            toast = client.post(path, data={**data, **extra}, headers=HX)
            assert toast.headers.get("HX-Retarget") == "#toasts" and message in unescape(toast.text)
    plain = client.post("/setup/offerings/merge", data={**data, "confirm": "1"}, follow_redirects=False)
    assert plain.status_code == 303 and plain.headers["location"] == "/setup/offerings"
    assert _rows() == before


def test_members_get_403_on_both_routes_and_nothing_changes(client: TestClient, seeded: dict[str, int]) -> None:
    with session_scope() as db:
        if db.scalar(select(func.count()).select_from(TeamMember).where(TeamMember.role == "admin")) == 0:
            db.add(TeamMember(name="Ada Admin", email="ada-merge@example.com", role="admin"))
        bob = TeamMember(name="Bob Member", email="bob-merge@example.com", role="member")
        db.add(bob)
        db.flush()
        bob_id = bob.id
    assert client.post("/team/acting", data={"member_id": bob_id, "next": "/setup/offerings"}, follow_redirects=False).status_code == 303
    before = _rows()
    data = {**_form([seeded["a"], seeded["b"]], str(seeded["a"])), "confirm": "1"}
    for path in ("/setup/offerings/merge/preview", "/setup/offerings/merge"):
        r = client.post(path, data=data, headers=JSON)
        assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"
    assert _rows() == before
