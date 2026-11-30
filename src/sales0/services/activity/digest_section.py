"""SMA-69: the Digest's first section - what worked, what didn't, what changed and where companies get stuck, each with
its cited numbers, a sample-size label and the reading kept apart from the numbers."""

from __future__ import annotations

from sqlalchemy.orm import Session

from sales0.services import digest
from sales0.services.digest import DigestSection, SectionResult, Window


def _insights(db: Session, w: Window) -> SectionResult:
    from sales0.services.activity import insights

    items = insights.build(db, end=w.end)
    order = {"Worked": 0, "Didn't work": 1, "Change": 2, "Bottleneck": 3, "From notes": 4, "Watching": 5}
    items.sort(key=lambda i: (order.get(i.tag, 9), -i.n))
    return SectionResult(
        [i.item() for i in items],
        {"insights": len(items), "with_recommendation": sum(1 for i in items if i.strong_allowed and i.tag != "Watching")},
        "Not enough activity in the last 4 weeks to say what worked yet.",
    )


SECTION = DigestSection("insights", "What worked, what didn't", 5, _insights)


def register() -> None:
    digest.register_section(SECTION, replace=True)


__all__ = ["SECTION", "register"]
