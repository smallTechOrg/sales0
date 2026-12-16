"""SMA-230: text typed or pasted into a free-form field keeps its line and paragraph breaks - on save the server only
turns CRLF into LF and trims the outside (never collapses the inside), and on display the saved text sits in an element
whose class keeps white-space (``.pre-wrap``, ``.timeline__text``, ``.notes-item__body``), autoescaped, without ``<br>``."""

from __future__ import annotations

import html
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from sales0.clock import local_today
from sales0.config import get_settings
from sales0.db.engine import session_scope
from sales0.db.models import Company, Contact, Enquiry, FollowUp, FollowUpNote, Meeting, Prospect, ProspectNote, TeamMember
from sales0.db.models import Client, Lead, MessageTemplate, Offering, TimelineEvent, TriageCriterion
from sales0.services import criteria
from sales0.services.crm import contacts, followup_flow, leads, prospects
from tests.integration.web.conftest import HX, make_enquiry, triaged

J = {"Accept": "application/json"}

# What a person pastes: Windows line ends, a blank line, inner double spaces and an HTML probe that must stay escaped.
PASTED = "  Line one\r\nLine two  with  spaces\r\n\r\nSecond paragraph <script>alert(1)</script>  \r\n"
STORED = "Line one\nLine two  with  spaces\n\nSecond paragraph <script>alert(1)</script>"
SHOWN = html.escape(STORED, quote=False)  # how autoescape writes it into the page (newlines untouched)
KEEP = ("pre-wrap", "timeline__text", "notes-item__body")


def _today():  # type: ignore[no-untyped-def]
    return local_today(get_settings().tz)


def _variant(text: str, tag: str) -> str:
    return text.replace("Line one", f"Line one ({tag})")


def _kept_in(page: str, text: str, classes: tuple[str, ...] = ("pre-wrap",)) -> bool:
    """True when ``text`` (already HTML-escaped) sits inside an element whose class list has one of ``classes``."""
    for m in re.finditer(r'<(\w+)\b[^>]*\bclass="([^"]*)"[^>]*>', page):
        tag, cls = m.group(1), m.group(2).split()
        if not any(c in cls for c in classes):
            continue
        body = page[m.end():page.find(f"</{tag}>", m.end())]
        if text in body:
            return True
    return False


def _escaped_only(page: str) -> None:
    assert "<script>alert(1)</script>" not in page  # autoescape stays on
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "Line one<br" not in page and "Line two  with  spaces<br" not in page  # no nl2br markup


@pytest.fixture
def team(client: TestClient) -> dict[str, int]:
    with session_scope() as db:
        ids = {}
        for name in ("Sai", "Gunjan"):
            m = TeamMember(name=name, email=f"{name.lower()}@team.example", role="admin" if name == "Sai" else "member")
            db.add(m)
            db.flush()
            ids[name] = m.id
        p = prospects.create_manual(db, name="Northwind Learning", company="Northwind Learning")
        ids["pid"], ids["cid"] = p.id, db.get(Prospect, p.id).company_id
        arjun, _ = contacts.upsert_row(db, full_name="Arjun Mehta", email="arjun@northwind.example", company_id=ids["cid"])
        contacts.link(db, arjun.id, "prospect", p.id)
        ids["arjun"] = arjun.id
    client.post("/team/acting", data={"member_id": ids["Sai"], "next": "/home"})
    return ids


def _planned(team: dict[str, int], owner: str = "Gunjan") -> int:
    with session_scope() as db:
        _log, f = followup_flow.save_new(db, followup_flow.Target(team["pid"]), plan_next=True, next_text="Send the deck",
                                         next_on=_today() + timedelta(days=3), for_member=team[owner], contact=str(team["arjun"]))
        return f.id  # type: ignore[union-attr]


# ---------------------------------------------------------------------------------------------- follow-up "What happened"
def test_new_follow_up_note_keeps_its_line_breaks_in_history(client: TestClient, team: dict[str, int]) -> None:
    r = client.post(f"/followups/prospect/{team['pid']}/new", headers=HX, data={
        "note": PASTED, "contact": str(team["arjun"]), "happened_on": _today().isoformat(), "mediums": ["whatsapp"]})
    assert r.status_code == 200, r.text
    with session_scope() as db:
        log = db.scalar(select(FollowUpNote).where(FollowUpNote.prospect_id == team["pid"]))
        assert log.notes == STORED and log.raw_text == STORED  # CRLF -> LF, outer trim, inner spaces and blank line kept
    page = client.get(f"/companies/{team['cid']}").text
    history = page.split('id="fs-history"', 1)[1]
    assert _kept_in(history, SHOWN)  # the History entry is a .pre-wrap element holding the exact text
    _escaped_only(page)
    # state survives a reload
    assert _kept_in(client.get(f"/companies/{team['cid']}").text.split('id="fs-history"', 1)[1], SHOWN)


def test_the_spec_example_is_stored_with_lf(client: TestClient, team: dict[str, int]) -> None:
    r = client.post(f"/followups/prospect/{team['pid']}/new", headers=J, data={
        "note": "Line one\r\nLine two\r\n\r\nSecond paragraph", "contact": str(team["arjun"]),
        "happened_on": _today().isoformat(), "mediums": ["call"]})
    assert r.status_code == 200, r.text
    with session_scope() as db:
        assert db.scalar(select(FollowUpNote.notes).where(FollowUpNote.prospect_id == team["pid"])) == "Line one\nLine two\n\nSecond paragraph"
    assert _kept_in(client.get(f"/companies/{team['cid']}").text, "Line one\nLine two\n\nSecond paragraph")


def test_next_text_stays_one_line(client: TestClient, team: dict[str, int]) -> None:
    r = client.post(f"/followups/prospect/{team['pid']}/new", headers=J, data={
        "next_on": "1", "next_text": "Send\r\npricing   now", "next_when": "pick",
        "next_date": (_today() + timedelta(days=2)).isoformat(), "for_member": str(team["Sai"]), "contact": str(team["arjun"])})
    assert r.status_code == 200, r.text
    with session_scope() as db:
        assert db.scalar(select(FollowUp.note).where(FollowUp.prospect_id == team["pid"])) == "Send pricing now"


def test_done_note_keeps_its_line_breaks(client: TestClient, team: dict[str, int]) -> None:
    fid = _planned(team, owner="Sai")
    r = client.post(f"/followups/{fid}/complete", headers=HX, data={
        "note": _variant(PASTED, "done"), "contact": str(team["arjun"]), "mediums": ["email"]})
    assert r.status_code == 200, r.text
    with session_scope() as db:
        assert db.scalar(select(FollowUpNote.notes).where(FollowUpNote.done_follow_up_id == fid)) == _variant(STORED, "done")
    assert _kept_in(client.get(f"/companies/{team['cid']}").text, _variant(SHOWN, "done"))


def test_blank_follow_up_note_is_still_refused(client: TestClient, team: dict[str, int]) -> None:
    r = client.post(f"/followups/prospect/{team['pid']}/new", headers=J, data={
        "note": " \r\n \r\n ", "contact": str(team["arjun"]), "happened_on": _today().isoformat(), "mediums": ["call"]})
    assert r.status_code == 400  # only whitespace: nothing happened, nothing saved
    with session_scope() as db:
        assert db.scalar(select(FollowUpNote).where(FollowUpNote.prospect_id == team["pid"])) is None


# ---------------------------------------------------------------------------------------------- reviews
def test_add_review_notes_keep_their_line_breaks(client: TestClient, team: dict[str, int]) -> None:
    fid = _planned(team)
    assert client.post(f"/followups/{fid}/send-review", headers=HX, data={"reviewer": str(team["Sai"])}).status_code == 200
    r = client.post(f"/followups/{fid}/add-review", headers=HX, data={"notes": PASTED})
    assert r.status_code == 200, r.text
    with session_scope() as db:
        f = db.get(FollowUp, fid)
        assert f.review_note == STORED
        assert db.scalar(select(FollowUpNote.notes).where(FollowUpNote.prospect_id == team["pid"], FollowUpNote.how == "review")) == STORED
    page = client.get(f"/companies/{team['cid']}").text
    assert _kept_in(page, SHOWN)  # .fs-rnote pre-wrap on the row and the History entry
    rnote = re.search(r'<div class="fs-rnote pre-wrap">Review from Sai: (.*?)</div>', page, re.S)
    assert rnote is not None and rnote.group(1) == SHOWN
    _escaped_only(page)


def test_review_request_and_review_keep_inner_spaces_and_newlines(client: TestClient, team: dict[str, int]) -> None:
    fid = _planned(team)
    request_text = "Check the  price\r\n\r\nand the dates <b>bold</b>\r\n"
    r = client.post(f"/pipeline/followups/{fid}/review-request", headers=J,
                    data={"reviewer": str(team["Sai"]), "review_request": request_text})
    assert r.status_code == 200, r.text
    with session_scope() as db:
        assert db.get(FollowUp, fid).review_request == "Check the  price\n\nand the dates <b>bold</b>"
    home = client.get("/home").text  # Sai is the reviewer: the request waits in his Inbox
    assert _kept_in(home, "Check the  price\n\nand the dates &lt;b&gt;bold&lt;/b&gt;")
    assert "<b>bold</b>" not in home
    r = client.post(f"/pipeline/followups/{fid}/review", headers=J, data={"decision": "approve", "note": _variant(PASTED, "rv")})
    assert r.status_code == 200, r.text
    with session_scope() as db:
        assert db.get(FollowUp, fid).review_note == _variant(STORED, "rv")
    assert _kept_in(client.get(f"/companies/{team['cid']}").text, _variant(SHOWN, "rv"))


def test_review_changes_still_needs_a_note(client: TestClient, team: dict[str, int]) -> None:
    fid = _planned(team)
    client.post(f"/pipeline/followups/{fid}/review-request", headers=J, data={"reviewer": str(team["Sai"]), "review_request": "Look"})
    r = client.post(f"/pipeline/followups/{fid}/review", headers=J, data={"decision": "changes", "note": "\r\n  \r\n"})
    assert r.status_code == 400 and "change" in r.json()["error"]["message"]


# ---------------------------------------------------------------------------------------------- notes elsewhere
def test_timeline_note_keeps_its_line_breaks(client: TestClient, team: dict[str, int]) -> None:
    body = "Call notes\n\n- price ok\n- dates  open"
    r = client.post(f"/pipeline/prospects/{team['pid']}/note", headers=HX, data={"body": "  " + body.replace("\n", "\r\n") + "\r\n"})
    assert r.status_code == 200, r.text
    with session_scope() as db:
        stored = db.scalar(select(TimelineEvent.body).where(TimelineEvent.subject_type == "prospect",
                                                            TimelineEvent.subject_id == team["pid"], TimelineEvent.kind == "note"))
        assert stored == body
    page = client.get(f"/companies/{team['cid']}").text
    assert _kept_in(page.split('id="company-notes"', 1)[1], body, KEEP)  # .notes-item__body


def test_pipeline_note_keeps_its_line_breaks(client: TestClient, team: dict[str, int]) -> None:
    r = client.post(f"/pipeline/prospects/{team['pid']}/notes", headers=HX, data={"body": _variant(PASTED, "pn")})
    assert r.status_code == 200, r.text
    with session_scope() as db:
        assert db.scalar(select(ProspectNote.body).where(ProspectNote.prospect_id == team["pid"])) == _variant(STORED, "pn")
    assert _kept_in(r.text, _variant(SHOWN, "pn"), KEEP)  # the Our notes card (.timeline__text)


def test_meeting_notes_and_transcript_keep_their_line_breaks(client: TestClient, team: dict[str, int]) -> None:
    held = (_today() - timedelta(days=1)).strftime("%Y-%m-%dT10:00")
    r = client.post(f"/companies/{team['cid']}/meetings", headers=HX, data={
        "title": "Discovery  call\r\nwith L&D", "held_at": held, "kind": "video", "contact_ids": [str(team["arjun"])],
        "notes": _variant(PASTED, "mn"), "transcript": "Ravi: we have 40\r\n\r\nUs:  great\r\n"})
    assert r.status_code in (200, 204), r.text
    with session_scope() as db:
        m = db.scalar(select(Meeting).where(Meeting.company_id == team["cid"]))
        assert (m.title, m.notes, m.transcript) == ("Discovery call with L&D", _variant(STORED, "mn"), "Ravi: we have 40\n\nUs:  great")
    page = client.get(f"/companies/{team['cid']}").text
    assert _kept_in(page, _variant(SHOWN, "mn")) and _kept_in(page, "Ravi: we have 40\n\nUs:  great")


def test_company_notes_keep_their_line_breaks(client: TestClient, team: dict[str, int]) -> None:
    r = client.post(f"/companies/{team['cid']}", headers=J, data={"notes": _variant(PASTED, "co")})
    assert r.status_code == 200, r.text
    with session_scope() as db:
        assert db.get(Company, team["cid"]).notes == _variant(STORED, "co")
    page = client.get(f"/companies/{team['cid']}").text  # shown in the Company notes box, a textarea, exactly as saved
    m = re.search(r'<textarea[^>]*id="co-notes"[^>]*>(.*?)</textarea>', page, re.S)
    assert m is not None and m.group(1).lstrip("\n") == _variant(SHOWN, "co")
    _escaped_only(page)


def test_contact_notes_keep_their_line_breaks(client: TestClient, team: dict[str, int]) -> None:
    r = client.post(f"/contacts/{team['arjun']}", headers=J, data={"notes": _variant(PASTED, "ct")})
    assert r.status_code == 200, r.text
    with session_scope() as db:
        assert db.get(Contact, team["arjun"]).notes == _variant(STORED, "ct")
    page = client.get(f"/contacts/{team['arjun']}").text
    m = re.search(r'<p class="timeline__text" id="contact-notes">(.*?)</p>', page, re.S)
    assert m is not None and m.group(1) == _variant(SHOWN, "ct")
    _escaped_only(page)


def test_enquiry_notes_keep_their_line_breaks_and_one_line_fields_stay_one_line(client: TestClient, team: dict[str, int]) -> None:
    eid = make_enquiry("P1", text="We need a GenAI workshop for 40 managers in Pune.", **{**triaged("genuine", "Company seeking a workshop", summary="Workshop"), "review_status": "accepted",
                                 "company": "Page Co"})
    with session_scope() as db:
        link = db.get(Enquiry, eid).source_url or "https://www.linkedin.com/feed/update/urn:li:activity:7300000000000000009/"
    r = client.post(f"/enquiries/{eid}/edit", headers=J, data={
        "requirement_summary": "Workshop  for\r\nmanagers", "company": "Page Co", "source_url": link, "notes": _variant(PASTED, "en")})
    assert r.status_code == 200, r.text
    with session_scope() as db:
        e = db.get(Enquiry, eid)
        assert (e.requirement_summary, e.notes) == ("Workshop for managers", _variant(STORED, "en"))
    page = client.get(f"/enquiries/{eid}").text
    m = re.search(r'<dd class="pre-wrap">(.*?)</dd>', page, re.S)
    assert m is not None and m.group(1) == _variant(SHOWN, "en")
    _escaped_only(page)


# ---------------------------------------------------------------------------------------------- criteria rules
RULE_PASTED = "  A college asking for free\r\nguest lectures  or\r\n\r\nstudent <b>workshops</b>\r\n"
RULE_STORED = "A college asking for free\nguest lectures  or\n\nstudent <b>workshops</b>"


def test_a_multi_line_criteria_rule_keeps_its_line_breaks(client: TestClient, team: dict[str, int]) -> None:
    r = client.post("/criteria", headers=J, data={"kind": "exclude", "text": RULE_PASTED})
    assert r.status_code == 200, r.text
    with session_scope() as db:
        row = db.scalar(select(TriageCriterion).where(TriageCriterion.id == r.json()["data"]["id"]))
        assert row.text == RULE_STORED
        # the triage prompt lists rules one per numbered line: the rule goes in as one line
        assert "A college asking for free guest lectures or student <b>workshops</b>" in criteria.active_set(db).exclude
    page = client.get("/criteria").text
    assert _kept_in(page, html.escape(RULE_STORED, quote=False))  # the rule's .pre-wrap cell
    assert "<b>workshops</b>" not in page
    # state survives a reload, and an edit keeps the breaks too
    edited = RULE_PASTED.replace("free", "unpaid")
    assert client.post(f"/criteria/{r.json()['data']['id']}", headers=J, data={"text": edited, "kind": "exclude"}).status_code == 200
    with session_scope() as db:
        assert db.get(TriageCriterion, r.json()["data"]["id"]).text == RULE_STORED.replace("free", "unpaid")
    assert _kept_in(client.get("/criteria").text, html.escape(RULE_STORED.replace("free", "unpaid"), quote=False))


def test_a_rule_that_differs_only_in_spacing_is_a_duplicate(client: TestClient, team: dict[str, int]) -> None:
    assert client.post("/criteria", headers=J, data={"kind": "exclude", "text": RULE_PASTED}).status_code == 200
    r = client.post("/criteria", headers=J, data={"kind": "exclude", "text": "a college asking for FREE guest lectures or student <b>workshops</b>"})
    assert r.status_code == 409
    with session_scope() as db:
        assert len([t for t in db.scalars(select(TriageCriterion.text)) if "guest lectures" in t and "student" in t]) == 1


def test_a_rule_of_only_line_breaks_is_refused(client: TestClient, team: dict[str, int]) -> None:
    r = client.post("/criteria", headers=J, data={"kind": "exclude", "text": "a\r\n\r\n\r\nb"})
    assert r.status_code == 400  # too short once the words are counted


# ---------------------------------------------------------------------------------------------- outreach templates
def test_template_body_keeps_its_line_breaks(client: TestClient, team: dict[str, int]) -> None:
    body = "  Hi {first_name},\r\n\r\nAbout  {company}:\r\n- {requirement}\r\n"
    r = client.post("/outreach/templates/save", data={"name": "Multi  line", "subject": "Hi {first_name}", "body": body},
                    follow_redirects=False)
    assert r.status_code == 303, r.text
    with session_scope() as db:
        row = db.scalar(select(MessageTemplate).where(MessageTemplate.name == "Multi line"))
        assert row is not None and row.body == "Hi {first_name},\n\nAbout  {company}:\n- {requirement}"
        tid = row.id
    r = client.post("/outreach/templates/save", data={"template_id": str(tid), "name": "Multi line", "subject": "S",
                                                      "body": "One\r\nTwo\r\n"}, follow_redirects=False)
    assert r.status_code == 303
    with session_scope() as db:
        assert db.get(MessageTemplate, tid).body == "One\nTwo"


# ---------------------------------------------------------------------------------------------- customers, leads, offerings
def test_client_notes_keep_their_line_breaks_on_create_and_update(client: TestClient, team: dict[str, int]) -> None:
    r = client.post("/pipeline/clients", data={"name": "Old Customer Ltd", "company": "Old Customer Ltd",
                                               "notes": _variant(PASTED, "cl")}, follow_redirects=False)
    assert r.status_code == 303, r.text
    with session_scope() as db:
        row = db.scalar(select(Client).where(Client.name == "Old Customer Ltd"))
        assert row is not None and row.notes == _variant(STORED, "cl")
        client_id = row.id
    r = client.post(f"/pipeline/clients/{client_id}", headers=HX,
                    data={"name": "Old Customer Ltd", "notes": "Renewed\r\n\r\nNext  year\rtoo\r\n", "status": "legacy"})
    assert r.status_code == 204, r.text
    with session_scope() as db:
        assert db.get(Client, client_id).notes == "Renewed\n\nNext  year\ntoo"


def test_lead_outcome_note_keeps_its_line_breaks(client: TestClient, team: dict[str, int]) -> None:
    with session_scope() as db:
        lead_id = leads.convert(db, team["pid"], require_contact=False).id
        leads.move_stage(db, lead_id, "lost", outcome_note="  Went with a vendor\r\n\r\nPrice  too high\r\n")
    with session_scope() as db:
        assert db.get(Lead, lead_id).outcome_note == "Went with a vendor\n\nPrice  too high"


def test_offering_description_counts_a_line_break_once(client: TestClient, team: dict[str, int]) -> None:
    lines = ["x" * 9] * 50  # 50 lines: 499 chars with LF breaks, 548 with the CRLF a browser sends
    sent, kept = "\r\n".join(lines), "\n".join(lines)
    assert len(kept) <= 500 < len(sent)
    r = client.post("/setup/offerings", headers=HX, data={"name": "Line  break audits", "group_name": "Training",
                                                          "description": sent + "\r\n"})
    assert r.status_code == 200 and "Added offering" in html.unescape(r.text), r.text
    with session_scope() as db:
        row = db.scalar(select(Offering).where(Offering.name == "Line  break audits"))
        assert row is not None and row.description == kept
        oid = row.id
    r = client.post(f"/setup/offerings/{oid}", headers=HX, data={"name": "Line  break audits", "group_name": "Training",
                                                                  "description": "One\r\nTwo\rThree"})
    assert r.status_code == 200, r.text
    with session_scope() as db:
        assert db.get(Offering, oid).description == "One\nTwo\nThree"
    too_long = client.post("/setup/offerings", headers=HX, data={"name": "Too long", "group_name": "Training",
                                                                 "description": "\n".join(["x" * 9] * 51)})
    assert "Offering name (1–80) and group (1–60) are required." in html.unescape(too_long.text)  # 509 chars: still refused
