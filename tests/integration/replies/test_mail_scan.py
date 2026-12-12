"""SMA-214: reading connected Gmail for mail about our companies.

Mail to or from one of our people counts straight away; mail from the company's own domain (not a known person), or a
message the AI could not check, waits for a person; auto-replies, bounces and unrelated mail are never kept; emails
sent from sales0 are counted from their own record, not twice; the scan only reads new mail on its next run."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from sales0.db.models import Company, MailTouch, Prospect
from sales0.integrations.gmail.threads import ThreadMessage
from sales0.llm import LLMTransientError
from sales0.services.activity import mail_scan, touches
from sales0.services.crm import _keys, contacts, prospects
from tests.integration.replies.conftest import Team, sent_message
from tests.support.fake_llm import FakeLLMClient

NOW = datetime.now(UTC)


def _responder(req):  # type: ignore[no-untyped-def]
    if "priya@" in req.messages[0]["content"]:
        raise LLMTransientError("AI down")
    return {"kind": "human", "intent": "interested", "reason": "a person wrote back"}


def _company(db: Session) -> tuple[int, int, int, int]:
    p = prospects.create_manual(db, name="Northwind Learning", company="Northwind Learning")
    cid = db.get(Prospect, p.id).company_id
    db.get(Company, cid).domain_key = _keys.domain_key("https://northwind.example")
    arjun, _ = contacts.upsert_row(db, full_name="Arjun Mehta", email="arjun@northwind.example", company_id=cid)
    priya, _ = contacts.upsert_row(db, full_name="Priya Shah", email="priya@northwind.example", company_id=cid)
    db.commit()
    return p.id, cid, arjun.id, priya.id


def _msg(tid: str, mid: str, frm: str, to: str, *, subject: str = "Workshop", hours: int = 2, **kw) -> ThreadMessage:  # type: ignore[no-untyped-def]
    return ThreadMessage(id=mid, thread_id=tid, from_addr=frm, from_name="", to_addrs=(to,), cc_addrs=(), subject=subject,
                         date=NOW - timedelta(hours=hours), snippet="...", labels=("INBOX",), **kw)


def test_scan_keeps_only_mail_about_our_companies(db: Session, team: Team) -> None:
    pid, cid, arjun, _priya = _company(db)
    box = team.gmail[team.ann.id]
    me = team.ann.email
    box.threads["t1"] = [_msg("t1", "m1", me, "arjun@northwind.example", hours=5),
                         _msg("t1", "m2", "arjun@northwind.example", me, subject="Re: Workshop", hours=4)]
    box.threads["t2"] = [_msg("t2", "m3", "billing@northwind.example", me, subject="Invoice question")]
    box.threads["t3"] = [_msg("t3", "m4", "arjun@northwind.example", me, subject="Automatic reply: away this week")]
    box.threads["t4"] = [_msg("t4", "m5", "someone@unrelated.example", me)]
    box.threads["t5"] = [_msg("t5", "m6", "priya@northwind.example", me, subject="Quick question")]
    box.threads["t6"] = [_msg("t6", "m7", "mailer-daemon@northwind.example", me, subject="Undeliverable", content_type="multipart/report")]
    sent = sent_message(db, team, team.ann, to="arjun@northwind.example", sent_at=NOW - timedelta(hours=3))  # sent from sales0

    r = mail_scan.scan_member(team.ann.id, llm=FakeLLMClient(responder=_responder), now=NOW)
    assert r.status == "ok" and r.counted == 2 and r.pending == 2 and r.ignored == 2
    rows = {m.gmail_message_id: m for m in db.scalars(select(MailTouch))}
    assert set(rows) == {"m1", "m2", "m3", "m6"}  # not the auto-reply, the bounce, the unrelated mail or the sales0 email
    assert sent.gmail_message_id not in rows
    assert (rows["m1"].direction, rows["m1"].status, rows["m1"].contact_id, rows["m1"].prospect_id) == ("outbound", "counted", arjun, pid)
    assert (rows["m2"].direction, rows["m2"].status) == ("inbound", "counted")
    assert rows["m3"].status == "pending" and "domain" in rows["m3"].reason and rows["m3"].company_id == cid
    assert rows["m6"].status == "pending" and "auto-reply" in rows["m6"].reason

    sources = {t.source for t in touches.contacts(db)} | {t.source for t in touches.responses(db)}
    assert {"Email (Gmail)", "Email reply (Gmail)"} <= sources
    assert len([t for t in touches.responses(db) if t.source == "Email reply (Gmail)"]) == 1  # pending ones do not count yet

    mail_scan.decide(db, rows["m3"].id, count=True, by="sai@team.example")
    mail_scan.decide(db, rows["m6"].id, count=False, by="sai@team.example")
    db.commit()
    assert len([t for t in touches.responses(db) if t.source == "Email reply (Gmail)"]) == 2
    assert mail_scan.pending_count(db) == 0

    again = mail_scan.scan_member(team.ann.id, llm=FakeLLMClient(responder=_responder), now=NOW + timedelta(minutes=10))
    assert again.counted == again.pending == 0  # already read: nothing kept twice


def test_member_without_gmail_is_skipped(db: Session, team: Team) -> None:
    from sales0.services.team import connections

    from sales0.integrations.gmail.errors import GmailAuthError

    connections.record_failure(team.bob.id, GmailAuthError("x"))
    assert mail_scan.scan_member(team.bob.id, now=NOW).status == "skipped"
