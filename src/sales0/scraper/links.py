"""Pure permalink helpers, importable without Playwright (the hosted image has none; the scraper0 driver uses them)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from sales0.scraper.types import ScrapedPost
from sales0.scraper.urls import link_kind_of, urn_from_href


def apply_links(
    posts: Sequence[ScrapedPost], links: dict[str, str]
) -> list[ScrapedPost]:
    """Pure: upgrade posts that got a permalink (url, post link kind, and the URN as source_ref when
    the link carries one). A post whose new ref repeats an earlier one is dropped."""
    out: list[ScrapedPost] = []
    seen: set[str] = set()
    for post in posts:
        url = links.get(post.source_ref)
        if url:
            ref = urn_from_href(url) or post.source_ref
            post = replace(
                post, source_ref=ref, url=url, link_kind=link_kind_of(url) or "post"
            )
        if post.source_ref in seen:
            continue
        seen.add(post.source_ref)
        out.append(post)
    return out
