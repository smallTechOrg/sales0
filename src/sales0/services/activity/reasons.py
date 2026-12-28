"""SMA-69: sort a typed close / discard reason into one category. Rules only (deterministic, free, instant); the
original text is always kept next to the category."""

from __future__ import annotations

import re

# first match wins: the specific categories before the broad ones
_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("duplicate", ("duplicate", "spam", "repeat", "already in", "already exists", "same company")),
    ("competitor", ("competitor", "chose another", "went with", "another vendor", "other vendor", "someone else")),
    ("budget", ("budget", "expensive", "too costly", "price too", "no funds", "funding", "can't afford", "cannot afford")),
    ("timing", ("timing", "next quarter", "next year", "later", "not now", "postpone", "on hold", "on_hold", "revisit")),
    # SMA-281: replied or showed interest earlier, then went quiet - apart from never replying
    ("dormant", ("dormant", "went quiet", "gone quiet", "went silent", "gone silent", "stopped responding", "stopped replying")),
    ("no_response", ("no response", "no_response", "no reply", "not respond", "didn't respond", "did not respond",
                     "unresponsive", "ghost", "no answer", "not reachable")),
    ("rejected_by_us", ("rejected by us", "not a fit", "not fit", "do not contact", "do_not_contact", "we declined",
                        "low value", "not worth")),
    ("rejected_by_them", ("not interested", "not_interested", "declined", "rejected", "in-house", "in house",
                          "no requirement", "no need", "lost", "lost_client")),
    ("not_relevant", ("not relevant", "not_relevant", "irrelevant", "job post", "hiring", "disqualif", "out of scope",
                      "not genuine", "enquiry_discarded", "discarded", "wrong", "student", "self promotion", "promotion",
                      "not a buyer", "unrelated", "source_removed")),
)


def categorize(text: str | None) -> str:
    low = re.sub(r"\s+", " ", (text or "").lower())
    if not low.strip():
        return "other"
    for category, needles in _RULES:
        if any(n in low for n in needles):
            return category
    return "other"


__all__ = ["categorize"]
