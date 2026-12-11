"""SMA-192: expand a LinkedIn short link (``lnkd.in/...``) to the full post link it opens.

LinkedIn answers a short link with a redirect, or with its "you are leaving LinkedIn" page that names the target. We
follow at most a few hops without downloading more than a small page, and only keep a result that is a LinkedIn post
link. On any failure (no network, a timeout, an unexpected page) the short link itself is kept: it still opens the post.
"""

from __future__ import annotations

import html
import re
from urllib.parse import urljoin

from sales0.logging import get_logger
from sales0.scraper.urls import is_short_link, link_kind_of

log = get_logger("sales0.short_links")

MAX_HOPS = 4
TIMEOUT_S = 5.0
MAX_BODY = 200_000
_HREF = re.compile(r"""https?://(?:www\.)?linkedin\.com/(?:posts/|feed/update/)[^"'<>\s]+""", re.IGNORECASE)


def _fetch(url: str) -> tuple[int, str | None, str]:
    """(status, Location header, a bounded piece of the body). Seam: tests replace it."""
    import httpx

    with httpx.Client(timeout=TIMEOUT_S, follow_redirects=False, headers={"User-Agent": "Mozilla/5.0 (sales0 link check)"}) as c:
        with c.stream("GET", url) as r:
            body = b""
            for chunk in r.iter_bytes():
                body += chunk
                if len(body) >= MAX_BODY:
                    break
            return r.status_code, r.headers.get("location"), body.decode("utf-8", "replace")


def expand(url: str) -> str | None:
    """The full LinkedIn post link behind a short link, or None when it cannot be worked out."""
    if not is_short_link(url):
        return None
    current = url
    try:
        for _ in range(MAX_HOPS):
            status, location, body = _fetch(current)
            if 300 <= status < 400 and location:
                current = urljoin(current, location)
                if link_kind_of(current) == "post" and not is_short_link(current):
                    return current.split("?", 1)[0]
                continue
            m = _HREF.search(html.unescape(body or ""))
            return m.group(0).split("?", 1)[0] if m else None
    except Exception:  # noqa: BLE001 - a link we cannot expand is kept as typed
        log.info("short_link_not_expanded", exc_info=True)
    return None


def normalise(url: str | None) -> str | None:
    """A short link expanded to the full post link when possible; any other link unchanged."""
    if url and is_short_link(url):
        return expand(url) or url
    return url


__all__ = ["expand", "is_short_link", "normalise"]
