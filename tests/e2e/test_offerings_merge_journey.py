"""SMA-139 in a real browser: Setup -> Offerings -> Merge offerings -> tick two -> Review merge -> the confirm card shows
the counts -> Cancel clears it -> Review again -> Merge -> the merged-away offering is gone from the list, and the Inbox
offering select and the header offering filter list the target and not the source."""

from __future__ import annotations

import httpx
from playwright.sync_api import Page, expect
from sqlalchemy import select

from sales0.db.engine import get_sessionmaker
from sales0.db.models import Enquiry, Keyword, Offering, OfferingGroup
from tests.e2e.test_phase2_journey import Env, env, settled  # noqa: F401 - env is a fixture
from tests.support.crm_seed import seed_pending_enquiries

TARGET = "AI corporate workshops"
DUP = "Corporate AI workshops (old)"


def _log_in(page: Page, env: Env) -> None:  # noqa: F811
    """Sign in as the admin through the Zer0 flow over HTTP (the same callback the browser would hit) and hand the
    session cookie to the browser. Avoids the browser's cross-origin redirect from the fake issuer, which current
    Chromium builds refuse (chrome-error) on this machine; the merge journey itself runs entirely in the browser."""
    with httpx.Client(base_url=env.base, follow_redirects=False) as c:
        start = c.get("/auth/zer0/start", params={"next": "/setup/offerings"})
        done = c.get(env.authorize(start.headers["location"]))
        assert done.status_code == 303, done.text
        jar = [{"name": k.name, "value": k.value or "", "url": env.base} for k in c.cookies.jar]
    page.context.add_cookies(jar)  # type: ignore[arg-type]
    page.goto(f"{env.base}/setup/offerings")
    expect(page.locator("h1")).to_have_text("Setup")


def test_merge_two_offerings_end_to_end(env: Env, ui: Page) -> None:  # noqa: F811
    page = ui
    with get_sessionmaker()() as db:
        training = db.scalar(select(OfferingGroup).where(OfferingGroup.name == "Training"))
        dup = Offering(name=DUP, description="Duplicate of the workshops offering", group_id=training.id, sort_order=99)
        db.add(dup)
        db.flush()
        dup_id = dup.id
        target_id = int(db.scalar(select(Offering.id).where(Offering.name == TARGET)))
        db.add(Keyword(text="corporate ai workshop", offering_id=dup_id, group_name=DUP))
        seeded = seed_pending_enquiries(db, count=1)
        enquiry_id = seeded.enquiry_ids[0]
        row = db.get(Enquiry, enquiry_id)
        row.offering_id = row.ai_offering_id = dup_id
        db.commit()

    _log_in(page, env)
    expect(page.locator(f"#offering-{dup_id}")).to_contain_text(DUP)
    merge = page.locator("#offering-merge")
    expect(merge.locator("form")).to_be_hidden()  # closed by default
    merge.locator("summary").click()
    merge.locator(f'input[name="offering_ids"][value="{target_id}"]').check()
    merge.locator(f'input[name="offering_ids"][value="{dup_id}"]').check()
    merge.locator(f'input[name="target"][value="{target_id}"]').check()
    page.locator("#offering-merge-review").click()

    confirm = page.locator("#offering-merge-confirm")
    expect(confirm).to_contain_text(f"Merge {DUP} into {TARGET}")
    expect(confirm.locator('[data-count="enquiries"]')).to_contain_text("1 enquiry")
    expect(confirm.locator('[data-count="keywords"]')).to_contain_text("1 keyword")
    expect(confirm).to_contain_text(f"{DUP} will be deleted. This cannot be undone.")
    with get_sessionmaker()() as db:
        assert db.get(Offering, dup_id) is not None  # the review changed nothing

    page.locator("#offering-merge-cancel").click()  # Cancel clears the card
    expect(page.locator("#offering-merge-confirm")).to_be_empty()
    page.locator("#offering-merge-review").click()
    expect(page.locator("#offering-merge-confirm")).to_contain_text(f"Merge {DUP} into {TARGET}")
    page.locator("#offering-merge-submit").click()

    expect(page.locator("#toasts")).to_contain_text(f"Merged {DUP} into {TARGET}: 1 enquiry, 1 keyword")
    expect(page.locator(f"#offering-{dup_id}")).to_have_count(0)
    expect(page.locator("#offering-list")).not_to_contain_text(DUP)
    expect(page.locator(f'#offering-merge input[name="offering_ids"][value="{dup_id}"]')).to_have_count(0)
    settled(page)
    with get_sessionmaker()() as db:
        assert db.get(Offering, dup_id) is None
        moved = db.get(Enquiry, enquiry_id)
        assert (moved.offering_id, moved.ai_offering_id) == (target_id, target_id)

    page.reload()  # state survives a reload
    expect(page.locator("#offering-list")).not_to_contain_text(DUP)

    page.goto(f"{env.base}/inbox")
    select_options = page.locator(f"#enquiry-{enquiry_id}-offering option")
    expect(select_options.filter(has_text=TARGET)).to_have_count(1)
    expect(select_options.filter(has_text=DUP)).to_have_count(0)
    expect(page.locator(f"#enquiry-{enquiry_id}-offering")).to_have_value(str(target_id))
    header = page.locator("#offering-filter-select option")
    expect(header.filter(has_text=TARGET)).to_have_count(1)
    expect(header.filter(has_text=DUP)).to_have_count(0)
