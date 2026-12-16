"""Run 19 (Dec 2026): LinkedIn moved the headline AFTER the time on person cards ("name · Follow · 2h · headline").

The SMA-164 rule stopped looking for a headline at the time line, so every person post lost its headline and whole
keywords ended with "couldn't read headline on N". The fixture keeps the STRUCTURE of 3 real result cards from that
run (two company pages and one person); every name, headline, link, key and post body is fictional.
Real headless Chromium, no network.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from sales0.scraper.parsing import ParsedCards, parse_cards
from sales0.scraper.search import extract_raw_cards
from sales0.services.runs import keyword_outcome

pytestmark = pytest.mark.browser

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "linkedin_samples" / "search_results_listitem_time_first.html"
BASE = "https://www.linkedin.com"

# author -> (headline, posted_relative); None = a company page shows none.
EXPECTED: dict[str, tuple[str | None, str]] = {
    "Fictional Company A": (None, "44m"),
    "Fictional Company B": (None, "2h"),
    "Fictional Person A": ("Fictional line 1", "2h"),  # the headline comes AFTER the time
}


@pytest.fixture(scope="module")
def parsed() -> Iterator[ParsedCards]:
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True, args=["--host-resolver-rules=MAP * ~NOTFOUND"])
        try:
            page = b.new_page()
            page.set_content(FIXTURE.read_text(encoding="utf-8"))
            yield parse_cards(extract_raw_cards(page), BASE, date(2026, 12, 16),
                              search_url=f"{BASE}/search/results/content/?keywords=fractional%20cto")  # fmt: skip
        finally:
            b.close()


def test_a_headline_after_the_time_is_read(parsed: ParsedCards) -> None:
    assert parsed.strategy == "listitem" and parsed.parse_errors == 0
    assert {p.author_name: (p.author_headline, p.posted_relative) for p in parsed.posts} == EXPECTED


def test_no_misses_and_no_layout_warning(parsed: ParsedCards) -> None:
    assert parsed.field_misses == {}

    class Result:  # the fields keyword_outcome reads
        posts = parsed.posts
        parse_errors = parsed.parse_errors
        field_misses = parsed.field_misses
        drift_warning = False
        cards_found = parsed.cards_found

    status, message = keyword_outcome(Result())  # type: ignore[arg-type]
    assert status == "done", message
