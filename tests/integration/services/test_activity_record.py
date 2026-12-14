"""SMA-69: the structured activity record - stage events derived from the timeline / enquiry history (old lead stages
mapped, close reasons categorized, incremental and idempotent) and activity events read from the notes (AI with a
rules fallback; every note read once, again when it changes)."""

from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sales0.db.models import ActivityEvent, NoteReading, StageEvent, StatusHistory, TimelineEvent
from sales0.llm.client import LLMResponse
from sales0.services import activity
from sales0.services.activity import notes
from sales0.services.activity.reasons import categorize
from sales0.services.crm import followup_log, leads, prospects
from sales0.services.crm.actor import Actor


def _events(db: Session) -> list[tuple[str, str | None, str, str | None]]:
    return [(e.entity, e.from_stage, e.to_stage, e.reason_category) for e in db.scalars(select(StageEvent).order_by(StageEvent.id))]


def test_stage_events_from_the_timeline_and_history(db: Session) -> None:
    sai = Actor("Sai", None)
    a = prospects.create_manual(db, name="Alpha Co")
    prospects.move_stage(db, a.id, "contacted", actor=sai)
    prospects.move_stage(db, a.id, "follow_up", actor=sai)
    prospects.move_stage(db, a.id, "contacted", actor=sai)  # backwards: a manual override
    b = prospects.create_manual(db, name="Beta Co")
    prospects.close(db, b.id, "Not interested, they have an in-house team", actor=sai)
    # a lead with a retired stage name in its history
    c = prospects.create_manual(db, name="Gamma Co")
    prospects.move_stage(db, c.id, "contacted", actor=sai)
    prospects.record_response(db, c.id, actor=sai)
    ld = leads.convert(db, c.id, actor=sai)
    db.add(TimelineEvent(subject_type="lead", subject_id=ld.id, kind="lead_stage", data={"from": "qualified", "to": "meeting_scheduled"},
                         actor="sheet"))
    leads.move_stage(db, ld.id, "won", actor=sai)
    db.add(StatusHistory(entity_type="enquiry", entity_id=999, field="review_status", from_value="pending_review",
                         to_value="discarded", note="Job post, hiring a trainer"))
    db.flush()

    activity.sync(db)
    got = _events(db)
    assert ("prospect", "new", "contacted", None) in got
    assert ("prospect", "follow_up", "contacted", None) in got
    assert ("prospect", None, "closed", "rejected_by_them") in got
    assert ("lead", None, "qualified", None) in got
    assert ("lead", "qualified", "engaged", None) in got  # meeting_scheduled -> engaged
    assert ("customer", None, "customer", None) in got
    assert ("enquiry", "pending_review", "discarded", "not_relevant") in got
    back = db.scalar(select(StageEvent).where(StageEvent.from_stage == "follow_up"))
    assert back.manual_override and back.trigger == "person" and back.actor == "Sai"
    assert db.scalar(select(StageEvent).where(StageEvent.to_stage == "engaged")).trigger == "sheet"
    closed = db.scalar(select(StageEvent).where(StageEvent.to_stage == "closed"))
    assert closed.company_id is not None and closed.reason_text.startswith("Not interested")
    # incremental and idempotent
    n = len(got)
    assert activity.sync(db) == 0
    prospects.reopen(db, b.id, actor=sai)
    assert activity.sync(db) == 1 and len(_events(db)) == n + 1


def test_close_reasons_are_categorized() -> None:
    assert categorize("no_response") == "no_response"
    assert categorize("Went with a competitor") == "competitor"
    assert categorize("Budget not available this year") == "budget"
    assert categorize("revisit next quarter") == "timing"
    assert categorize("duplicate of an existing company") == "duplicate"
    assert categorize("not a fit for us") == "rejected_by_us"
    assert categorize("job post, not a training need") == "not_relevant"
    assert categorize("") == "other" and categorize("something else") == "other"


class _FakeReader:
    def __init__(self) -> None:
        self.calls = 0

    def structured(self, req: Any) -> LLMResponse:
        self.calls += 1
        text = req.messages[0]["content"]
        out = []
        for i in range(text.count("<note id=")):
            chunk = text.split(f'<note id="{i}"', 1)[1].split("</note>", 1)[0].lower()
            events = []
            if "pricing" in chunk:
                events.append({"channel": "call", "direction": "inbound", "event_type": "pricing_asked", "contact": "Priya",
                               "date": "", "confidence": 0.9})
            if "maybe" in chunk:
                events.append({"channel": "email", "direction": "inbound", "event_type": "interest", "contact": "", "date": "",
                               "confidence": 0.3})
            out.append({"id": i, "events": events})
        return LLMResponse(tool_input={"notes": out}, text=None, model="fake", input_tokens=10, output_tokens=10,
                           cost_usd_micros=5, latency_ms=1, request_id=None, stop_reason="tool_use")


def test_every_note_is_read_once_by_the_ai_or_the_rules(db: Session) -> None:
    p = prospects.create_manual(db, name="Delta Co")
    n1 = followup_log.add_note(db, None, p.id, "Called Priya, she asked for pricing for 40 people", how="call",
                               happened_on=date(2026, 11, 20))
    followup_log.add_note(db, None, p.id, "Maybe interested next year", how="email", happened_on=date(2026, 11, 21))
    db.flush()
    llm = _FakeReader()
    res = notes.read_pending(db, llm=llm)
    assert res.read >= 2 and res.by_ai >= 2 and llm.calls == 1
    pricing = db.scalar(select(ActivityEvent).where(ActivityEvent.event_type == "pricing_asked"))
    assert (pricing.source, pricing.source_id, pricing.read_by, pricing.contact_name) == ("follow_up_note", n1.id, "ai", "Priya")
    assert pricing.happened_on == date(2026, 11, 20) and pricing.company_id is not None
    low = db.scalar(select(ActivityEvent).where(ActivityEvent.event_type == "interest"))
    assert low.confidence < 0.6  # kept, but out of the headline counts
    # read once: nothing pending, no second AI call
    assert notes.read_pending(db, llm=llm).read == 0 and llm.calls == 1
    read, total = notes.coverage(db)
    assert read == total
    # an edited note is read again (by the rules when the AI is off)
    db.get(type(n1), n1.id).raw_text = "Sent the proposal by email"
    db.flush()
    res = notes.read_pending(db, llm=None)
    assert res.read == 1 and res.by_rules == 1
    kinds = {e.event_type for e in db.scalars(select(ActivityEvent).where(ActivityEvent.source_id == n1.id,
                                                                            ActivityEvent.source == "follow_up_note"))}
    assert kinds == {"proposal_sent"}
    assert db.scalar(select(NoteReading.read_by).where(NoteReading.source_id == n1.id, NoteReading.source == "follow_up_note")) == "rules"


def test_the_rules_reader() -> None:
    def kinds(text: str, how: str | None = None) -> set[str]:
        return {e["event_type"] for e in notes.read_by_rules(notes.Note("x", 1, text, date(2026, 11, 1), how=how))}

    assert kinds("Sent a LinkedIn connect request") == {"first_outreach"}
    assert kinds("No response after two emails") == {"no_response"}
    assert "rejection" in kinds("Not interested, they have a vendor") and "interest" not in kinds("Not interested")
    assert {"pricing_asked", "meeting_held"} <= kinds("Had a call with Ravi, he asked for the quote")
    assert notes.read_by_rules(notes.Note("x", 1, "pinged on whatsapp", date(2026, 11, 1)))[0]["channel"] == "whatsapp"


def test_a_reply_is_counted_only_when_the_contact_actually_replied() -> None:
    """SMA-223: the word alone is not a reply - reminders, checks and "not responded" never count; unclear notes wait."""

    def reply(text: str) -> float | None:
        got = [e for e in notes.read_by_rules(notes.Note("x", 1, text, date(2026, 11, 1))) if e["event_type"] == "reply"]
        return got[0]["confidence"] if got else None

    assert reply("Not responded yet") is None
    assert reply("Check if they responded to the deck") is None
    assert reply("Remind Ravi to see whether Priya replied") is None
    assert reply("Waiting until they get back to us") is None
    assert reply("They haven't responded") is None
    assert reply("No response, she hasn't replied") is None
    assert reply("Priya replied, wants a call next week") >= 0.6
    assert 0.3 <= reply("Has anyone responded?") < 0.6  # unclear: a person confirms
    assert 0.3 <= reply("Not sure - they may have responded on WhatsApp") < 0.6 or reply("Not sure - they may have responded on WhatsApp") is None


def test_wrong_replies_are_rechecked_and_unclear_ones_wait_for_a_person(db: Session) -> None:
    p = prospects.create_manual(db, name="Epsilon Co")
    n1 = followup_log.add_note(db, None, p.id, "Follow up and check if they responded", how="email", happened_on=date(2026, 11, 20))
    n2 = followup_log.add_note(db, None, p.id, "Has Priya responded to the mail?", how="email", happened_on=date(2026, 11, 21))
    db.flush()
    # what the old rules stored: both counted as replies
    for n in (n1, n2):
        notes.read_pending(db, llm=None)
        db.execute(ActivityEvent.__table__.delete().where(ActivityEvent.source_id == n.id, ActivityEvent.source == "follow_up_note"))
        db.add(ActivityEvent(source="follow_up_note", source_id=n.id, event_type="reply", direction="inbound", channel="email",
                             happened_on=date(2026, 11, 20), confidence=0.65, read_by="rules", prospect_id=p.id))
    db.flush()
    assert notes.recheck_replies(db) == 2 and notes.recheck_replies(db) == 0  # once
    notes.read_pending(db, llm=None)
    replies = {e.source_id: e for e in db.scalars(select(ActivityEvent).where(ActivityEvent.event_type == "reply"))}
    assert n1.id not in replies  # a reminder is not a reply
    assert replies[n2.id].confidence < 0.6  # unclear: kept out of the counts
    assert [e.id for e in notes.unsure_replies(db)] == [replies[n2.id].id]
    # a person confirms; reading the same note again keeps their answer
    notes.decide_reply(db, replies[n2.id].id, replied=True)
    db.execute(NoteReading.__table__.update().where(NoteReading.source_id == n2.id).values(read_by="rules", error="x"))
    notes.read_pending(db, llm=None, retry_rules=True)
    ev = db.scalar(select(ActivityEvent).where(ActivityEvent.event_type == "reply", ActivityEvent.source_id == n2.id))
    assert ev.confidence == 1.0 and ev.read_by == "person" and notes.unsure_replies(db) == []
