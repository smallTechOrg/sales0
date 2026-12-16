"""SMA-230 in a real browser: on the company page, + New follow-up -> type three lines (one of them blank) into
"What happened" -> Save -> the History entry keeps the line breaks: its computed ``white-space`` is ``pre-wrap``, its
``innerText`` equals the typed text, and it is taller than one line. Then the same after a reload (state survives)."""

from __future__ import annotations

import httpx
from playwright.sync_api import Page, expect
from sqlalchemy import select

from sales0.db.engine import get_sessionmaker
from sales0.db.models import FollowUpNote, Prospect
from sales0.services.crm import contacts, prospects
from tests.e2e.test_phase2_journey import Env, env, settled  # noqa: F401 - env is a fixture

TYPED = "Spoke to Arjun on WhatsApp.\n\nHe wants the  pricing deck <b>by Friday</b>."


def _log_in(page: Page, env: Env, target: str) -> None:  # noqa: F811
    """Sign in through the Zer0 flow over HTTP and hand the session cookie to the browser (the browser's cross-origin
    redirect from the fake issuer ends in chrome-error on this machine); the journey itself runs in the browser."""
    with httpx.Client(base_url=env.base, follow_redirects=False) as c:
        start = c.get("/auth/zer0/start", params={"next": target})
        done = c.get(env.authorize(start.headers["location"]))
        assert done.status_code == 303, done.text
        jar = [{"name": k.name, "value": k.value or "", "url": env.base} for k in c.cookies.jar]
    page.context.add_cookies(jar)  # type: ignore[arg-type]
    page.goto(f"{env.base}{target}")


def _entry_metrics(page: Page, note_id: int) -> dict:  # type: ignore[type-arg]
    return page.locator(f"#fu-note-{note_id} .pre-wrap").evaluate(
        """el => {
            const cs = getComputedStyle(el);
            const line = parseFloat(cs.lineHeight) || parseFloat(cs.fontSize) * 1.2;
            return {ws: cs.whiteSpace, text: el.innerText, height: el.getBoundingClientRect().height, line: line};
        }""")


def test_follow_up_note_keeps_its_line_breaks_in_the_browser(env: Env, ui: Page) -> None:  # noqa: F811
    page = ui
    with get_sessionmaker()() as db:
        p = prospects.create_manual(db, name="Northwind Learning", company="Northwind Learning")
        cid = int(db.get(Prospect, p.id).company_id)
        arjun, _ = contacts.upsert_row(db, full_name="Arjun Mehta", email="arjun@northwind.example", company_id=cid)
        contacts.link(db, arjun.id, "prospect", p.id)
        pid, arjun_id = p.id, arjun.id
        db.commit()

    _log_in(page, env, f"/companies/{cid}")
    expect(page.locator("#follow-ups")).to_be_visible()
    page.locator("#fs-open").click()
    form = page.locator("#fs-new-form")
    note = form.locator("textarea[name='note']")
    note.click()
    lines = TYPED.split("\n")
    for i, line in enumerate(lines):  # typed as a person would, Enter between lines (a blank line in the middle)
        if line:
            note.press_sequentially(line)
        if i < len(lines) - 1:
            note.press("Enter")
    assert note.input_value() == TYPED
    form.locator("select[name='contact']").select_option(str(arjun_id))
    form.locator("label.fs-chip", has_text="WhatsApp").click()
    expect(form.locator("[data-fs-save]")).to_be_enabled()
    form.locator("[data-fs-save]").click()
    expect(page.locator("#toasts")).to_contain_text("Saved")
    settled(page)

    with get_sessionmaker()() as db:
        row = db.scalar(select(FollowUpNote).where(FollowUpNote.prospect_id == pid))
        assert row is not None and row.notes == TYPED  # stored exactly as typed (LF, inner spaces kept)
        note_id = row.id

    for _ in range(2):  # after the htmx swap, then after a full reload
        entry = page.locator(f"#fu-note-{note_id} .pre-wrap")
        expect(entry).to_be_visible()
        m = _entry_metrics(page, note_id)
        assert m["ws"] == "pre-wrap"
        assert m["text"] == TYPED  # line breaks, the blank line and the escaped <b> text all kept
        assert m["height"] > m["line"] * 1.5  # more than one rendered line
        assert page.locator(f"#fu-note-{note_id} b").count() == 0  # the HTML stayed text
        page.reload()
