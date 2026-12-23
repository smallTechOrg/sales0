"""Operator CLI: ``uv run python -m sales0.cli check-llm`` and ``... check-browser``."""

from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sales0.config import Settings
    from sales0.scraper.browser import BrowserChoice

# CLI ``type=`` labels (architecture.md -> LLM layer). Most specific class first.
_ERROR_LABELS: tuple[tuple[str, str], ...] = (
    ("LLMAuthError", "auth"),
    ("LLMModelNotFound", "model-not-found"),
    ("LLMTransientError", "transient"),
    ("LLMBadResponse", "bad-response"),
)


def error_label(exc: Exception) -> str:
    """The ``LLM ERROR type=<label>`` value for an adapter error."""
    from sales0.llm import errors

    for class_name, label in _ERROR_LABELS:
        if isinstance(exc, getattr(errors, class_name)):
            return label
    return "bad-response"


def _check_llm(record: bool = False) -> int:
    """One tiny real call to the provider in use. ``record``: through the app's own AI check (the Health page's
    button), so it lands in ``llm_calls`` like any other call and shows on the Costs page."""
    from pydantic import ValidationError

    from sales0.config import get_settings

    try:
        settings = get_settings()
    except ValidationError as exc:
        print(f"LLM ERROR invalid configuration: {exc.error_count()} error(s) — see .env.example", file=sys.stderr)
        return 1

    from sales0.llm import LLMError, build_client, provider
    from sales0.logging import configure_logging

    # Logs go to stderr so stdout carries only the result line.
    configure_logging(settings, stream=sys.stderr)
    cfg = provider.current()  # router0 from SALES0_LLM_* (the server refuses to start without its key)
    if record:
        return _check_llm_recorded(cfg, settings)
    try:
        response = build_client(cfg).ping()
    except LLMError as exc:
        print(f"LLM ERROR type={error_label(exc)} {exc.message}", file=sys.stderr)
        return 1
    print(
        f"LLM OK {'provider=openai ' if cfg.provider == 'openai' else ''}model={cfg.model or settings.llm_model} "
        f"input_tokens={response.input_tokens} output_tokens={response.output_tokens}"
    )
    return 0


def _check_llm_recorded(cfg, settings) -> int:  # type: ignore[no-untyped-def]
    from sqlalchemy import select

    from sales0.db.engine import session_scope
    from sales0.db.models import LlmCall
    from sales0.services import ai_status

    with session_scope() as db:
        ai_status.check_now(db)
        row = db.execute(select(LlmCall).where(LlmCall.feature == "ping").order_by(LlmCall.id.desc()).limit(1)).scalar_one_or_none()
        if row is None or row.status != "ok":
            print(f"LLM ERROR recorded status={getattr(row, 'status', None)} error_type={getattr(row, 'error_type', None)}", file=sys.stderr)
            return 1
        print(
            f"LLM OK recorded llm_calls.id={row.id} {'provider=openai ' if cfg.provider == 'openai' else ''}"
            f"host={cfg.label} model={row.model} input_tokens={row.input_tokens} output_tokens={row.output_tokens} "
            f"cost_usd_micros={row.cost_usd_micros}"
        )
    return 0


# ----------------------------------------------------------------------------- check-browser
CHECK_BROWSER_TIMEOUT_S = 60.0


@dataclass(frozen=True)
class BrowserProbe:
    """What a headless launch on a throwaway profile reports (about:blank only)."""

    product: str  # CDP Browser.getVersion ``product``, e.g. "Chrome/156.0.8078.48"
    user_agent: str  # navigator.userAgent
    webdriver: bool  # navigator.webdriver
    page_url: str  # the only page's URL (always about:blank)


def probe_browser(settings: Settings, choice: BrowserChoice) -> BrowserProbe:
    """Launch ``choice`` HEADLESS on a temp profile (never ``data/``), read the version over
    CDP plus the UA and webdriver flag on ``about:blank``, close, delete the profile.

    Never navigates: the persistent context's initial ``about:blank`` tab is the only page.
    Raises ``BrowserUnavailable`` when the browser cannot start.
    """
    from sales0.scraper.browser import first_page, launch_options, launch_persistent

    with tempfile.TemporaryDirectory(prefix="sales0-check-browser-") as tmp:
        options = launch_options(settings, choice, headless=True)
        options["user_data_dir"] = tmp
        with launch_persistent(options, choice) as context:
            page = first_page(context)
            cdp = context.new_cdp_session(page)
            try:
                product = str(cdp.send("Browser.getVersion").get("product", ""))
            finally:
                cdp.detach()
            user_agent = str(page.evaluate("() => navigator.userAgent"))
            webdriver = bool(page.evaluate("() => navigator.webdriver === true"))
            return BrowserProbe(product=product, user_agent=user_agent, webdriver=webdriver, page_url=page.url)


def version_from_product(product: str) -> str:
    """``Chrome/156.0.8078.48`` (or ``HeadlessChrome/…``) -> ``156.0.8078.48``."""
    return product.rsplit("/", 1)[-1].strip() if "/" in product else product.strip()


def automation_tell(probe: BrowserProbe) -> str | None:
    """Why the browser looks automated, or None."""
    if probe.webdriver:
        return "navigator.webdriver is true"
    if "HeadlessChrome" in probe.user_agent:
        return "the User-Agent contains HeadlessChrome"
    return None


def _kill_descendants(pid: int) -> None:
    """SIGKILL every descendant of ``pid`` (the Playwright driver and the browser it spawned)."""
    try:
        out = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True, timeout=5, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return
    for line in out.split():
        if line.isdigit():
            child = int(line)
            _kill_descendants(child)
            try:
                os.kill(child, signal.SIGKILL)
            except OSError:
                pass


class Watchdog:
    """Calls ``on_fire`` once if not cancelled within ``timeout_s`` (a daemon timer thread)."""

    def __init__(self, timeout_s: float, on_fire: Callable[[], None]) -> None:
        self.fired = False
        self._on_fire = on_fire
        self._timer = threading.Timer(timeout_s, self._fire)
        self._timer.daemon = True

    def _fire(self) -> None:
        self.fired = True
        self._on_fire()

    def __enter__(self) -> Watchdog:
        self._timer.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._timer.cancel()


def _timeout_exit(timeout_s: float) -> None:
    print(
        f"browser ERROR type=timeout the browser did not answer within {timeout_s:.0f} s — "
        "quit any sales0 browser window and try again",
        file=sys.stderr,
        flush=True,
    )
    _kill_descendants(os.getpid())
    os._exit(1)


def check_browser(
    settings: Settings,
    *,
    probe: Callable[[Settings, BrowserChoice], BrowserProbe] | None = None,
    timeout_s: float = CHECK_BROWSER_TIMEOUT_S,
    on_timeout: Callable[[], None] | None = None,
) -> int:
    """Resolve the browser and smoke-launch it headless; print ONE result line."""
    from sales0.scraper.browser import resolve_browser
    from sales0.scraper.errors import BrowserUnavailable

    run_probe = probe or probe_browser
    with Watchdog(timeout_s, on_timeout or (lambda: _timeout_exit(timeout_s))):
        try:
            choice = resolve_browser(settings)
        except BrowserUnavailable as exc:
            print(f"browser ERROR type=chrome-not-found {exc}", file=sys.stderr)
            return 1
        try:
            result = run_probe(settings, choice)
        except Exception as exc:  # noqa: BLE001 — every launch failure is reported, not raised
            message = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
            print(f"browser ERROR type=launch-failed {message}", file=sys.stderr)
            return 1
    tell = automation_tell(result)
    if tell is not None:
        print(f"browser ERROR type=automation-tell {tell} (channel={choice.channel})", file=sys.stderr)
        return 1
    line = f"browser OK channel={choice.channel} version={version_from_product(result.product) or choice.version}"
    if choice.note:
        line += f" ({choice.note})"
    print(line)
    return 0


def _check_browser() -> int:
    from pydantic import ValidationError

    from sales0.config import get_settings

    try:
        settings = get_settings()
    except ValidationError as exc:
        print(
            f"browser ERROR type=launch-failed invalid configuration: {exc.error_count()} error(s) — see .env.example",
            file=sys.stderr,
        )
        return 1

    from sales0.logging import configure_logging

    configure_logging(settings, stream=sys.stderr)  # stdout carries only the result line
    return check_browser(settings)


# ----------------------------------------------------------------------------- sync-sheets
NOT_MIGRATED = "database is not migrated: run alembic upgrade head"
CRM_COUNT_TABLES = (
    "enquiries", "companies", "contacts", "prospects", "leads", "clients", "follow_ups", "flags",
    "timeline_events", "competitors", "channel_groups", "sheet_sources", "sheet_metrics", "sheet_metric_weeks",
)


def sync_sheets(
    settings: Settings, *, dry_run: bool, tab: str | None, source: object | None = None, memory: bool = False,
    allow_mass_removal: bool = False,
) -> int:
    """Read-only Google Sheet sync; prints per-tab COUNTS only (never cell content).

    Default repository: a registered one if any, else the CRM ``SqlSheetRepository`` (the DB must be at
    head, exit 3 otherwise). ``memory=True`` forces the in-memory repository (nothing persisted, no DB).
    """
    from sales0.services.sheetsync import (
        InMemorySheetRepository,
        SheetFetcher,
        SyncEngine,
        get_repository,
        make_client,
        tabs_from_settings,
    )

    tabs = tabs_from_settings(settings)
    note = ""
    if memory:
        repo = InMemorySheetRepository()
        note = " (--memory: in-memory, nothing is persisted)"
    else:
        from sales0.db.migrate_check import DatabaseNotAtHead, assert_at_head
        from sales0.services.sheetsync import sql_repository

        repo = get_repository()
        if repo is None:
            sql_repository.install()
            repo = get_repository()
        if isinstance(repo, sql_repository.SqlSheetRepository):
            try:
                assert_at_head()
            except DatabaseNotAtHead:
                print(f"sync-sheets ERROR {NOT_MIGRATED}", file=sys.stderr)
                return 3
        if repo is None:  # pragma: no cover - install() always registers
            repo = InMemorySheetRepository()
            note = " (no CRM repository registered: in-memory, nothing is persisted)"
    fetcher = None
    if source is None:
        fetcher = SheetFetcher(
            make_client(timeout_s=settings.sheet_fetch_timeout_s),
            retries=settings.sheet_fetch_retries,
            max_bytes=settings.sheet_fetch_max_bytes,
        )
        source = fetcher
    from datetime import datetime

    engine = SyncEngine(
        source, repo, tabs, today=lambda: datetime.now(settings.tz).date(), allow_mass_removal=allow_mass_removal  # type: ignore[arg-type]
    )
    try:
        report = engine.run(dry_run=dry_run, only_tab=tab)
    except KeyError:
        print(f"sync-sheets ERROR unknown tab {tab!r}; known: {', '.join(t.name for t in tabs)}", file=sys.stderr)
        return 2
    finally:
        if fetcher is not None:
            fetcher.close()
    print(f"sync-sheets {'DRY-RUN' if dry_run else 'APPLY'}{note}")
    for line in report.summary_lines():
        print(line)
    return 0 if report.ok else 1


def _sync_sheets(dry_run: bool, tab: str | None, memory: bool = False, allow_mass_removal: bool = False) -> int:
    from pydantic import ValidationError

    from sales0.config import get_settings

    try:
        settings = get_settings()
    except ValidationError as exc:
        print(f"sync-sheets ERROR invalid configuration: {exc.error_count()} error(s)", file=sys.stderr)
        return 1
    return sync_sheets(settings, dry_run=dry_run, tab=tab, memory=memory, allow_mass_removal=allow_mass_removal)


def crm_counts() -> int:
    """One line of ``table=rowcount`` pairs for the CRM tables that exist. Counts only."""
    from sqlalchemy import inspect, text

    from sales0.db.engine import get_engine
    from sales0.db.migrate_check import DatabaseNotAtHead, assert_at_head

    engine = get_engine()
    try:
        assert_at_head(engine)
    except DatabaseNotAtHead:
        print(f"crm-counts ERROR {NOT_MIGRATED}", file=sys.stderr)
        return 3
    existing = set(inspect(engine).get_table_names())
    parts = []
    with engine.connect() as conn:
        for name in CRM_COUNT_TABLES:
            if name in existing:
                parts.append(f"{name}={conn.execute(text(f'SELECT count(*) FROM {name}')).scalar_one()}")
    print(" ".join(parts))
    return 0


def _eval_triage() -> int:
    from sales0.eval_triage import format_report, meets_targets, run_eval
    from sales0.logging import configure_logging
    from sales0.config import get_settings

    configure_logging(get_settings(), stream=sys.stderr)
    preds, metrics = run_eval()
    print(format_report(preds, metrics))
    return 0 if meets_targets(metrics) else 3


def _env_docs(check: str | None, write: str | None) -> int:
    from pathlib import Path

    from sales0 import envdocs

    if missing := envdocs.missing_help():
        print(f"env-docs: no help text for {', '.join(missing)} (add to sales0/envdocs.py HELP)", file=sys.stderr)
        return 1
    try:
        if check:
            if envdocs.is_current(Path(check)):
                print(f"{check}: env-docs block is up to date")
                return 0
            print(f"{check}: env-docs block is stale; run `uv run python -m sales0.cli env-docs --write {check}`", file=sys.stderr)
            return 1
        if write:
            changed = envdocs.write_block(Path(write))
            print(f"{write}: {'updated' if changed else 'already up to date'}")
            return 0
    except (OSError, ValueError) as exc:
        print(f"env-docs: {exc}", file=sys.stderr)
        return 1
    print(envdocs.render_table())
    return 0


def _rotate_secret_key() -> int:
    """``sales0 rotate-secret-key``: re-encrypt every stored secret with SALES0_SECRET_KEY (counts only)."""
    from pydantic import ValidationError

    from sales0.config import get_settings

    try:
        settings = get_settings()
    except ValidationError as exc:
        print(f"rotate-secret-key: invalid configuration: {exc.error_count()} error(s)", file=sys.stderr)
        return 2
    if settings.secret_key_previous is None:
        print(
            "rotate-secret-key: SALES0_SECRET_KEY_PREVIOUS is not set; set it to the OLD key and SALES0_SECRET_KEY to "
            "the new one (docs/deploy.md 'Rotating SALES0_SECRET_KEY').",
            file=sys.stderr,
        )
        return 2
    from sales0.db.engine import get_engine, session_scope
    from sales0.db.migrate_check import DatabaseNotAtHead, assert_at_head
    from sales0.logging import configure_logging
    from sales0.services.team.key_rotation import reencrypt_all

    configure_logging(settings, stream=sys.stderr)
    try:
        assert_at_head(get_engine())
    except DatabaseNotAtHead:
        print(f"rotate-secret-key ERROR {NOT_MIGRATED}", file=sys.stderr)
        return 3
    with session_scope() as db:
        report = reencrypt_all(db, settings)
    for name, c in report.columns.items():
        print(
            f"{name}: rotated={c.rotated} already_current={c.current} undecryptable={c.undecryptable} "
            f"changed_concurrently={c.changed}"
        )
    if report.undecryptable:
        print(
            f"rotate-secret-key: {report.undecryptable} value(s) open with neither key and were left as-is "
            "(those members reconnect).",
            file=sys.stderr,
        )
        return 1
    print("rotate-secret-key: done; once every instance runs the new key, remove SALES0_SECRET_KEY_PREVIOUS.")
    return 0


def _worker(connect: bool) -> int:
    """``sales0 worker``: poll the hosted app for queued runs; ``--connect``: log in to LinkedIn on this laptop."""
    from pydantic import ValidationError

    from sales0.config import get_settings

    try:
        settings = get_settings()
    except ValidationError as exc:
        print(f"sales0 worker: invalid configuration: {exc.error_count()} error(s) - see .env.example", file=sys.stderr)
        return 2
    from sales0.logging import configure_logging

    configure_logging(settings, stream=sys.stderr)
    if connect:
        from sales0.scraper.connect import connect_interactive

        print("A Chrome window opens on LinkedIn: log in and finish 2FA. It closes by itself afterwards.")
        result = connect_interactive(settings, lambda _elapsed: None, lambda: False)
        print("LinkedIn connected on this laptop." if result.connected else f"Not connected: {result.detail or result.reason}")
        return 0 if result.connected else 1
    from sales0.worker.runner import run_worker

    return run_worker(settings)


def _push_data(source: str, dry_run: bool) -> int:
    """``sales0 push-data``: copy a local SQLite database into the hosted app through the worker API (idempotent)."""
    from pathlib import Path
    from urllib.parse import urlsplit

    from sales0.config import get_settings
    from sales0.worker.client import WorkerApiError

    settings = get_settings()
    client = None
    if not dry_run:
        if not settings.worker_server_url or settings.worker_token is None:
            print("sales0 push-data: set SALES0_WORKER_SERVER_URL and SALES0_WORKER_TOKEN (see docs/deploy.md), or use --dry-run.", file=sys.stderr)
            return 2
        parts = urlsplit(settings.worker_server_url)
        if parts.scheme != "https" and (parts.hostname or "") not in ("127.0.0.1", "localhost", "::1"):
            print("sales0 push-data: SALES0_WORKER_SERVER_URL must be https:// (the bearer token would travel in clear text).", file=sys.stderr)
            return 2
        from sales0.worker.client import WorkerClient

        client = WorkerClient(settings.worker_server_url, settings.worker_token_value or "")
    from sales0.worker.push_data import push

    try:
        return 0 if push(Path(source).expanduser(), client, dry_run=dry_run) else 1
    except (FileNotFoundError, WorkerApiError) as exc:
        print(f"sales0 push-data: {exc}", file=sys.stderr)
        return 1


def _pull_data(out: str, server_url: str | None, token: str | None, tables: str | None, force: bool) -> int:
    """``sales0 pull-data``: copy the hosted database (read-only) into a fresh local SQLite file."""
    from pathlib import Path
    from urllib.parse import urlsplit

    from sales0.config import get_settings
    from sales0.worker.client import ServerUnavailable, WorkerApiError, WorkerClient
    from sales0.worker.pull_data import ADMIN_EMAIL, PORT, PullError, pull

    settings = get_settings()
    url = server_url or settings.worker_server_url
    secret = token or settings.worker_token_value
    if not url or not secret:
        print("sales0 pull-data: set SALES0_WORKER_SERVER_URL and SALES0_WORKER_TOKEN (or --server-url / --token), see docs/deploy.md.", file=sys.stderr)
        return 2
    parts = urlsplit(url)
    if parts.scheme != "https" and (parts.hostname or "") not in ("127.0.0.1", "localhost", "::1"):
        print("sales0 pull-data: the server URL must be https:// (the bearer token would travel in clear text).", file=sys.stderr)
        return 2
    wanted = [t.strip() for t in tables.split(",") if t.strip()] if tables else None
    client = WorkerClient(url, secret, outage_budget_s=300.0)
    try:
        result = pull(client, Path(out), tables=wanted, force=force)
    except (PullError, WorkerApiError, ServerUnavailable) as exc:
        print(f"sales0 pull-data: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()
    print(f"\nWrote {result.db_path}")
    print("WARNING: this file contains real personal data (names, profiles, messages). Keep it on this laptop; never commit or share it.")
    print(f"Local use only: the app runs in open mode on 127.0.0.1 (no login); data that belonged to members is under {ADMIN_EMAIL}.")
    if result.run_script:
        print(f"Start the app on http://127.0.0.1:{PORT} (scheduler off, fake LinkedIn, no email):\n  {result.run_script}")
    return 0


SCRAPER0_CHECK_MAX_POSTS = 10
SCRAPER0_NO_ACCOUNT = object()  # ``resolve_target``'s answer for an unknown --account id (distinct from "no email")
_SCRAPER0_LOGIN = "run `uv run scraper0 agent login linkedin-com` on that machine"


def scraper0_runner_line(runner: object | None, *, now: datetime, tz: tzinfo) -> tuple[str, bool]:
    """One status line for a ``RunnerInfo`` (``None`` = no runner for the email) and whether reads may be sent.

    The wording is Setup's Check scraper0 line (``scraper0_status.word_runner``), naming "that machine" instead of
    the email; a runner whose page loads today are used up is not ready either."""
    from sales0.services import scraper0_status

    if runner is None:
        return scraper0_status.not_paired_line("this account's email"), False
    status = scraper0_status.word_runner(runner, "that machine", now, tz=tz)  # type: ignore[arg-type]
    if status.state != "ok":
        return status.line, False
    today, cap = status.page_loads_today, status.page_loads_cap
    if today is not None and cap is not None and today >= cap:
        return f"{status.line} · daily page-load budget used up", False
    return status.line, True


def scraper0_check(
    settings: Settings,
    account_id: int,
    *,
    keyword: str | None = None,
    profile: str | None = None,
    company: str | None = None,
    max_posts: int = SCRAPER0_CHECK_MAX_POSTS,
    client: object | None = None,
    resolve_target: Callable[[int], object | None] | None = None,
    known_refs: Callable[[list[str]], set[str]] | None = None,
    now: datetime | None = None,
    sleep: Callable[[float], None] | None = None,
) -> int:
    """``scraper0-check``: the runner line from ``GET /v1/runners``, then at most ONE small read, counts only.

    Never writes (no DB write, no cool-down noted, no triage, no short-link HEAD); never prints the key, the email or
    post text. Exit 0 ready / read ok, 1 not ready / read stopped, 2 configuration. ``client`` / ``resolve_target`` /
    ``known_refs`` / ``sleep`` are test seams; by default the client comes from ``read_backend.scraper0_client`` and the target and
    the already-seen refs from a read-only database session."""
    from sales0.scraper.scraper0_client import Scraper0Error

    if sum(v is not None for v in (keyword, profile, company)) > 1:
        print("scraper0-check: give at most one of --keyword, --profile, --company", file=sys.stderr)
        return 2
    if not settings.scraper0_configured:
        print("scraper0-check: scraper0 is not configured (SALES0_SCRAPER0_BASE_URL, SALES0_SCRAPER0_API_KEY)", file=sys.stderr)
        return 2
    target = (resolve_target or _scraper0_target_from_db)(account_id)
    if target is SCRAPER0_NO_ACCOUNT:
        print(f"scraper0-check: no LinkedIn account {account_id} (see Setup -> LinkedIn accounts)", file=sys.stderr)
        return 2
    if target is None:
        print(
            f"scraper0-check: account {account_id} has no scraper0 email (set it in Setup, or give the account an owner with an email)",
            file=sys.stderr,
        )
        return 2
    if client is None:
        from sales0.services import read_backend

        client = read_backend.scraper0_client(settings)
    try:
        try:
            runner = client.find_runner(target.run_as)  # type: ignore[attr-defined]
        except Scraper0Error as exc:
            print(f"scraper0-check: {exc.message}", file=sys.stderr)
            return 1
        line, ready = scraper0_runner_line(runner, now=now or datetime.now(UTC), tz=settings.tz)
        print(line)
        if not ready:
            return 1
        if keyword is None and profile is None and company is None:
            return 0
        return _scraper0_one_read(
            settings, target, client, keyword=keyword, profile=profile, company=company, max_posts=max_posts,
            known_refs=known_refs or _seen_refs_from_db, sleep=sleep,
        )
    finally:
        client.close()  # type: ignore[attr-defined]


def _scraper0_one_read(  # type: ignore[no-untyped-def]
    settings: Settings, target, client, *, keyword, profile, company, max_posts: int, known_refs, sleep
) -> int:
    """ONE scraper0 call through ``Scraper0Searcher`` with a one-page-load budget: one pass, no variants."""
    from sales0.scraper.errors import AccountSafetyStop, BackendUnavailable, ScrapeError, SessionMissing
    from sales0.scraper.scraper0_backend import Scraper0Searcher

    one_pass = settings.model_copy(update={
        "scrape_variants": False,
        "scrape_max_passes_per_keyword": 1,
        "scrape_date_filters": tuple(settings.scrape_date_filters)[:1] or ("past-week",),
    })
    max_posts = max(1, min(max_posts, 80))
    try:
        extra = {"sleep": sleep} if sleep is not None else {}
        with Scraper0Searcher(one_pass, target, client=client, page_load_budget=1, **extra) as searcher:
            try:
                if company is not None:
                    page = searcher.read_company_page(company)
                    print(f"company_page_text '{company}': text {len(page.text)} chars · page loads {searcher.page_loads}")
                    return 0
                if keyword is not None:
                    label, result = f"search_posts '{keyword}'", searcher.scan(keyword, max_posts)
                else:
                    label, result = f"recent_activity '{profile}'", searcher.scan_profile(profile, max_posts)
            except (AccountSafetyStop, BackendUnavailable, ScrapeError, SessionMissing) as exc:
                print(_without_email(_scraper0_stop_line(exc, searcher.page_loads), target))
                return 1
    except ValueError as exc:
        print(f"scraper0-check: {exc}", file=sys.stderr)
        return 2
    except (BackendUnavailable, SessionMissing, AccountSafetyStop) as exc:
        print(_without_email(_scraper0_stop_line(exc, 0), target))
        return 1
    refs = [p.source_ref for p in result.posts if p.source_ref]
    new = len(set(refs) - known_refs(refs))
    print(
        f"{label}: posts {len(result.posts)} · new to sales0 {new} · page loads {result.page_loads or searcher.page_loads}"
        f" · stop {result.stop_reason}"
    )
    return 0


def _without_email(line: str, target) -> str:  # type: ignore[no-untyped-def]
    """``line`` with the account's scraper0 email replaced by "LinkedIn account <id>" (scraper0-check never prints
    the email; the run-ending wording names it, e.g. "<email>'s scraper0 runner is offline")."""
    run_as = getattr(target, "run_as", "") or ""
    if not run_as:
        return line
    return re.sub(re.escape(run_as), f"LinkedIn account {getattr(target, 'account_id', '?')}", line, flags=re.IGNORECASE)


def _scraper0_stop_line(exc: Exception, page_loads: int) -> str:
    from sales0.scraper.errors import AccountSafetyStop, BackendUnavailable, SessionMissing

    if isinstance(exc, AccountSafetyStop):
        partial = getattr(exc, "partial", None)
        kept = len(partial.posts) if partial is not None else 0
        return f"Read stopped: LinkedIn safety stop '{exc.kind}' (posts read before it {kept}) · page loads {page_loads}"
    if isinstance(exc, SessionMissing):
        return f"Read stopped: LinkedIn signed out - {_SCRAPER0_LOGIN}"
    if isinstance(exc, BackendUnavailable):
        return f"Read stopped: {exc.message}"
    return f"Read failed: {str(exc)[:300]} · page loads {page_loads}"


def _scraper0_target_from_db(account_id: int):  # type: ignore[no-untyped-def]
    """The account's ``Scraper0Target`` (None: no scraper0 email; ``SCRAPER0_NO_ACCOUNT``: no such account) from a
    session that is rolled back (never commits)."""
    from sales0.db.engine import get_sessionmaker
    from sales0.db.models import LinkedInAccount
    from sales0.services import read_backend

    db = get_sessionmaker()()
    try:
        if db.get(LinkedInAccount, account_id) is None:
            return SCRAPER0_NO_ACCOUNT
        return read_backend.scraper0_target(db, account_id)
    finally:
        db.rollback()
        db.close()


def _seen_refs_from_db(refs: list[str]) -> set[str]:
    """The ``source_ref``s among ``refs`` already in ``seen_posts`` (read-only)."""
    if not refs:
        return set()
    from sqlalchemy import select

    from sales0.db.engine import get_sessionmaker
    from sales0.db.models import SeenPost

    db = get_sessionmaker()()
    try:
        return set(db.scalars(select(SeenPost.source_ref).where(SeenPost.source_ref.in_(refs))))
    finally:
        db.rollback()
        db.close()


def _scraper0_check(account_id: int, keyword: str | None, profile: str | None, company: str | None, max_posts: int) -> int:
    from pydantic import ValidationError

    from sales0.config import get_settings

    try:
        settings = get_settings()
    except ValidationError as exc:
        print(f"scraper0-check: invalid configuration: {exc.error_count()} error(s) - see .env.example", file=sys.stderr)
        return 2
    from sales0.db.engine import get_engine
    from sales0.db.migrate_check import DatabaseNotAtHead, assert_at_head
    from sales0.logging import configure_logging

    configure_logging(settings, stream=sys.stderr)
    try:
        assert_at_head(get_engine())
    except DatabaseNotAtHead:
        print(f"scraper0-check ERROR {NOT_MIGRATED}", file=sys.stderr)
        return 3
    return scraper0_check(settings, account_id, keyword=keyword, profile=profile, company=company, max_posts=max_posts)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m sales0.cli", description="sales0 operator commands")
    sub = parser.add_subparsers(dest="command", required=True)
    cl = sub.add_parser("check-llm", help="One real call to the AI provider in use to prove the key and model are alive")
    cl.add_argument("--record", action="store_true",
                    help="Record it in llm_calls like the Health page's AI check (needs the database)")
    sub.add_parser(
        "check-browser",
        help="Launch the configured browser headless on a throwaway profile (about:blank only) and report it",
    )
    sub.add_parser("google-auth", help="Operator check: sign in to Google (browser consent) and store a local token file")
    sub.add_parser("gmail-check", help="Draft to yourself with a PDF, fetch it, delete it; never sends")
    send = sub.add_parser("gmail-send-test", help="Send ONE labelled test email to your own address")
    send.add_argument("--yes-send", action="store_true", help="Required: actually send the test email")
    send.add_argument("--allow-external", action="store_true", help="dangerous")
    send.add_argument("--to", default=None, help=argparse.SUPPRESS)
    ss = sub.add_parser("sync-sheets", help="Read-only sync of the Google Sheets (prints per-tab counts only)")
    ss.add_argument("--dry-run", action="store_true", help="compute the diff report without applying it")
    ss.add_argument("--tab", default=None, help="sync only this tab (e.g. 'Active Enquiries')")
    ss.add_argument("--memory", action="store_true", help="use an in-memory repository: no database needed, nothing persisted")
    ss.add_argument(
        "--allow-mass-removal", action="store_true",
        help="apply a removal the safety guard blocked (more than half of a tab's rows gone, or an empty tab); rows are only hidden, never deleted",
    )
    sub.add_parser("crm-counts", help="Print the row count of each CRM table (counts only)")
    sub.add_parser(
        "eval-triage",
        help="Run the real triage over the team's real Google Sheets (fetched at runtime) and print precision/recall",
    )
    wk = sub.add_parser("worker", help="Hosted mode: run the laptop worker that scrapes LinkedIn for the hosted app")
    wk.add_argument("--connect", action="store_true", help="log in to LinkedIn in this laptop's sales0 Chrome profile, then exit")
    pd = sub.add_parser("push-data", help="Hosted mode: copy a local SQLite database (read-only) into the hosted app's database")
    pd.add_argument("--source", required=True, metavar="SQLITE_FILE", help="e.g. data/sales0.db (copied first; never modified)")
    pd.add_argument("--dry-run", action="store_true", help="print the per-table row counts and send nothing")
    pl = sub.add_parser("pull-data", help="Copy the hosted database (read-only, no secrets) into a fresh LOCAL SQLite file to work on real data")
    pl.add_argument("--out", default="data/pulled/sales0.db", metavar="SQLITE_FILE", help="new file to create (default data/pulled/sales0.db)")
    pl.add_argument("--server-url", default=None, help="default: SALES0_WORKER_SERVER_URL")
    pl.add_argument("--token", default=None, help="default: SALES0_WORKER_TOKEN (prefer the env var; flags land in shell history)")
    pl.add_argument("--tables", default=None, help="comma-separated subset of tables (default: all exportable tables)")
    pl.add_argument("--force", action="store_true", help="replace an existing --out file")
    ed = sub.add_parser("env-docs", help="Print the Markdown table of every SALES0_* setting (or check/rewrite a README block)")
    mode = ed.add_mutually_exclusive_group()
    mode.add_argument("--check", metavar="FILE", default=None, help="exit 1 if FILE's env-docs block is out of date")
    mode.add_argument("--write", metavar="FILE", default=None, help="rewrite FILE's block between the env-docs markers")
    sub.add_parser(
        "rotate-secret-key",
        help="Re-encrypt stored Gmail tokens, LinkedIn sessions and the AI key with SALES0_SECRET_KEY "
        "(needs SALES0_SECRET_KEY_PREVIOUS = the old key; prints counts only)",
    )
    sc = sub.add_parser(
        "scraper0-check",
        help="Live check of an account's scraper0 runner (GET /v1/runners), optionally ONE small read; counts only, never a write",
    )
    sc.add_argument("--account", type=int, required=True, metavar="ID", help="the LinkedIn account id (Setup -> LinkedIn accounts)")
    one = sc.add_mutually_exclusive_group()
    one.add_argument("--keyword", default=None, metavar="PHRASE", help="one search_posts pass for this phrase (one page load)")
    one.add_argument("--profile", default=None, metavar="SLUG", help="one recent_activity read, e.g. in/<handle> or company/<slug>")
    one.add_argument("--company", default=None, metavar="SLUG", help="one company_page_text read, e.g. company/<slug>")
    sc.add_argument("--max-posts", type=int, default=SCRAPER0_CHECK_MAX_POSTS,
                    help=f"posts to read at most (default {SCRAPER0_CHECK_MAX_POSTS}, capped at 80)")
    args = parser.parse_args(argv)
    if args.command == "scraper0-check":
        return _scraper0_check(args.account, args.keyword, args.profile, args.company, args.max_posts)
    if args.command == "rotate-secret-key":
        return _rotate_secret_key()
    if args.command == "worker":
        return _worker(args.connect)
    if args.command == "push-data":
        return _push_data(args.source, args.dry_run)
    if args.command == "pull-data":
        return _pull_data(args.out, args.server_url, args.token, args.tables, args.force)
    if args.command == "env-docs":
        return _env_docs(args.check, args.write)
    if args.command == "sync-sheets":
        return _sync_sheets(args.dry_run, args.tab, args.memory, args.allow_mass_removal)
    if args.command == "crm-counts":
        return crm_counts()
    if args.command == "eval-triage":
        return _eval_triage()
    if args.command == "check-llm":
        return _check_llm(record=args.record)
    if args.command == "check-browser":
        return _check_browser()
    if args.command in ("google-auth", "gmail-check", "gmail-send-test"):
        from sales0.integrations.gmail.live import run_command

        return run_command(args)
    parser.error(f"unknown command {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
