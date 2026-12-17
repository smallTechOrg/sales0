"""``layout_sample.missed_cards``: which raw cards the warning sample is made from (run 19: the end page showed none)."""

from __future__ import annotations

from typing import Any

from sales0.scraper.layout_sample import MAX_CARDS, missed_cards

PERSON = "https://www.linkedin.com/in/a/"
COMPANY = "https://www.linkedin.com/company/a/"


def raw(url: str | None = PERSON, headline: str | None = "Head of L&D", time: str | None = "2h",
        name: str | None = "Ann", html: str | None = "<div>card</div>") -> dict[str, Any]:  # fmt: skip
    card = {"outer_html": html} if html is not None else {}
    return {"author_name": name, "author_profile_url": url, "author_headline": headline,
            "posted_relative": time, "card": card}  # fmt: skip


def test_complete_cards_are_not_picked() -> None:
    assert missed_cards([raw(), raw()]) == []


def test_a_person_without_a_headline_is_picked_in_page_order_and_capped() -> None:
    rows = [raw(html=f"<div>{i}</div>", headline=None) for i in range(MAX_CARDS + 2)]
    assert missed_cards(rows) == [f"<div>{i}</div>" for i in range(MAX_CARDS)]


def test_company_and_group_cards_never_miss_a_headline() -> None:
    assert missed_cards([raw(url=COMPANY, headline=None)]) == []
    # a group post links the author to the group: that is a profile-link miss, still picked
    assert missed_cards([raw(url=None, headline=None)]) == ["<div>card</div>"]


def test_every_other_watched_field_picks_the_card() -> None:
    assert missed_cards([raw(time=None)]) == ["<div>card</div>"]
    assert missed_cards([raw(name=None)]) == ["<div>card</div>"]
    assert missed_cards([raw(url=COMPANY, time=None)]) == ["<div>card</div>"]


def test_a_card_without_kept_html_is_skipped() -> None:
    assert missed_cards([raw(headline=None, html=None), raw(headline=None, html="")]) == []
    assert missed_cards([{"author_headline": None, "author_profile_url": PERSON}]) == []
