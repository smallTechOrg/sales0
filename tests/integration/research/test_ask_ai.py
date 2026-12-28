"""SMA-280: Ask AI on the company page: one call over the whole history (notes in full, follow-up log, meetings),
the answer swapped into the card; failures say what happened and never break the page."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select

from sales0.db.engine import session_scope
from sales0.db.models import LlmCall, Prospect
from sales0.db.models.engage import FollowUpNote
from sales0.db.models.meetings import Meeting
from sales0.llm import LLMTransientError
from sales0.services.crm import notes as notes_service
from sales0.services.crm.actor import Actor
from sales0.services.research import ask as ask_service
from sales0.web.routes import company as company_routes
from tests.integration.research.conftest import HX, make_prospect
from tests.support.fake_llm import FakeLLMClient

LONG_NOTE = "Budget: 4 lakh approved by the CFO. " + "Context " * 400 + "The decision maker is Meera, the COO."


def _company() -> tuple[int, int]:
    pid = make_prospect(website=None, linkedin=None)
    with session_scope() as db:
        cid = db.get(Prospect, pid).company_id
        notes_service.add_note(db, pid, LONG_NOTE, actor=Actor("Ana"))
        db.add(FollowUpNote(prospect_id=pid, company_id=cid, raw_text="called", how="call", notes="They want the workshop in March.",
                            happened_on=date(2026, 12, 1), structured_by="fallback", actor="Ravi"))
        db.add(Meeting(company_id=cid, held_at=datetime(2026, 12, 10, 10, tzinfo=UTC), title="Discovery call", kind="video",
                       notes="Wants 40 seats.", transcript="Meera: we need hands-on labs.", actor="Ana"))
    return pid, cid


def _answer(req: Any) -> dict[str, Any]:
    assert req.tool_name == "record_answer"
    return {"answer": "Meera (COO) decides; budget is 4 lakh.", "sources": ["Note (Ana)", "Meeting 10 Dec 2026"]}


def test_ask_reads_the_whole_history_in_one_call(db_url: str) -> None:
    _, cid = _company()
    llm = FakeLLMClient(responder=_answer)
    with session_scope() as db:
        r = ask_service.ask(db, llm, cid, "  Who decides and what is the budget? ", asker="Ana")
        assert (r.status, r.answer, r.question) == ("done", "Meera (COO) decides; budget is 4 lakh.", "Who decides and what is the budget?")
        assert r.sources == ["Note (Ana)", "Meeting 10 Dec 2026"]
        assert len(llm.requests) == 1
        text = llm.requests[0].messages[0]["content"]
        # notes in full (the summary cuts them at 500 characters), the follow-up log, meetings with their transcript
        assert "The decision maker is Meera, the COO." in text and "They want the workshop in March." in text
        assert "Wants 40 seats." in text and "we need hands-on labs." in text and "Who decides and what is the budget?" in text
        row = db.scalar(select(LlmCall).order_by(LlmCall.id.desc()).limit(1))
        assert (row.feature, row.prompt_version, row.status) == ("summary", "ask-v1", "ok")


def test_ask_failure_is_a_message_not_an_error(db_url: str) -> None:
    _, cid = _company()
    with session_scope() as db:
        r = ask_service.ask(db, FakeLLMClient([LLMTransientError("down")]), cid, "Status?")
        assert r.status == "failed" and "unavailable" in (r.error or "")
        r2 = ask_service.ask(db, FakeLLMClient([{"sources": []}]), cid, "Status?")
        assert r2.status == "failed" and "usable" in (r2.error or "")


def test_company_page_ask_card_htmx_and_plain_post(db_url: str, web: TestClient) -> None:
    _, cid = _company()
    llm = FakeLLMClient(responder=_answer)
    web.app.dependency_overrides[company_routes.get_llm] = lambda: llm  # type: ignore[attr-defined]
    page = web.get(f"/companies/{cid}").text
    assert 'id="ask-ai-card"' in page and f'hx-post="/companies/{cid}/ask"' in page and 'id="ask-ai-answer"' not in page
    frag = web.post(f"/companies/{cid}/ask", data={"question": "Who decides?"}, headers=HX)
    assert frag.status_code == 200
    assert 'id="ask-ai-answer"' in frag.text and "Meera (COO) decides" in frag.text and "Based on: Note (Ana)" in frag.text
    assert "<html" not in frag.text.lower()
    full = web.post(f"/companies/{cid}/ask", data={"question": "Who decides?"})
    assert full.status_code == 200 and "Meera (COO) decides" in full.text and "<html" in full.text.lower()
    empty = web.post(f"/companies/{cid}/ask", data={"question": "  "}, headers=HX)
    assert empty.status_code == 200 and 'id="ask-ai-error"' in empty.text and "Type a question" in empty.text
    js = web.post(f"/companies/{cid}/ask", data={"question": "Who decides?"}, headers={"Accept": "application/json"})
    assert js.json()["data"]["answer"].startswith("Meera") and len(llm.requests) == 3
    missing = web.post("/companies/999999/ask", data={"question": "x"}, headers={"Accept": "application/json"})
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "company_not_found"
