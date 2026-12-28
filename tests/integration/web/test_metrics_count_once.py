"""SMA-209 / 210 / 211 / 214: every analytics view shows its dates; "Enquiries responded" is a primary metric and
"Enquiries contacted" a secondary one; prospect outreach is counted, in people, apart from the enquiries; and each
company (enquiries) or person (prospect outreach) counts once however many records show it."""

from __future__ import annotations

from datetime import timedelta
from html import unescape

from fastapi.testclient import TestClient

from sales0.clock import local_today, utcnow
from sales0.config import get_settings
from sales0.db.engine import session_scope
from sales0.db.models import OutreachMessage, OutreachReply, Prospect, TeamMember
from sales0.services.activity import outcomes, secondary
from sales0.services.crm import contacts, followup_log, prospects
from sales0.services.crm.actor import Actor


def _today():  # type: ignore[no-untyped-def]
    return local_today(get_settings().tz)


def _enquiry_prospect(db, name: str) -> int:  # type: ignore[no-untyped-def]
    pid = prospects.create_manual(db, name=name, company=name).id
    db.get(Prospect, pid).source = "enquiry"  # came in through an enquiry: the enquiry numbers
    return pid


def _reply(db, pid: int, kind: str) -> None:  # type: ignore[no-untyped-def]
    p = db.get(Prospect, pid)
    member = db.query(TeamMember).first()
    if member is None:
        member = TeamMember(name="Sai", email="sai@team.example", role="admin")
        db.add(member)
        db.flush()
    msg = OutreachMessage(member_id=member.id, connection_email="sai@team.example", prospect_id=pid, company_id=p.company_id, to_addrs="a@x.example", from_addr="me@team.example", subject="Hi",
                          body="Hello", state="sent", sent_at=utcnow() - timedelta(days=2))
    db.add(msg)
    db.flush()
    db.add(OutreachReply(message_id=msg.id, member_id=member.id, gmail_message_id=f"g{msg.id}{kind}", gmail_thread_id=f"t{msg.id}", from_addr="a@x.example", received_at=utcnow(),
                         kind=kind, snippet="Out of office" if kind == "auto_reply" else "Sounds good"))
    db.flush()


def test_enquiries_responded_and_contacted_count_each_company_once(client: TestClient) -> None:
    with session_scope() as db:
        a = _enquiry_prospect(db, "Asha Retail")
        followup_log.add_note(db, None, a, "Sent the deck on WhatsApp", how="whatsapp", happened_on=_today())
        followup_log.add_note(db, None, a, "Called again", how="call", happened_on=_today())  # same company: still one
        _reply(db, a, "human")
        b = _enquiry_prospect(db, "Bela Foods")
        followup_log.add_note(db, None, b, "Emailed them", how="email", happened_on=_today())
        _reply(db, b, "auto_reply")  # an auto-reply is not a response
        _reply(db, b, "bounce")
        c = _enquiry_prospect(db, "Old Co")  # contacted long ago: not "contacted" again this month
        followup_log.add_note(db, None, c, "First call", how="call", happened_on=_today() - timedelta(days=60))
        followup_log.add_note(db, None, c, "Another call", how="call", happened_on=_today())
    with session_scope() as db:
        o = outcomes.build(db)
        tiles = {t.key: t for t in o.tiles}
        assert "enquiries_contacted" not in tiles and tiles["enquiries_responded"].label == "Enquiries responded"
        assert tiles["enquiries_responded"].events == 1 and [f.company for f in o.drill("enquiries_responded")] == ["Asha Retail"]
        assert {f.company for f in o.facts if f.metric == "enquiries_contacted"} == {"Asha Retail", "Bela Foods"}
        assert tiles["outreach_started"].events == 0  # none of this is prospect outreach
        rows = {r.key: r for r in secondary.build(db).rows}
        assert rows["first_contact"].label == "Enquiries contacted" and rows["first_contact"].this_week in (0, 2)
        assert sum(rows["first_contact"].counts) == 2


def test_prospect_outreach_counts_people_once_apart_from_enquiries(client: TestClient) -> None:
    sai = Actor("Sai", None)
    with session_scope() as db:
        p = prospects.create_manual(db, name="Northwind Learning", company="Northwind Learning")  # a company we approached
        cid = db.get(Prospect, p.id).company_id
        arjun, _ = contacts.upsert_row(db, full_name="Arjun Mehta", email="arjun@northwind.example", company_id=cid)
        priya, _ = contacts.upsert_row(db, full_name="Priya Shah", email="priya@northwind.example", company_id=cid)
        prospects.move_stage(db, p.id, "contacted", actor=sai)
        followup_log.add_note(db, None, p.id, "Connected with Arjun", how="linkedin", contact_id=arjun.id, happened_on=_today())
        followup_log.add_note(db, None, p.id, "Messaged Arjun again", how="linkedin", contact_id=arjun.id, happened_on=_today())
        followup_log.add_note(db, None, p.id, "Emailed Priya", how="email", contact_id=priya.id, happened_on=_today())
    with session_scope() as db:
        o = outcomes.build(db)
        tiles = {t.key: t for t in o.tiles}
        started = tiles["outreach_started"]
        people = {f.person for f in o.drill("outreach_started")}
        assert {"Arjun Mehta", "Priya Shah"} <= people and started.events == len(people) and started.companies == 1
        assert started.unit == "people"
        n_people = started.events
        assert not [f for f in o.facts if f.metric in ("enquiries_contacted", "enquiries_responded")]  # not mixed in
    page = unescape(client.get("/metrics/outcomes?period=4w").text)  # SMA-274: one company first contacted, and its people
    row = page.split('id="oc-row-outreach"', 1)[1].split("</tr>", 1)[0]
    assert ">1</a>\n" in row.split("</td>")[0] and f"company · {n_people} people" in row


def test_every_analytics_view_shows_its_dates(client: TestClient) -> None:
    today = _today()
    fmt = lambda d: f"{d.day} {d:%b %Y}"  # noqa: E731
    page = unescape(client.get("/metrics/outcomes").text)  # SMA-274: the latest complete Monday-to-Sunday week
    sunday = today - timedelta(days=today.weekday() + 1)
    assert f"Showing the week of {fmt(sunday - timedelta(days=6))} to {fmt(sunday)}" in page
    page = unescape(client.get("/metrics/outcomes?period=4w").text)
    assert f"Showing {fmt(today - timedelta(days=27))} to {fmt(today)}" in page  # last 4 weeks
    page = unescape(client.get("/metrics/outcomes?period=1w").text)  # it follows the period
    assert f"Showing {fmt(today - timedelta(days=6))} to {fmt(today)}" in page and 'id="oc-sec-range"' in page
    start, end = today - timedelta(days=9), today - timedelta(days=3)
    page = unescape(client.get(f"/metrics/outcomes?period=custom&start={start}&end={end}").text)
    assert f"Showing {fmt(start)} to {fmt(end)}" in page
    drill = unescape(client.get(f"/metrics/outcomes/drill/enquiries_added?period=custom&start={start}&end={end}").text)
    assert f"{fmt(start)} to {fmt(end)}" in drill
    an = unescape(client.get("/metrics/analytics?period=30").text)
    assert 'id="an-range"' in an and f"{fmt(today)}" in an
    assert "all time, up to" in unescape(client.get("/metrics/analytics?period=all").text) or 'id="an-range"' in an
    weekly = unescape(client.get("/metrics").text)
    assert 'id="metrics-range"' in weekly or "No data yet" in weekly


def test_emails_to_confirm_card_counts_or_ignores(client: TestClient) -> None:
    from sales0.db.models import MailTouch

    with session_scope() as db:
        pid = _enquiry_prospect(db, "Domain Co")
        cid = db.get(Prospect, pid).company_id
        member = TeamMember(name="Sai", email="sai@team.example", role="admin")
        db.add(member)
        db.flush()
        rows = [MailTouch(member_id=member.id, gmail_message_id=f"gm{i}", direction="inbound", address=f"x{i}@domain.example",
                          company_id=cid, prospect_id=pid, subject="Pricing?", happened_at=utcnow() - timedelta(hours=i + 1),
                          status="pending", reason="the company's email domain, not a known contact") for i in range(2)]
        db.add_all(rows)
        db.flush()
        a, b = rows[0].id, rows[1].id
    page = unescape(client.get("/metrics/outcomes").text)
    assert 'id="oc-mail-confirm"' in page and "x0@domain.example" in page and "Domain Co" in page
    assert client.get("/metrics/outcomes/drill/enquiries_responded").text.count("Domain Co") == 0  # not counted yet
    assert client.post(f"/metrics/mail/{a}/count", follow_redirects=False).status_code == 303
    assert client.post(f"/metrics/mail/{b}/ignore", follow_redirects=False).status_code == 303
    page = unescape(client.get("/metrics/outcomes").text)
    assert 'id="oc-mail-confirm"' not in page
    assert "Domain Co" in unescape(client.get("/metrics/outcomes/drill/enquiries_responded").text)
    with session_scope() as db:
        assert {m.status for m in db.query(MailTouch)} == {"counted", "dismissed"}


def test_replies_to_confirm_card(client: TestClient) -> None:
    """SMA-223: a note that may say the contact replied, but not clearly, waits for a person on Metrics."""
    from sales0.db.models import ActivityEvent

    with session_scope() as db:
        pid = _enquiry_prospect(db, "Unclear Co")
        cid = db.get(Prospect, pid).company_id
        note = followup_log.add_note(db, None, pid, "Has Priya responded to the proposal?", how="email", happened_on=_today())
        db.flush()
        ev = ActivityEvent(source="follow_up_note", source_id=note.id, company_id=cid, prospect_id=pid, event_type="reply",
                           direction="inbound", channel="email", happened_on=_today(), confidence=0.45, read_by="rules")
        db.add(ev)
        db.flush()
        eid = ev.id
    page = unescape(client.get("/metrics/outcomes").text)
    assert 'id="oc-reply-confirm"' in page and "Unclear Co" in page and "Has Priya responded to the proposal?" in page
    assert client.get("/metrics/outcomes/drill/enquiries_responded").text.count("Unclear Co") == 0  # not counted yet
    assert client.post(f"/metrics/reply/{eid}/yes", follow_redirects=False).status_code == 303
    assert 'id="oc-reply-confirm"' not in unescape(client.get("/metrics/outcomes").text)
    assert "Unclear Co" in client.get("/metrics/outcomes/drill/enquiries_responded").text
