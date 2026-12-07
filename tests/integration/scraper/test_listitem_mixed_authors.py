"""SMA-164: the role=listitem results tier on a page mixing person, company, group and co-authored posts.

The fixture keeps the STRUCTURE of 12 real result cards from a live search (run 14, Dec 2026) with every name,
headline, link, key and post body made fictional. Run 14 warned "couldn't read headline" on 6 of 8 keywords because
company and group posts were counted as missing a headline they never have, and a co-authored post's "with" line was
read as the headline. Real headless Chromium, no network.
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

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "linkedin_samples" / "search_results_listitem_mixed.html"
BASE = "https://www.linkedin.com"
SEARCH_URL = f"{BASE}/search/results/content/?keywords=development%20partner"

# author -> (headline, posted_relative); None = LinkedIn shows none on the card.
EXPECTED: dict[str, tuple[str | None, str]] = {
    "Fictional Person A": ("Fictional line 1", "20m"),
    "Fictional Person B": (None, "22m"),  # group post: the group's name sits ABOVE the author, no headline
    "Fictional Company A": (None, "22m"),  # company page: name and time only
    "Fictional Person C": ("Fictional line 5", "54m"),
    "Fictional Person D": ("Fictional line 6", "55m"),  # a "Visit my website" link follows the headline
    "Fictional Person E": ("Fictional line 7", "57m"),
    "Fictional Person F": (None, "5d"),  # headline "--", then "with <co-author> • 5d • Edited •"
    "Fictional Company B": (None, "2d"),
    "Fictional Company C": (None, "4h"),
    "Fictional Company D": (None, "24m"),
    "Fictional Person G": ("Fictional line 12", "24m"),
    "Fictional Person H": ("Fictional line 13", "27m"),
}


@pytest.fixture(scope="module")
def parsed() -> Iterator[ParsedCards]:
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True, args=["--host-resolver-rules=MAP * ~NOTFOUND"])
        try:
            page = b.new_page()
            page.set_content(FIXTURE.read_text(encoding="utf-8"))
            yield parse_cards(extract_raw_cards(page), BASE, date(2026, 12, 3), search_url=SEARCH_URL)
        finally:
            b.close()


def test_every_card_is_a_post_with_the_right_author_headline_and_time(parsed: ParsedCards) -> None:
    assert parsed.strategy == "listitem"
    assert parsed.parse_errors == 0
    got = {p.author_name: (p.author_headline, p.posted_relative) for p in parsed.posts}
    assert got == EXPECTED


def test_only_person_posts_without_a_headline_count_as_misses(parsed: ParsedCards) -> None:
    # Only Person F (a person, headline "--") counts. Person B's group post links to the group (a profile link miss)
    # and the four company posts have no headline by design.
    assert parsed.field_misses.get("author_headline") == 1
    assert parsed.field_misses.get("author_profile_url") == 1
    assert "posted_relative" not in parsed.field_misses


def test_the_page_no_longer_ends_with_a_layout_warning(parsed: ParsedCards) -> None:
    class Result:  # the fields keyword_outcome reads
        posts = parsed.posts
        parse_errors = parsed.parse_errors
        field_misses = parsed.field_misses
        drift_warning = False
        cards_found = parsed.cards_found

    status, message = keyword_outcome(Result())  # type: ignore[arg-type]
    assert status == "done", message
