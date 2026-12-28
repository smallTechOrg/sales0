"""``/metrics`` - the Weekly + Secondary dashboard, funnel, keyword/group yield, cost per relevant
enquiry, manual weekly figures, target overrides and CSV export of every table (read-mostly; the two
POSTs write only ``manual_metrics`` and the ``metrics_target.*`` app_meta keys)."""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from sales0.db.engine import get_db
from sales0.errors import DomainError
from sales0.services.metrics import charts, exports, report, store
from sales0.web.acting import (
    clear_flash,
    get_acting_member_optional,
    pop_flash,
    set_flash,
)
from sales0.web.context import render_page
from sales0.web.envelope import wants_json

router = APIRouter()

SORT_KEYS = {
    "text": lambda k: k.text.lower(), "scanned": lambda k: k.scanned, "relevant": lambda k: k.relevant,
    "pct": lambda k: k.relevant_pct, "prospects": lambda k: k.prospects, "cost": lambda k: k.cost_micros,
    "per_relevant": lambda k: k.cost_per_relevant_micros if k.cost_per_relevant_micros is not None else -1,
}


def _query(weeks: int, mode: str, week: str | None) -> str:
    q = f"weeks={weeks}&mode={mode}"
    return q + (f"&week={week}" if week else "")


def _actor(member) -> str:  # noqa: ANN001
    return (getattr(member, "email", None) or "team") if member is not None else "team"


@router.get("/metrics", response_class=HTMLResponse)
def metrics_page(
    request: Request, db: Session = Depends(get_db), weeks: str | None = None, mode: str | None = None,
    week: str | None = None, sort: str = "scanned", dir: str = "desc",  # noqa: A002
) -> HTMLResponse:
    n, m = report.parse_weeks(weeks), report.parse_mode(mode)
    dash = report.build_dashboard(db, n_weeks=n, mode=m, week_key=week)
    key = SORT_KEYS.get(sort, SORT_KEYS["scanned"])
    desc = dir != "asc"
    keywords = sorted(dash.keywords, key=key, reverse=desc)
    labels = [w.label for w in dash.weeks]
    by_key = {r.key: r for r in dash.weekly}

    def vals(row_key: str) -> list[float | None]:
        return [c.value for c in by_key[row_key].cells]

    charts_html = {
        "weekly": charts.bar_chart("Enquiries added and contacted per week", labels,
                                   [("Enquiries added", vals("enquiries_added")), ("Contacted", vals("enquiries_contacted"))]),
        "trend": charts.line_chart("Scanned posts vs relevant enquiries", labels,
                                   [("Scanned", [float(x) for x in dash.scanned_weekly]),
                                    ("Relevant", [float(w["relevant"]) for w in dash.funnel.weekly])]),
        "funnel": charts.funnel_chart("Funnel: scanned to won", [(s.label, s.count, s.pct_prev) for s in dash.funnel.stages]),
        "cost": charts.line_chart("AI cost per relevant enquiry (USD)", labels,
                                  [("USD", [None if c is None else round(c / 1_000_000, 4) for c in dash.cost.weekly_per_relevant])]),
    }
    flash = pop_flash(request)
    response = render_page(
        request, db, "metrics/page.html",
        {
            "d": dash, "weeks_n": n, "mode": m, "week_choices": report.WEEK_CHOICES, "modes": report.MODE_LABELS,
            "keywords": keywords, "sort": sort, "dir": "desc" if desc else "asc", "charts": charts_html, "flash": flash,
            "q": _query(n, m, week), "manual_keys": [r for r in store.WEEKLY_ROWS if r[2] == "manual"],
            "tables": exports.TABLES, "prune_min_scanned": report.PRUNE_MIN_SCANNED, "prune_min_runs": report.PRUNE_MIN_RUNS, "week_param": week,
            "usd": lambda micros: "-" if micros is None else f"${micros / 1_000_000:.4f}",
        },
    )
    if flash:
        clear_flash(response)
    return response


@router.get("/metrics/export/{name}.csv")
def metrics_csv(
    name: str, db: Session = Depends(get_db), weeks: str | None = None, mode: str | None = None, week: str | None = None
) -> Response:
    if name not in exports.TABLES:
        raise DomainError("not_found", "No such table.", 404)
    dash = report.build_dashboard(db, n_weeks=report.parse_weeks(weeks), mode=report.parse_mode(mode), week_key=week)
    return Response(
        exports.to_csv(dash, name), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="sales0-metrics-{name}.csv"'},
    )


def _back(request: Request, back: str, message: str, kind: str = "ok") -> Response:
    target = back if back.startswith("/metrics") else "/metrics"
    response = RedirectResponse(target, status_code=303)
    set_flash(response, message, kind)
    return response


def _int_or_none(raw: str) -> int | None:
    raw = raw.strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        raise DomainError("value_invalid", "Enter a whole number.", 400) from None


@router.post("/metrics/manual")
def metrics_manual(
    request: Request, db: Session = Depends(get_db), member=Depends(get_acting_member_optional),
    metric: str = Form(...), week: str = Form(...), value: str = Form(""), back: str = Form("/metrics"),
) -> Response:
    try:
        try:
            year_s, week_s = week.upper().split("-W")
            store.set_manual(db, metric, int(year_s), int(week_s), _int_or_none(value), actor=_actor(member))
        except ValueError:
            raise DomainError("week_invalid", "That is not a valid ISO week.", 400) from None
    except DomainError as exc:
        if wants_json(request):
            raise
        return _back(request, back, exc.message, "error")
    return _back(request, back, f"Saved {week} figure.")


@router.post("/metrics/targets")
def metrics_target(
    request: Request, db: Session = Depends(get_db), source: str = Form(...), value: str = Form(""), back: str = Form("/metrics"),
) -> Response:
    try:
        try:
            number = float(value) if value.strip() else None
        except ValueError:
            raise DomainError("value_invalid", "Enter a number.", 400) from None
        store.set_target_override(db, source, number)
    except DomainError as exc:
        if wants_json(request):
            raise
        return _back(request, back, exc.message, "error")
    return _back(request, back, "Target updated." if value.strip() else "Target override removed; the sheet value applies again.")


# ---------------------------------------------------------------------- q24 analytics
@router.get("/metrics/analytics", response_class=HTMLResponse)
def analytics_page(request: Request, db: Session = Depends(get_db), period: str = "90", offering: str = "") -> HTMLResponse:
    from sales0.services import analytics
    from sales0.services import offerings as offerings_service
    from sales0.web import offering_filter
    from sales0.web.context import current_offering_id

    # SMA-32: the page's own offering (an id, or "all") wins over the header's global offering filter
    offering_param, oid = offering_filter.resolve(offering, current_offering_id(request, db))
    rep = analytics.report(db, period=period, offering_id=oid)
    insights, at, by = analytics.stored_insights(db)
    flash = pop_flash(request)
    response = render_page(request, db, "metrics/analytics.html", {
        "r": rep, "periods": analytics.PERIODS, "off_labels": analytics.OFF_LABELS, "insights": insights, "insights_at": at,
        "insights_by": by, "offering_options": offerings_service.list_offerings(db, include_inactive=True), "flash": flash,
        "offering": offering_param,
    })
    if flash:
        clear_flash(response)
    return response


@router.post("/metrics/analytics/insights")
def analytics_insights(request: Request, db: Session = Depends(get_db), member=Depends(get_acting_member_optional)) -> Response:  # noqa: ANN001
    """Ask the AI what worked and what did not (reads follow-ups, drafts, emails, replies and notes); stored for the page."""
    from sales0.services import analytics

    try:
        analytics.generate_insights(db, actor=_actor(member))
    except DomainError as exc:
        db.rollback()
        return _back(request, "/metrics/analytics", exc.message, "error")
    return _back(request, "/metrics/analytics", "The AI read is updated.")


# ---------------------------------------------------------------------- SMA-69 outcomes (the rebuilt Metrics page)
def _outcomes_ctx(request: Request, db: Session, period: str, start: str = "", end: str = "", owner: str = ""
                  ) -> tuple[object, str, str | None, str | None]:
    """(outcomes, the query string that keeps the period, the offering filter's name, a date-range error)."""
    from urllib.parse import urlencode

    from sales0.services.activity import notes, outcomes
    from sales0.web.context import current_offering_id, parse_date

    oid = current_offering_id(request, db)
    owner_id = int(owner) if owner.isdigit() else None  # SMA-274: the company's current owner, for the whole page
    error = None
    if period == outcomes.CUSTOM:  # SMA-144: dates picked from the calendar
        try:
            o = outcomes.build(db, period=period, offering_id=oid, start_date=parse_date(start, label="start date"),
                               end_date=parse_date(end, label="end date"), owner_id=owner_id)
        except DomainError as exc:
            error = exc.message
            o = outcomes.build(db, period=outcomes.PAGE_DEFAULT, offering_id=oid, owner_id=owner_id)
    else:
        o = outcomes.build(db, period=period, offering_id=oid, owner_id=owner_id)
    notes.read_in_background()  # anything typed since the last pass is read for the next load
    name = None
    if oid:
        from sales0.db.models import Offering

        off = db.get(Offering, oid)
        name = off.name if off else None
    params = {"period": o.period}  # type: ignore[attr-defined]
    if o.period == outcomes.CUSTOM:  # type: ignore[attr-defined]
        params.update(start=o.start_date.isoformat(), end=o.end_date.isoformat())  # type: ignore[attr-defined]
    if owner_id is not None:
        params["owner"] = str(owner_id)
    return o, urlencode(params), name, error


def _toplines(db: Session, o: object, owner: str) -> list[object]:
    """SMA-274: the results of both pipelines under the page filters."""
    from sales0.services.activity import topline

    owner_id = int(owner) if owner.isdigit() else None
    return [topline.build(db, o.facts, pipeline=pl, owner_id=owner_id) for pl in topline.PIPELINES]  # type: ignore[attr-defined]


TABS = {"targets": "Targets and activity", "people": "Per person", "sources": "Sources and channels", "closed": "Closed reasons"}


@router.get("/metrics/outcomes", response_class=HTMLResponse)
def outcomes_page(request: Request, db: Session = Depends(get_db), period: str = "", start: str = "", end: str = "",
                  pr_channel: str = "", owner: str = "", by: str = "", tab: str = "targets", bk: str = "Source") -> HTMLResponse:
    from sales0.clock import local_today
    from sales0.config import get_settings
    from sales0.services.activity import credit, member_log, outcomes, topline

    o, q, offering_name, range_error = _outcomes_ctx(request, db, period or outcomes.PAGE_DEFAULT, start, end, owner)
    tls = _toplines(db, o, owner)
    by = by if by in topline.GROUP_BY else ""
    tab = tab if tab in TABS else "targets"
    owner_id = int(owner) if owner.isdigit() else None
    owner_name = next((n for i, n in topline.owner_choices(db) if i == owner_id), None)
    # the weekly activity: the 4 complete weeks ending with the one shown (or the latest complete one)
    tz = get_settings().tz
    shown_last = (o.end - timedelta(seconds=1)).astimezone(tz).date()  # type: ignore[attr-defined]
    latest_mon, _ = outcomes.week_dates(0)
    # the last complete week ending on or before the last day shown
    last_mon = min(shown_last - timedelta(days=6 if shown_last.weekday() == 6 else shown_last.weekday() + 7), latest_mon)
    results = credit.build(db, o.start, o.end, channel=pr_channel)  # type: ignore[attr-defined]
    people = member_log.person_activity(db, o.start, o.end)  # type: ignore[attr-defined]
    if owner_id is not None:  # SMA-274: the owner filter narrows the per-person tab to that person
        results.totals = [r for r in results.totals if r.member_id == owner_id]
        results.by_offering = [(off, [r for r in rows if r.member_id == owner_id]) for off, rows in results.by_offering]
        people.rows = [r for r in people.rows if r.member_id == owner_id]
    if offering_name:
        results.by_offering = [(off, rows) for off, rows in results.by_offering if off == offering_name]
    results.by_offering = [(off, rows) for off, rows in results.by_offering if rows]
    bk = bk if bk in o.breakdowns else "Source"  # type: ignore[attr-defined]
    flash = pop_flash(request)
    response = render_page(request, db, "metrics/outcomes.html", {
        "o": o, "q": q, "low_n": outcomes.LOW_N, "flash": flash,
        "offering_name": offering_name, "range_error": range_error, "custom": outcomes.CUSTOM, "periods": outcomes.PERIODS,
        "weeks": outcomes.week_choices(), "range_start": start if o.period == outcomes.CUSTOM else "",  # type: ignore[attr-defined]
        "range_end": end if o.period == outcomes.CUSTOM else "", "today": local_today(tz),  # type: ignore[attr-defined]
        "sec": secondary_build(db, last_mon), "sec_groups": _secondary_groups(),
        "mail_pending": _mail_pending(db), "reply_pending": _reply_pending(db),
        "people": people, "results": results, "result_channels": credit.CHANNELS, "min_contacted": credit.MIN_CONTACTED,
        # SMA-274: one results table (both pipelines), the owner filter, and the four tabs
        "tls": tls, "by": by, "owners": topline.owner_choices(db), "owner_id": owner_id, "owner_name": owner_name,
        "columns": topline.COLUMNS, "tab": tab, "tabs": TABS, "bk": bk,
        "decks": tls[0].decks,  # type: ignore[attr-defined]
    })
    if flash:
        clear_flash(response)
    return response


def _mail_pending(db: Session) -> list[dict]:
    """SMA-214: emails read from Gmail that a person confirms before they count."""
    from sqlalchemy import select

    from sales0.db.models import Company, TeamMember
    from sales0.services.activity import mail_scan

    rows = mail_scan.pending(db)
    if not rows:
        return []
    names = dict(db.execute(select(Company.id, Company.name).where(Company.id.in_({r.company_id for r in rows if r.company_id}))).tuples().all())
    members = dict(db.execute(select(TeamMember.id, TeamMember.name)).tuples().all())
    return [{"row": r, "company": names.get(r.company_id, "Company"), "member": members.get(r.member_id)} for r in rows]


def _reply_pending(db: Session) -> list[dict]:
    """SMA-223: notes that may say the contact replied, but not clearly: a person decides before they count."""
    from sqlalchemy import select

    from sales0.db.models import Company
    from sales0.services.activity import notes

    rows = notes.unsure_replies(db)
    if not rows:
        return []
    names = dict(db.execute(select(Company.id, Company.name).where(Company.id.in_({r.company_id for r in rows if r.company_id}))).tuples().all())
    texts = {(n.source, n.source_id): n.text for n in notes.gather(db) if any(r.source == n.source and r.source_id == n.source_id for r in rows)}
    return [{"row": r, "company": names.get(r.company_id) if r.company_id else None,
             "text": " ".join((texts.get((r.source, r.source_id)) or "").split())[:280]} for r in rows]


@router.post("/metrics/reply/{event_id}/{decision}")
def reply_decide(request: Request, event_id: int, decision: str, db: Session = Depends(get_db),
                 member=Depends(get_acting_member_optional)) -> Response:  # noqa: ANN001
    from sales0.services.activity import notes

    if decision not in {"yes", "no"}:
        raise DomainError("not_found", "Unknown action.", 404)
    ev = notes.decide_reply(db, event_id, replied=decision == "yes")
    if ev is None:
        return _back(request, "/metrics/outcomes#oc-reply-confirm", "That note is no longer waiting.", "error")
    return _back(request, "/metrics/outcomes#oc-reply-confirm",
                 "Counted as a reply." if decision == "yes" else "Not a reply - it will not be counted.")


@router.post("/metrics/mail/{touch_id}/{decision}")
def mail_decide(request: Request, touch_id: int, decision: str, db: Session = Depends(get_db),
                member=Depends(get_acting_member_optional)) -> Response:  # noqa: ANN001
    from sales0.services.activity import mail_scan

    if decision not in {"count", "ignore"}:
        raise DomainError("not_found", "Unknown action.", 404)
    row = mail_scan.decide(db, touch_id, count=decision == "count", by=_actor(member))
    if row is None:
        return _back(request, "/metrics/outcomes#oc-mail-confirm", "That email is no longer waiting.", "error")
    return _back(request, "/metrics/outcomes#oc-mail-confirm", "Counted." if decision == "count" else "Ignored - it will not be counted.")


@router.get("/metrics/outcomes/drill/{metric}", response_class=HTMLResponse)
def outcomes_drill(request: Request, metric: str, db: Session = Depends(get_db), period: str = "4w", start: str = "",
                   end: str = "") -> Response:
    """The companies and people behind one number (a panel under the tiles; a page of its own without JavaScript)."""
    from sales0.services.activity import outcomes
    from sales0.web.envelope import is_htmx
    from sales0.web.templating import get_templates

    if metric == "none" and is_htmx(request):
        return HTMLResponse("")
    if metric not in outcomes.METRICS:
        raise DomainError("not_found", "That number no longer exists — refresh the page.", 404)
    o, q, _name, _error = _outcomes_ctx(request, db, period, start, end)
    rows = o.drill(metric)  # type: ignore[attr-defined]
    label, _group, source = outcomes.METRICS[metric]
    ctx = {"label": label, "source": source, "rows": rows, "companies": len({f.key for f in rows}), "q": q,
           "period_label": o.period_label,  # type: ignore[attr-defined]
           # SMA-224: a closed company shows the stage it is at now
           "stage_now": outcomes.stage_now(db, (f.company_id for f in rows)) if metric in outcomes.CLOSED_METRICS else None}
    if is_htmx(request):
        return get_templates().TemplateResponse(request, "metrics/_drill.html", ctx)
    return render_page(request, db, "metrics/drill_page.html", ctx)


@router.get("/metrics/outcomes/topline", response_class=HTMLResponse)
def topline_drill(request: Request, db: Session = Depends(get_db), period: str = "", start: str = "", end: str = "",
                  pl: str = "enquiry", owner: str = "", step: str = "", by: str = "", val: str = "", stage: str = "",
                  sort: str = "", desc: str = "") -> Response:
    """SMA-274: the companies behind a results number (or the decks), filtered by current stage, sortable."""
    from urllib.parse import parse_qsl, urlencode

    from sales0.services.activity import outcomes, topline
    from sales0.web.envelope import is_htmx
    from sales0.web.templating import get_templates

    if step == "none" and is_htmx(request):
        return HTMLResponse("")
    if step not in (*topline.STEP_KEYS, *topline.DROPS, "lost", "decks"):
        raise DomainError("not_found", "That number no longer exists — refresh the page.", 404)
    o, q, _name, _error = _outcomes_ctx(request, db, period or outcomes.PAGE_DEFAULT, start, end, owner)
    owner_id = int(owner) if owner.isdigit() else None
    tl = topline.build(db, o.facts, pipeline=pl, owner_id=owner_id)  # type: ignore[attr-defined]
    base, rows = tl.select(step, by=by, val=val, stage=stage, sort=sort, desc=desc == "1")
    pick = urlencode({k: v for k, v in (("pl", tl.pipeline), ("step", step), ("by", by), ("val", val)) if v})
    label = topline.step_label(tl, step)
    if step != "decks":
        label += f" · {topline.PIPELINES[tl.pipeline]}"
    ctx = {"tl": tl, "q": q, "step": step, "label": label + (f" · {val}" if val else ""),
           "base": base, "rows": rows, "stages": sorted({r.stage for r in base}), "stage": stage, "sort": sort, "desc": desc == "1",
           "pick": pick, "hidden": parse_qsl(q + "&" + pick), "sorts": topline.SORTS, "period_label": o.period_label}  # type: ignore[attr-defined]
    if is_htmx(request):
        return get_templates().TemplateResponse(request, "metrics/_topline_drill.html", ctx)
    return render_page(request, db, "metrics/topline_page.html", ctx)


@router.post("/metrics/outcomes/targets")
def outcomes_target(
    request: Request, db: Session = Depends(get_db), key: str = Form(...), value: str = Form(""), back: str = Form("/metrics/outcomes"),
) -> Response:
    from sales0.services.activity import outcomes

    back = back if back.startswith("/metrics/outcomes") else "/metrics/outcomes"
    try:
        try:
            number = float(value) if value.strip() else None
        except ValueError:
            raise DomainError("value_invalid", "Enter a number.", 400) from None
        outcomes.set_target(db, key, number)
    except DomainError as exc:
        if wants_json(request):
            raise
        return _back(request, back, exc.message, "error")
    return _back(request, back, "Target saved." if value.strip() else "Target removed.")


# ---------------------------------------------------------------------- SMA-145 secondary (activity) metrics
def secondary_build(db: Session, last_monday):  # type: ignore[no-untyped-def]
    """SMA-274: the weekly activity, the last 4 complete weeks ending with ``last_monday``'s week."""
    from sales0.services.activity import secondary

    return secondary.build(db, n_weeks=4, last_monday=last_monday)


def _secondary_groups() -> tuple[str, ...]:
    from sales0.services.activity import secondary

    return secondary.GROUPS


def _secondary_choices() -> tuple[int, ...]:
    from sales0.services.activity import secondary

    return secondary.WEEK_CHOICES


@router.post("/metrics/outcomes/secondary-targets")
def secondary_target(
    request: Request, db: Session = Depends(get_db), key: str = Form(...), value: str = Form(""), back: str = Form("/metrics/outcomes"),
) -> Response:
    from sales0.services.activity import secondary

    back = back if back.startswith("/metrics/outcomes") else "/metrics/outcomes"
    try:
        try:
            number = float(value) if value.strip() else None
        except ValueError:
            raise DomainError("value_invalid", "Enter a number.", 400) from None
        secondary.set_target(db, key, number)
    except DomainError as exc:
        if wants_json(request):
            raise
        return _back(request, back, exc.message, "error")
    return _back(request, back + "#oc-secondary", "Target saved." if value.strip() else "Target removed.")
