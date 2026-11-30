"""SMA-69: the Digest opens with what worked, what didn't, what changed and the bottlenecks. Every insight shows its cited
numbers and a sample-size label, and the reading is kept apart from the numbers. There is no recommendation below the
minimum sample, and an AI reading that cites a number not in the observed lines is dropped."""

from __future__ import annotations

from datetime import timedelta
from html import unescape
from typing import Any

from fastapi.testclient import TestClient

from sales0.clock import utcnow
from sales0.db.engine import session_scope
from sales0.db.models import Prospect, StageEvent
from sales0.llm.client import LLMResponse
from sales0.services import digest
from sales0.services.activity import digest_section, insights
from sales0.services.crm import prospects
from sales0.services.crm.actor import Actor


class _Reader:
    def __init__(self, readings: dict[str, str]) -> None:
        self.readings = readings

    def structured(self, req: Any) -> LLMResponse:
        return LLMResponse(tool_input={"readings": [{"key": k, "reading": v} for k, v in self.readings.items()]}, text=None,
                           model="fake", input_tokens=1, output_tokens=1, cost_usd_micros=1, latency_ms=1, request_id=None,
                           stop_reason="tool_use")


def _stuck(n: int) -> None:
    with session_scope() as db:
        for i in range(n):
            p = prospects.create_manual(db, name=f"Quiet Co {i}")
            prospects.move_stage(db, p.id, "contacted", actor=Actor("Sai", None))
        db.flush()
        from sales0.services import activity

        activity.sync(db)
        old = utcnow() - timedelta(days=20)
        for ev in db.query(StageEvent):
            ev.occurred_at = old
        for p in db.query(Prospect):
            p.contacted_at = old


def test_every_insight_has_numbers_a_sample_label_and_a_separate_reading(client: TestClient) -> None:
    _stuck(3)
    with session_scope() as db:
        items = insights.build(db, end=utcnow(), llm=None)
    stuck = next(i for i in items if i.key == "bottleneck_stuck")
    assert stuck.tag == "Bottleneck" and "3 contacted companies" in stuck.headline
    assert stuck.observed and stuck.sample == "Too few to judge, n=3"
    assert stuck.reading.startswith("No recommendation") and stuck.reading_by == "rules"
    for i in items:
        assert i.sample and i.observed and i.reading


def test_ai_readings_only_where_the_sample_allows_and_only_with_cited_numbers(client: TestClient) -> None:
    big = insights.Insight("a", "Worked", "Profiles worked", ["52 enquiries, 25 qualified (48%)."], 52, "rules text")
    made_up = insights.Insight("b", "Didn't work", "ERP terms", ["31 enquiries, 4 qualified (13%)."], 31, "rules text")
    small = insights.Insight("c", "Bottleneck", "Stuck", ["3 of 9 stuck."], 9, "No recommendation: n=9 is below 20. Watching.")
    with session_scope() as db:
        insights._ai_readings(db, _Reader({"a": "Profiles match better; 25 of 52 qualified.", "b": "Cut it: only 2% convert.",
                                           "c": "Call all 9 today."}), [big, made_up, small])
    assert big.reading_by == "ai" and "25 of 52" in big.reading
    assert made_up.reading_by == "rules"  # "2%" is not in its observed numbers
    assert small.reading_by == "rules" and small.reading.startswith("No recommendation")
    assert big.sample.startswith("Moderate sample") and made_up.sample.startswith("Small sample")


def test_the_digest_page_shows_the_insights(client: TestClient) -> None:
    digest_section.register()
    _stuck(2)
    with session_scope() as db:
        view = digest.generate_digest(db, with_summary=False)
        sec = next(s for s in view.sections if s.key == "insights")
        assert sec.title == "What worked, what didn't" and view.sections[0].key == "insights"
        assert any("Too few to judge" in digest.item_text(i) for i in sec.items)
    page = unescape(client.get("/digest").text)
    assert 'id="digest-section-insights"' in page and 'class="dg-insight"' in page
    assert "Observed" in page and "Reading" in page and "Too few to judge, n=2" in page
