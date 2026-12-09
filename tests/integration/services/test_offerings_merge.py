"""SMA-139: merging offerings on the real database (SQLite file, or PostgreSQL with SALES0_TEST_POSTGRES_URL).

Every reference to a merged-away offering (enquiries offering + AI pick, keywords + their group name, triage rules,
company tags, message templates, decks) moves to the target; duplicate rules and company tags are dropped; the
sources are deleted; it is all-or-nothing."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from sales0.db.engine import session_scope
from sales0.db.models import (
    Company,
    CompanyOffering,
    Deck,
    Enquiry,
    Keyword,
    MessageTemplate,
    Offering,
    TeamMember,
    TriageCriteriaSet,
    TriageCriterion,
)
from sales0.errors import DomainError
from sales0.services import criteria, offerings
from sales0.services.triage import active_offering_refs
from tests.integration.services.helpers import make_enquiry


@dataclass
class Seed:
    a: int
    b: int
    c: int
    a_name: str
    b_name: str
    x: int
    y: int
    enquiries: list[int]
    admin: int


def _oid(db: Session, name: str) -> int:
    return int(db.scalar(select(Offering.id).where(Offering.name == name)))


@pytest.fixture
def seed(db: Session) -> Seed:
    """Offerings A, B, C (seeded catalogue) and records that reference A and B (the spec's success-criteria shape)."""
    e1 = make_enquiry("Acme wants an AI workshop for managers", n=1)
    e2 = make_enquiry("Globex needs a GenAI training programme", n=2)
    e3 = make_enquiry("Initech is looking for an LLM bootcamp", n=3)
    e4 = make_enquiry("Unrelated enquiry on another offering", n=4)
    a, b, c = _oid(db, "AI corporate workshops"), _oid(db, "Technical AI training"), _oid(db, "Products")
    for eid, (off, ai) in zip((e1, e2, e3, e4), ((a, a), (a, None), (None, b), (c, c)), strict=True):
        row = db.get(Enquiry, eid)
        row.offering_id, row.ai_offering_id = off, ai
    db.add_all([
        Keyword(text="ai workshop for teams", offering_id=a, group_name="AI corporate workshops"),
        Keyword(text="genai workshop", offering_id=a, group_name="AI corporate workshops"),
        Keyword(text="llm bootcamp", offering_id=b, group_name="Technical AI training"),
        Keyword(text="product demo ai", offering_id=c, group_name="Products"),
    ])
    db.add_all([
        TriageCriterion(kind="exclude", text="Exclude: recruiters", position=900, offering_id=a),
        TriageCriterion(kind="exclude", text="exclude: RECRUITERS", position=910, offering_id=b),
        TriageCriterion(kind="include", text="Include: L&D heads", position=900, offering_id=b),
    ])
    x, y = Company(name="Merge X Ltd", name_key="merge x ltd"), Company(name="Merge Y Ltd", name_key="merge y ltd")
    admin = TeamMember(name="Ada Admin", email="ada-merge@example.com", role="admin")
    db.add_all([x, y, admin])
    db.flush()
    db.add_all([
        CompanyOffering(company_id=x.id, offering_id=a, source="ai"),
        CompanyOffering(company_id=x.id, offering_id=b, source="manual"),
        CompanyOffering(company_id=y.id, offering_id=b, source="ai"),
        MessageTemplate(offering_id=a, name="A intro", subject="Hi", body="Hello"),
        Deck(offering_id=b, name="B deck", filename="b.pdf", stored_path="decks/b.pdf", sha256="0" * 64, size_bytes=10),
    ])
    db.commit()
    return Seed(a, b, c, "AI corporate workshops", "Technical AI training", x.id, y.id, [e1, e2, e3, e4], admin.id)


def _snapshot(db: Session) -> dict[str, Any]:
    """Every row the merge may touch, as plain tuples (for the 'nothing changed' assertions)."""
    db.expire_all()
    return {
        "offerings": sorted(db.execute(select(Offering.id, Offering.name, Offering.active, Offering.group_id)).all()),
        "enquiries": sorted(db.execute(select(Enquiry.id, Enquiry.offering_id, Enquiry.ai_offering_id)).all()),
        "keywords": sorted(db.execute(select(Keyword.id, Keyword.offering_id, Keyword.group_name)).all()),
        "rules": sorted(db.execute(select(TriageCriterion.id, TriageCriterion.offering_id, TriageCriterion.active)).all()),
        "tags": sorted(db.execute(select(CompanyOffering.id, CompanyOffering.company_id, CompanyOffering.offering_id, CompanyOffering.source)).all()),
        "templates": sorted(db.execute(select(MessageTemplate.id, MessageTemplate.offering_id)).all()),
        "decks": sorted(db.execute(select(Deck.id, Deck.offering_id)).all()),
        "versions": db.scalar(select(func.count()).select_from(TriageCriteriaSet)),
    }


def _refs_to(db: Session, oid: int) -> int:
    return sum(
        int(db.scalar(q) or 0)
        for q in (
            select(func.count()).select_from(Enquiry).where((Enquiry.offering_id == oid) | (Enquiry.ai_offering_id == oid)),
            select(func.count()).select_from(Keyword).where(Keyword.offering_id == oid),
            select(func.count()).select_from(TriageCriterion).where(TriageCriterion.offering_id == oid),
            select(func.count()).select_from(CompanyOffering).where(CompanyOffering.offering_id == oid),
            select(func.count()).select_from(MessageTemplate).where(MessageTemplate.offering_id == oid),
            select(func.count()).select_from(Deck).where(Deck.offering_id == oid),
        )
    )


# ---------------------------------------------------------------------------------------------- happy paths
def test_merge_into_existing_moves_every_reference_and_dedupes(db: Session, seed: Seed) -> None:
    before_version = criteria.current_version(db) or 0
    result = offerings.merge_offerings(db, [seed.a, seed.b], str(seed.a), actor_member_id=seed.admin)
    db.commit()
    db.expire_all()

    assert result.target.id == seed.a and result.target.name == seed.a_name and result.target_new is False
    assert result.merged_names == [seed.b_name] and result.source_ids == [seed.b]
    assert (result.enquiries, result.ai_picks, result.keywords) == (1, 1, 1)
    assert (result.rules_moved, result.rules_dropped) == (2, 1)
    assert (result.company_tags_moved, result.company_tags_dropped) == (1, 1)
    assert (result.templates, result.decks) == (0, 1)
    assert result.target.enquiry_count == 3

    assert db.get(Offering, seed.b) is None
    assert _refs_to(db, seed.b) == 0
    n_on_a = db.scalar(select(func.count()).select_from(Enquiry).where((Enquiry.offering_id == seed.a) | (Enquiry.ai_offering_id == seed.a)))
    assert n_on_a == 3
    kws = db.execute(select(Keyword.text, Keyword.group_name).where(Keyword.offering_id == seed.a)).all()
    assert len(kws) == 3 and {g for _t, g in kws} == {seed.a_name}
    rules = db.execute(select(TriageCriterion.kind, TriageCriterion.text).where(TriageCriterion.offering_id == seed.a)).all()
    assert sorted(rules) == [("exclude", "Exclude: recruiters"), ("include", "Include: L&D heads")]
    tags = db.execute(select(CompanyOffering.company_id, CompanyOffering.offering_id, CompanyOffering.source)
                      .where(CompanyOffering.company_id.in_([seed.x, seed.y]))).all()
    assert sorted(tags) == sorted([(seed.x, seed.a, "manual"), (seed.y, seed.a, "ai")])
    assert db.scalar(select(MessageTemplate.offering_id)) == seed.a
    assert db.scalar(select(Deck.offering_id)) == seed.a
    assert db.scalar(select(func.count()).select_from(Keyword).where(Keyword.offering_id == seed.c)) == 1  # C untouched

    latest = db.get(TriageCriteriaSet, criteria.current_version(db))
    assert latest.version == before_version + 1
    assert latest.note == f"Merged offerings {seed.b_name} into {seed.a_name}"
    assert latest.actor_member_id == seed.admin
    assert {"kind": "include", "text": "Include: L&D heads", "offering": seed.a_name} in latest.rules

    refs = [o.name for o in active_offering_refs(db)]
    assert seed.a_name in refs and seed.b_name not in refs


def test_merge_into_new_offering_creates_it_and_deletes_both_sources(db: Session, seed: Seed) -> None:
    counts_before = {o.id: o.enquiry_count for o in offerings.list_offerings(db, include_inactive=True)}
    result = offerings.merge_offerings(db, [seed.b, seed.a], "new", new_name="  AI enablement ", new_group="Training",
                                       new_description="Workshops and training", actor_member_id=seed.admin)
    db.commit()
    db.expire_all()

    assert result.target_new and result.target.name == "AI enablement" and result.target.group_name == "Training"
    assert result.target.description == "Workshops and training" and result.target.active
    assert result.merged_names == [seed.a_name, seed.b_name]  # catalogue order
    assert db.get(Offering, seed.a) is None and db.get(Offering, seed.b) is None
    assert _refs_to(db, seed.a) == 0 and _refs_to(db, seed.b) == 0
    view = {o.id: o for o in offerings.list_offerings(db, include_inactive=True)}[result.target.id]
    assert view.enquiry_count == counts_before[seed.a] + counts_before[seed.b] == 3
    training = [o.name for o in offerings.list_offerings(db) if o.group_name == "Training"]
    assert training[-1] == "AI enablement"  # end of its group
    assert (result.company_tags_moved, result.company_tags_dropped) == (2, 1)
    assert (result.keywords, result.templates, result.decks, result.enquiries) == (3, 1, 1, 3)
    x_tags = db.execute(select(CompanyOffering.offering_id, CompanyOffering.source).where(CompanyOffering.company_id == seed.x)).all()
    assert x_tags == [(result.target.id, "manual")]
    assert {g for (g,) in db.execute(select(Keyword.group_name).where(Keyword.offering_id == result.target.id))} == {"AI enablement"}
    assert db.get(TriageCriteriaSet, criteria.current_version(db)).note == f"Merged offerings {seed.a_name}, {seed.b_name} into AI enablement"


def test_new_target_with_blank_group_takes_the_first_ticked_offerings_group(db: Session, seed: Seed) -> None:
    result = offerings.merge_offerings(db, [seed.c, seed.b], "new", new_name="Everything AI", new_group="  ")
    assert result.target.group_name == "Training"  # B (Training) comes before C (Products) in the catalogue


def test_preview_counts_match_the_merge_and_change_nothing(db: Session, seed: Seed) -> None:
    before = _snapshot(db)
    preview = offerings.merge_preview(db, [seed.a, seed.b], str(seed.a))
    assert _snapshot(db) == before
    assert preview.target_name == seed.a_name and preview.merged_names == [seed.b_name] and not preview.target_new
    assert (preview.enquiries, preview.ai_picks, preview.keywords, preview.rules_moved, preview.rules_dropped,
            preview.company_tags_moved, preview.company_tags_dropped, preview.templates, preview.decks) == (1, 1, 1, 2, 1, 1, 1, 0, 1)
    result = offerings.merge_offerings(db, [seed.a, seed.b], str(seed.a))
    assert (result.enquiries, result.rules_dropped, result.company_tags_dropped, result.decks) == (
        preview.enquiries, preview.rules_dropped, preview.company_tags_dropped, preview.decks)


def test_target_stays_active_when_any_merged_offering_was_active(db: Session, seed: Seed) -> None:
    offerings.set_offering_active(db, seed.a, False)
    result = offerings.merge_offerings(db, [seed.a, seed.b], str(seed.a))
    assert result.target.active is True
    offerings.set_offering_active(db, seed.a, False)
    offerings.set_offering_active(db, seed.c, False)
    both_off = offerings.merge_offerings(db, [seed.a, seed.c], str(seed.c))
    assert both_off.target.active is False


def test_no_rule_change_writes_no_snapshot(db: Session, seed: Seed) -> None:
    """C has no rules and the target D (consulting) has none: nothing to move, so no new criteria version."""
    d = _oid(db, "AI consulting & build services")
    version = criteria.current_version(db)
    offerings.merge_offerings(db, [seed.c, d], str(d))
    assert criteria.current_version(db) == version


def test_merge_then_state_survives_a_new_session(db: Session, seed: Seed) -> None:
    offerings.merge_offerings(db, [seed.a, seed.b], str(seed.a))
    db.commit()
    with session_scope() as fresh:
        assert fresh.get(Offering, seed.b) is None
        assert fresh.scalar(select(func.count()).select_from(Keyword).where(Keyword.offering_id == seed.a)) == 3


# ---------------------------------------------------------------------------------------------- dedupe helpers
def test_dedupe_offering_rules_keeps_an_active_row_first(db: Session, seed: Seed) -> None:
    keep_inactive_low = TriageCriterion(kind="include", text="Include: CTOs", position=1, offering_id=seed.c, active=False)
    active_high = TriageCriterion(kind="include", text="include: ctos", position=2, offering_id=seed.c, active=True)
    other_kind = TriageCriterion(kind="exclude", text="Include: CTOs", position=3, offering_id=seed.c)
    db.add_all([keep_inactive_low, active_high, other_kind])
    db.flush()
    assert criteria.dedupe_offering_rules(db, seed.c) == 1
    left = {r.id for r in db.scalars(select(TriageCriterion).where(TriageCriterion.offering_id == seed.c))}
    assert left == {active_high.id, other_kind.id}
    assert criteria.dedupe_offering_rules(db, seed.c) == 0


def test_public_snapshot_writes_the_next_version(db: Session, seed: Seed) -> None:
    from datetime import UTC, datetime

    v0 = criteria.current_version(db) or 0
    v = criteria.snapshot(db, actor_member_id=seed.admin, note="Merged offerings test", now=datetime(2026, 12, 9, tzinfo=UTC))
    assert v == v0 + 1 and db.get(TriageCriteriaSet, v).note == "Merged offerings test"


# ---------------------------------------------------------------------------------------------- validation
@pytest.mark.parametrize(
    ("ids", "target", "extra", "code", "status", "message"),
    [
        ("one", "a", {}, "offering_merge_invalid", 400, "Pick two or more offerings to merge."),
        ("same_twice", "a", {}, "offering_merge_invalid", 400, "Pick two or more offerings to merge."),
        ("ab", "c", {}, "offering_merge_invalid", 400, "Choose which offering to merge into."),
        ("ab", "", {}, "offering_merge_invalid", 400, "Choose which offering to merge into."),
        ("ab", "nonsense", {}, "offering_merge_invalid", 400, "Choose which offering to merge into."),
        ("unknown", "a", {}, "not_found", 404, None),
        ("ab", "new", {"new_name": "Products"}, "offering_duplicate", 409,
         "An offering named 'Products' already exists. Tick it to merge it too, or pick another name."),
        ("ab", "new", {"new_name": "technical ai TRAINING"}, "offering_duplicate", 409,
         "'Technical AI training' is one of the offerings you are merging. Choose 'Merge into Technical AI training' instead."),
        ("ab", "new", {"new_name": ""}, "offering_invalid", 400, None),
        ("ab", "new", {"new_name": "n" * 81}, "offering_invalid", 400, None),
        ("ab", "new", {"new_name": "Fine", "new_description": "d" * 501}, "offering_invalid", 400, None),
    ],
)
def test_validation_refuses_and_changes_nothing(
    db: Session, seed: Seed, ids: str, target: str, extra: dict[str, str], code: str, status: int, message: str | None
) -> None:
    id_sets = {"one": [seed.a], "same_twice": [seed.a, seed.a], "ab": [seed.a, seed.b], "unknown": [seed.a, 999_999]}
    target_value = {"a": str(seed.a), "c": str(seed.c)}.get(target, target)
    before = _snapshot(db)
    for call in (offerings.merge_preview, offerings.merge_offerings):
        with pytest.raises(DomainError) as info:
            call(db, id_sets[ids], target_value, **extra)
        assert (info.value.code, info.value.http_status) == (code, status)
        if message:
            assert info.value.message == message
    assert _snapshot(db) == before


def test_name_clash_with_a_switched_off_offering_is_refused_not_revived(db: Session, seed: Seed) -> None:
    offerings.set_offering_active(db, seed.c, False)
    before = _snapshot(db)
    with pytest.raises(DomainError) as info:
        offerings.merge_offerings(db, [seed.a, seed.b], "new", new_name="products")
    assert info.value.code == "offering_duplicate"
    assert _snapshot(db) == before


# ---------------------------------------------------------------------------------------------- atomicity
def test_a_fault_after_the_enquiry_update_rolls_everything_back(db: Session, seed: Seed, monkeypatch: pytest.MonkeyPatch) -> None:
    before = _snapshot(db)

    def boom(*_a: Any, **_k: Any) -> int:
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(offerings, "_repoint_decks", boom)
    with pytest.raises(RuntimeError):
        offerings.merge_offerings(db, [seed.a, seed.b], "new", new_name="AI enablement", new_group="Training")
    db.commit()  # the request would commit whatever was left: nothing of the merge may survive
    assert _snapshot(db) == before
    assert db.scalar(select(func.count()).select_from(Offering).where(Offering.name == "AI enablement")) == 0
