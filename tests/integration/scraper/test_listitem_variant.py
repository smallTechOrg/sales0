"""Phase 1.3: the marker-free LinkedIn results variant (no data-view-name anywhere).

Synthetic, sanitised markup with the structure of the live variant: role=listitem cards holding a
hidden "Feed post" heading, a profile link, a time, an expandable text box and an
"Open control menu for post by <Name>" button. Real headless Chromium, no network.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date

import pytest
from playwright.sync_api import Browser, sync_playwright

from sales0.scraper.parsing import drift_detected, parse_cards
from sales0.scraper.search import count_cards, extract_raw_cards

pytestmark = pytest.mark.browser

BASE = "https://www.linkedin.com"


def _card(key: str, slug: str, name: str, headline: str, rel: str, text: str, more: bool = False) -> str:
    more_btn = (
        '<button type="button" data-testid="expandable-text-button"><span>…</span><span>more</span></button>' if more else ""
    )
    return f"""
<div role="listitem" componentkey="update-card-focus{key}">
 <div data-display-contents="true"><div componentkey="{key}">
  <h2><span>Feed post</span><span aria-hidden="true"></span></h2>
  <div><a href="https://www.linkedin.com/in/{slug}/?miniProfileUrn=x" tabindex="0"><figure><img alt="View {name}’s profile"></figure></a></div>
  <div><div>
    <a href="https://www.linkedin.com/in/{slug}/"><div aria-label="{name} 3rd+"></div></a>
    <p><span>{headline}</span></p>
    <p><span>{rel}</span></p>
    <button type="button" aria-label="Follow {name}"><span>Follow</span></button>
  </div></div>
  <button type="button" aria-label="Open control menu for post by {name}"><span></span></button>
 </div>
 <p><span tabindex="-1" data-testid="expandable-text-box">{text}{more_btn}</span></p>
 <div><button type="button" aria-label="Comment"></button></div>
 </div>
</div>"""


PAGE = (
    '<html><body><main><div data-sdui-screen="com.linkedin.sdui.flagshipnav.search.SearchResultsContent">'
    + _card("kA1", "jane-doe-1", "Jane Doe", "Head of L&D at Acme", "24m", "We are looking for an AI training partner for 200 staff in Pune.")
    + _card("kB2", "sam-roe-2", "Sam Roe", "Recruiter | Staffing", "3h", "Hiring freelance trainers for an agentic AI cohort.", more=True)
    + _card("kC3", "lee-poe-3", "Lee Poe", "Founder", "2d", "Thoughts on agentic AI.")
    + "</div></main></body></html>"
)


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True, args=["--host-resolver-rules=MAP * ~NOTFOUND"])
        try:
            yield b
        finally:
            b.close()


def test_listitem_variant_parses_every_post(browser: Browser) -> None:
    page = browser.new_page()
    page.set_content(PAGE)
    assert count_cards(page) == 3
    raws = extract_raw_cards(page)
    assert [r["strategy"] for r in raws] == ["listitem"] * 3
    parsed = parse_cards(raws, BASE, date(2026, 10, 28))
    assert parsed.strategy == "listitem"
    assert len(parsed.posts) == 3 and parsed.parse_errors == 0
    assert not drift_detected(len(parsed.posts), parsed.cards_found, no_results=False)
    first, second, _third = parsed.posts
    assert first.author_name == "Jane Doe"
    assert first.author_headline == "Head of L&D at Acme"
    assert first.text.startswith("We are looking for an AI training partner")
    assert "in/jane-doe-1" in (first.author_profile_url or "")
    assert second.text == "Hiring freelance trainers for an agentic AI cohort."  # "…more" stripped
    assert len({p.source_ref for p in parsed.posts}) == 3


def test_listitem_tier_used_when_sdui_markers_yield_no_text(browser: Browser) -> None:
    # data-view-name cards present but empty, real content in listitems: the text-bearing tier wins.
    html = PAGE.replace("<main>", '<main><div data-view-name="feed-full-update"></div>')
    page = browser.new_page()
    page.set_content(html)
    raws = extract_raw_cards(page)
    assert raws and all(r["strategy"] == "listitem" for r in raws)
    assert sum(1 for r in raws if r["text"]) == 3


def _bare_card(key: str, href: str, name: str, before: str, after: str, rel: str, text: str) -> str:
    """The SMA-164 shapes (from run 14's page samples, sanitised): company and group posts show no headline; a
    co-authored post shows "with <co-author>" after the author; a group post shows the group's name above the author."""
    return f"""
<div role="listitem" componentkey="update-card-focus{key}">
 <h2><span>Feed post</span></h2>
 <div>{before}<p><a href="{href}"><span>{name}</span></a></p>{after}<p><span>{rel}</span></p></div>
 <button type="button" aria-label="Open control menu for post by {name}"><span></span></button>
 <p><span tabindex="-1" data-testid="expandable-text-box">{text}</span></p>
</div>"""


SMA164_PAGE = (
    "<html><body><main>"
    + _bare_card("kD4", "https://www.linkedin.com/company/acme-eng/", "Acme Engineering", "", "", "22m •", "We are hiring.")
    + _bare_card("kE5", "https://www.linkedin.com/in/ann-lee/", "Ann Lee", "<p><span>Jobs in Pune (group)</span></p>",
                 "<p><span>• 3rd+</span></p>", "22m •", "Looking for a dev partner.")
    + _bare_card("kF6", "https://www.linkedin.com/in/raj-k/", "Raj K", "",
                 "<p><span>• 3rd+</span></p><p><span>--</span></p><p><span>with</span></p><p><span>Ravi V</span></p>",
                 "• 5d • Edited •", "Need an AI agent developer.")
    + _bare_card("kG7", "https://www.linkedin.com/in/mo-s/", "Mo S", "",
                 "<p><span>• 3rd+</span></p><p><span>CTO | Builder</span></p>", "54m • Edited •", "Extend our team.")
    + "</main></body></html>"
)


def test_listitem_headline_only_from_the_line_after_the_author(browser: Browser) -> None:
    page = browser.new_page()
    page.set_content(SMA164_PAGE)
    raws = extract_raw_cards(page)
    assert [r["strategy"] for r in raws] == ["listitem"] * 4
    parsed = parse_cards(raws, BASE, date(2026, 12, 3))
    company, group, coauthored, person = parsed.posts
    assert company.author_headline is None
    assert group.author_name == "Ann Lee" and group.author_headline is None  # not the group's name
    assert coauthored.author_headline is None  # not "with" or the co-author
    assert person.author_headline == "CTO | Builder"
    # Only the two person posts without a headline count; the company post is not a miss.
    assert parsed.field_misses.get("author_headline") == 2
