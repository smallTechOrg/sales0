"""Offerings catalogue CRUD (capability search-setup)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from sales0.db.models import (
    CompanyOffering,
    Deck,
    Enquiry,
    Keyword,
    MessageTemplate,
    Offering,
    OfferingGroup,
    TriageCriterion,
)
from sales0.db.models._types import name_key
from sales0.errors import DomainError
from sales0.logging import get_logger
from sales0.services import criteria as criteria_service
from sales0.services._common import not_found, now_or
from sales0.services.views import OfferingInput, OfferingView

log = get_logger("sales0.offerings")

INVALID_MESSAGE = "Offering name (1–80) and group (1–60) are required."


def _validate(data: OfferingInput) -> OfferingInput:
    name = (data.name or "").strip()
    group = (data.group_name or "").strip()
    # SMA-230: CRLF / lone CR -> LF before the 500 limit (a browser sends each break as CRLF), inner breaks kept
    desc = (data.description or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not (1 <= len(name) <= 80) or not (1 <= len(group) <= 60) or len(desc) > 500:
        raise DomainError("offering_invalid", INVALID_MESSAGE, 400)
    return OfferingInput(name=name, group_name=group, description=desc)


def _usage_counts(db: Session, offering_ids: list[int] | None = None) -> dict[int, int]:
    """Enquiries referencing each offering (editable value OR the AI's original pick)."""
    counts: dict[int, int] = {}
    stmt = select(Offering.id, func.count(func.distinct(Enquiry.id))).join(
        Enquiry, or_(Enquiry.offering_id == Offering.id, Enquiry.ai_offering_id == Offering.id)
    )
    if offering_ids is not None:
        stmt = stmt.where(Offering.id.in_(offering_ids))
    for oid, n in db.execute(stmt.group_by(Offering.id)).all():
        counts[int(oid)] = int(n)
    return counts


def _view(row: Offering, count: int) -> OfferingView:
    return OfferingView(
        id=row.id,
        name=row.name,
        group_id=row.group_id,
        group_name=row.group.name,
        description=row.description or "",
        active=row.active,
        sort_order=row.sort_order,
        enquiry_count=count,
    )


def _one_view(db: Session, row: Offering) -> OfferingView:
    return _view(row, _usage_counts(db, [row.id]).get(row.id, 0))


def list_offerings(db: Session, include_inactive: bool = False) -> list[OfferingView]:
    stmt = (
        select(Offering)
        .join(OfferingGroup, OfferingGroup.id == Offering.group_id)
        .order_by(OfferingGroup.sort_order, OfferingGroup.id, Offering.sort_order, Offering.id)
    )
    if not include_inactive:
        stmt = stmt.where(Offering.active.is_(True))
    rows = db.scalars(stmt).all()
    counts = _usage_counts(db)
    return [_view(r, counts.get(r.id, 0)) for r in rows]


def list_group_names(db: Session) -> list[str]:
    """Names of groups that hold at least one active offering (empty groups are hidden)."""
    stmt = (
        select(OfferingGroup.name)
        .join(Offering, Offering.group_id == OfferingGroup.id)
        .where(Offering.active.is_(True))
        .group_by(OfferingGroup.id, OfferingGroup.name, OfferingGroup.sort_order)
        .order_by(OfferingGroup.sort_order, OfferingGroup.id)
    )
    return [str(n) for n in db.scalars(stmt).all()]


def _group_for(db: Session, group_name: str) -> OfferingGroup:
    group = db.scalar(select(OfferingGroup).where(OfferingGroup.name_key == name_key(group_name)))
    if group is None:
        next_order = (db.scalar(select(func.max(OfferingGroup.sort_order))) or 0) + 1
        group = OfferingGroup(name=group_name, sort_order=next_order)
        db.add(group)
        db.flush()
    return group


def rename_group(db: Session, group_id: int, name: str) -> str:
    """Rename an offering group (every offering in it moves with it). Merges into a group that already has that name."""
    group = db.get(OfferingGroup, group_id)
    if group is None:
        raise not_found()
    clean = " ".join((name or "").split())
    if not 1 <= len(clean) <= 60:
        raise DomainError("offering_invalid", "A group name is 1-60 characters.", 400)
    other = db.scalar(select(OfferingGroup).where(OfferingGroup.name_key == name_key(clean), OfferingGroup.id != group_id))
    if other is not None:  # same name as another group: move the offerings there
        for o in db.scalars(select(Offering).where(Offering.group_id == group_id)):
            o.group_id, o.sort_order = other.id, _next_sort_order(db, other.id)
        db.flush()
        db.delete(group)
        db.flush()
        return other.name
    group.name = clean
    db.flush()
    return clean


def move_group(db: Session, group_id: int, direction: str) -> None:
    """Move a group up or down in the catalogue order (renumbers 1, 2, ...)."""
    groups = list(db.scalars(select(OfferingGroup).order_by(OfferingGroup.sort_order, OfferingGroup.id)))
    idx = next((i for i, g in enumerate(groups) if g.id == group_id), None)
    if idx is None:
        raise not_found()
    j = idx - 1 if direction == "up" else idx + 1
    if 0 <= j < len(groups):
        groups[idx], groups[j] = groups[j], groups[idx]
    for n, g in enumerate(groups, start=1):
        g.sort_order = n
    db.flush()


def _next_sort_order(db: Session, group_id: int) -> int:
    return (db.scalar(select(func.max(Offering.sort_order)).where(Offering.group_id == group_id)) or 0) + 1


def create_offering(db: Session, data: OfferingInput) -> OfferingView:
    data = _validate(data)
    existing = db.scalar(select(Offering).where(Offering.name_key == name_key(data.name)))
    if existing is not None and existing.active:
        raise DomainError("offering_duplicate", f"An offering named '{existing.name}' already exists.", 409)
    group = _group_for(db, data.group_name)
    if existing is not None:
        # A deactivated offering with this name is brought back instead of duplicated.
        existing.name = data.name
        existing.description = data.description
        if existing.group_id != group.id:
            existing.group_id = group.id
            existing.sort_order = _next_sort_order(db, group.id)
        existing.active = True
        db.flush()
        db.refresh(existing)
        return _one_view(db, existing)
    row = Offering(
        name=data.name,
        description=data.description,
        group_id=group.id,
        active=True,
        sort_order=_next_sort_order(db, group.id),
    )
    db.add(row)
    db.flush()
    db.refresh(row)
    return _one_view(db, row)


def update_offering(db: Session, offering_id: int, data: OfferingInput) -> OfferingView:
    row = db.get(Offering, offering_id)
    if row is None:
        raise not_found()
    data = _validate(data)
    clash = db.scalar(select(Offering).where(Offering.name_key == name_key(data.name), Offering.id != offering_id))
    if clash is not None:
        raise DomainError("offering_duplicate", f"An offering named '{clash.name}' already exists.", 409)
    group = _group_for(db, data.group_name)
    row.name = data.name
    row.description = data.description
    if row.group_id != group.id:
        row.group_id = group.id
        row.sort_order = _next_sort_order(db, group.id)
    db.flush()
    # Keywords tied to this offering follow a rename.
    db.execute(update(Keyword).where(Keyword.offering_id == row.id).values(group_name=data.name[:40]))
    db.flush()
    db.expire_all()
    return _one_view(db, row)


def set_offering_active(db: Session, offering_id: int, active: bool) -> OfferingView:
    """Switch an offering on/off. Off hides it from triage and the inbox selects and pauses its keywords."""
    row = db.get(Offering, offering_id)
    if row is None:
        raise not_found()
    row.active = bool(active)
    db.flush()
    db.refresh(row)
    return _one_view(db, row)


def delete_offering(db: Session, offering_id: int) -> Literal["deleted", "deactivated"]:
    """Hard-delete an unused offering; deactivate one any enquiry references."""
    row = db.get(Offering, offering_id)
    if row is None:
        raise not_found()
    if _usage_counts(db, [offering_id]).get(offering_id, 0) > 0:
        row.active = False
        db.flush()
        return "deactivated"
    db.execute(update(Keyword).where(Keyword.offering_id == offering_id).values(offering_id=None))
    db.delete(row)
    db.flush()
    db.expire_all()
    return "deleted"


# ---------------------------------------------------------------------------- merge (SMA-139)
MERGE_TOO_FEW = "Pick two or more offerings to merge."
MERGE_NO_TARGET = "Choose which offering to merge into."


@dataclass(frozen=True)
class MergeCounts:
    """What a merge moves. ``enquiries``: enquiries referencing a source by offering or AI pick; ``ai_picks``: those
    whose AI pick was a source; ``*_dropped``: duplicate rules / company tags deleted instead of moved."""

    enquiries: int = 0
    ai_picks: int = 0
    keywords: int = 0
    rules_moved: int = 0
    rules_dropped: int = 0
    company_tags_moved: int = 0
    company_tags_dropped: int = 0
    templates: int = 0
    decks: int = 0


@dataclass(frozen=True)
class MergePreview(MergeCounts):
    """``merge_preview``: what ``merge_offerings`` would do (nothing is changed)."""

    source_ids: list[int] = field(default_factory=list)
    merged_names: list[str] = field(default_factory=list)  # the offerings that will be deleted, catalogue order
    target_id: int | None = None  # None = a new offering
    target_name: str = ""
    target_group: str = ""
    target_new: bool = False


@dataclass(frozen=True)
class MergeResult(MergeCounts):
    """``merge_offerings``: the surviving offering, the deleted names and what moved."""

    target: OfferingView | None = None
    merged_names: list[str] = field(default_factory=list)
    source_ids: list[int] = field(default_factory=list)
    target_new: bool = False

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["target"] = self.target.model_dump() if self.target is not None else None
        return data


@dataclass(frozen=True)
class _Plan:
    picked: list[Offering]  # ticked offerings, catalogue order
    target: Offering | None  # None = new
    new: OfferingInput | None

    @property
    def sources(self) -> list[Offering]:
        return [o for o in self.picked if self.target is None or o.id != self.target.id]

    @property
    def source_ids(self) -> list[int]:
        return [o.id for o in self.sources]


def _catalogue_key(o: Offering) -> tuple[int, int, int, int]:
    return (o.group.sort_order, o.group_id, o.sort_order, o.id)


_MAX_ID = 2**31  # ids are 32-bit DB integers; a larger number can name no row (and would overflow the query)


def _as_id(text: str) -> int | None:
    """``text`` as an id, or None when it is not plain ASCII digits. ``'²'.isdigit()`` is True but ``int('²')``
    raises, and ``'１'`` (full-width) is not a form value we issue, so only ASCII digits count."""
    return int(text) if text.isascii() and text.isdigit() else None


def _ids(values: Iterable[Any]) -> list[int]:
    """Distinct ticked ids, in order. Non-numeric -> 400 MERGE_TOO_FEW. Numeric ids outside ``0 < id < 2**31`` are
    kept (they count towards "two or more") and then fail the existence check as unknown ids (404)."""
    out: list[int] = []
    for value in values:
        number = _as_id(str(value).strip())
        if number is None:
            raise DomainError("offering_merge_invalid", MERGE_TOO_FEW, 400)
        if number not in out:
            out.append(number)
    return out


def _plan(
    db: Session, offering_ids: Iterable[Any], target: Any, new_name: str, new_group: str, new_description: str
) -> _Plan:
    ids = _ids(offering_ids)
    if len(ids) < 2:
        raise DomainError("offering_merge_invalid", MERGE_TOO_FEW, 400)
    if any(not 0 < i < _MAX_ID for i in ids):
        raise not_found()  # cannot exist; checked before the query so the DB never sees an out-of-range integer
    rows = list(db.scalars(select(Offering).where(Offering.id.in_(ids))))
    if len(rows) != len(ids):
        raise not_found()
    picked = sorted(rows, key=_catalogue_key)
    choice = str(target if target is not None else "").strip()
    if choice == "new":
        group = (new_group or "").strip() or picked[0].group.name
        data = _validate(OfferingInput(name=new_name, group_name=group, description=new_description))
        clash = db.scalar(select(Offering).where(Offering.name_key == name_key(data.name)))
        if clash is not None:
            if clash.id in ids:
                raise DomainError(
                    "offering_duplicate",
                    f"'{clash.name}' is one of the offerings you are merging. Choose 'Merge into {clash.name}' instead.",
                    409,
                )
            raise DomainError(
                "offering_duplicate",
                f"An offering named '{clash.name}' already exists. Tick it to merge it too, or pick another name.",
                409,
            )
        return _Plan(picked, None, data)
    target_id = _as_id(choice)
    if target_id is None or target_id not in ids:
        raise DomainError("offering_merge_invalid", MERGE_NO_TARGET, 400)
    return _Plan(picked, next(o for o in picked if o.id == target_id), None)


def _rule_key(kind: str, text: str) -> tuple[str, str]:
    return kind, " ".join(text.split()).casefold()


def _count_where(db: Session, column: Any, ids: list[int]) -> int:
    return int(db.scalar(select(func.count()).where(column.in_(ids))) or 0)


def _counts(db: Session, source_ids: list[int], target_id: int | None) -> MergeCounts:
    """What the merge moves, computed from the current rows (read-only; shared by preview and merge)."""
    enquiries = int(db.scalar(select(func.count(Enquiry.id)).where(
        or_(Enquiry.offering_id.in_(source_ids), Enquiry.ai_offering_id.in_(source_ids)))) or 0)
    ai_picks = _count_where(db, Enquiry.ai_offering_id, source_ids)
    involved = [*source_ids, *([target_id] if target_id is not None else [])]
    rules = db.execute(select(TriageCriterion.kind, TriageCriterion.text, TriageCriterion.offering_id)
                       .where(TriageCriterion.offering_id.in_(involved))).all()
    rules_moved = sum(1 for _k, _t, oid in rules if oid != target_id)
    seen: set[tuple[str, str]] = set()
    rules_dropped = 0
    for kind, text, _oid in rules:
        key = _rule_key(kind, text)
        rules_dropped += key in seen
        seen.add(key)
    tags: dict[int, list[int]] = {}
    for company_id, oid in db.execute(select(CompanyOffering.company_id, CompanyOffering.offering_id)
                                      .where(CompanyOffering.offering_id.in_(involved))):
        tags.setdefault(int(company_id), []).append(int(oid))
    tags_moved = tags_dropped = 0
    for oids in tags.values():
        from_sources = sum(1 for o in oids if o != target_id)
        if not from_sources:
            continue
        if target_id is not None and target_id in oids:
            tags_dropped += from_sources
        else:
            tags_moved += 1
            tags_dropped += from_sources - 1
    return MergeCounts(
        enquiries=enquiries,
        ai_picks=ai_picks,
        keywords=_count_where(db, Keyword.offering_id, source_ids),
        rules_moved=rules_moved,
        rules_dropped=rules_dropped,
        company_tags_moved=tags_moved,
        company_tags_dropped=tags_dropped,
        templates=_count_where(db, MessageTemplate.offering_id, source_ids),
        decks=_count_where(db, Deck.offering_id, source_ids),
    )


def merge_preview(
    db: Session, offering_ids: Sequence[Any], target: Any, *,
    new_name: str = "", new_group: str = "", new_description: str = "",
) -> MergePreview:
    """Validate a merge and count what would move. Changes nothing."""
    plan = _plan(db, offering_ids, target, new_name, new_group, new_description)
    counts = _counts(db, plan.source_ids, plan.target.id if plan.target else None)
    return MergePreview(
        **asdict(counts),
        source_ids=plan.source_ids,
        merged_names=[o.name for o in plan.sources],
        target_id=plan.target.id if plan.target else None,
        target_name=plan.target.name if plan.target else plan.new.name,  # type: ignore[union-attr]
        target_group=plan.target.group.name if plan.target else plan.new.group_name,  # type: ignore[union-attr]
        target_new=plan.target is None,
    )


# The moves are separate seams so a test can inject a fault part-way (atomicity).
def _repoint_enquiries(db: Session, source_ids: list[int], target_id: int) -> None:
    db.execute(update(Enquiry).where(Enquiry.offering_id.in_(source_ids)).values(offering_id=target_id)
               .execution_options(synchronize_session=False))
    db.execute(update(Enquiry).where(Enquiry.ai_offering_id.in_(source_ids)).values(ai_offering_id=target_id)
               .execution_options(synchronize_session=False))


def _repoint_keywords(db: Session, source_ids: list[int], target: Offering) -> None:
    db.execute(update(Keyword).where(Keyword.offering_id.in_(source_ids))
               .values(offering_id=target.id, group_name=target.name[:40]).execution_options(synchronize_session=False))


def _repoint_rules(db: Session, source_ids: list[int], target_id: int) -> int:
    db.execute(update(TriageCriterion).where(TriageCriterion.offering_id.in_(source_ids)).values(offering_id=target_id)
               .execution_options(synchronize_session=False))
    db.expire_all()
    return criteria_service.dedupe_offering_rules(db, target_id)


def _merge_company_tags(db: Session, source_ids: list[int], target_id: int) -> None:
    """Per company: keep exactly one row on the target (``manual`` wins over ``ai``); no row stays on a source."""
    rows = db.execute(select(CompanyOffering.id, CompanyOffering.company_id, CompanyOffering.offering_id, CompanyOffering.source)
                      .where(CompanyOffering.offering_id.in_([*source_ids, target_id]))
                      .order_by(CompanyOffering.id)).all()
    by_company: dict[int, list[Any]] = {}
    for row in rows:
        by_company.setdefault(int(row.company_id), []).append(row)
    for group in by_company.values():
        from_sources = [r for r in group if r.offering_id != target_id]
        if not from_sources:
            continue
        on_target = next((r for r in group if r.offering_id == target_id), None)
        keep = on_target or from_sources[0]
        drop = [r.id for r in from_sources if r.id != keep.id]
        if drop:
            db.execute(delete(CompanyOffering).where(CompanyOffering.id.in_(drop)).execution_options(synchronize_session=False))
        source = "manual" if any(r.source == "manual" for r in group) else "ai"
        db.execute(update(CompanyOffering).where(CompanyOffering.id == keep.id)
                   .values(offering_id=target_id, source=source).execution_options(synchronize_session=False))


def _repoint_templates(db: Session, source_ids: list[int], target_id: int) -> None:
    db.execute(update(MessageTemplate).where(MessageTemplate.offering_id.in_(source_ids)).values(offering_id=target_id)
               .execution_options(synchronize_session=False))


def _repoint_decks(db: Session, source_ids: list[int], target_id: int) -> None:
    db.execute(update(Deck).where(Deck.offering_id.in_(source_ids)).values(offering_id=target_id)
               .execution_options(synchronize_session=False))


def merge_offerings(
    db: Session, offering_ids: Sequence[Any], target: Any, *,
    new_name: str = "", new_group: str = "", new_description: str = "",
    actor_member_id: int | None = None, now: datetime | None = None,
) -> MergeResult:
    """Merge the ticked offerings into one of them (``target`` = its id) or into a new one (``target="new"``).

    Every reference to a source moves to the target (see ``capabilities/search-setup.md`` → Merge offerings), the
    duplicates are dropped and the sources deleted. All of it runs in one SAVEPOINT: on any error nothing changes."""
    plan = _plan(db, offering_ids, target, new_name, new_group, new_description)
    stamp = now_or(now)
    merged_names = [o.name for o in plan.sources]
    any_active = any(o.active for o in plan.picked)
    sources = plan.sources
    source_ids = [o.id for o in sources]
    with db.begin_nested():
        if plan.target is None:
            assert plan.new is not None
            group = _group_for(db, plan.new.group_name)
            row = Offering(name=plan.new.name, description=plan.new.description, group_id=group.id,
                           active=any_active, sort_order=_next_sort_order(db, group.id))
            db.add(row)
            db.flush()
        else:
            row = plan.target
            row.active = any_active
            db.flush()
        target_id, target_name = row.id, row.name
        counts = _counts(db, source_ids, target_id)
        _repoint_enquiries(db, source_ids, target_id)
        _repoint_keywords(db, source_ids, row)
        rules_dropped = _repoint_rules(db, source_ids, target_id)
        _merge_company_tags(db, source_ids, target_id)
        _repoint_templates(db, source_ids, target_id)
        _repoint_decks(db, source_ids, target_id)
        db.execute(delete(Offering).where(Offering.id.in_(source_ids)).execution_options(synchronize_session=False))
        db.flush()
        db.expire_all()
        if counts.rules_moved or rules_dropped:
            note = f"Merged offerings {', '.join(merged_names)} into {target_name}"
            criteria_service.snapshot(db, actor_member_id=actor_member_id, note=note, now=stamp)
    for gone in sources:
        if gone in db:
            db.expunge(gone)
    data = {**asdict(counts), "rules_dropped": rules_dropped}
    result = MergeResult(**data, target=_one_view(db, db.get(Offering, target_id)),  # type: ignore[arg-type]
                         merged_names=merged_names, source_ids=source_ids, target_new=plan.target is None)
    log.info("offerings_merged", actor_member_id=actor_member_id, source_ids=source_ids, target_id=target_id,
             target_new=result.target_new, **data)
    return result


__all__ = [
    "create_offering",
    "delete_offering",
    "list_group_names",
    "list_offerings",
    "merge_offerings",
    "merge_preview",
    "MergePreview",
    "MergeResult",
    "set_offering_active",
    "update_offering",
]
