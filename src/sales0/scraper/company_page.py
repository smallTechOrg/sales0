"""One LinkedIn company page (about + recent posts, as visible text), as scraper0's ``company_page_text`` returns it."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CompanyPageText:
    title: str
    url: str
    text: str


__all__ = ["CompanyPageText"]
