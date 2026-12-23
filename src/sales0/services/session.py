"""LinkedIn session status of ONE account (default: the first active account) + connect / re-check job starts.

Since p8 the state lives in ``linkedin_accounts`` (``services.linkedin_accounts``); this module keeps the
Setup-card facade and the old function names, each taking an optional ``account_id``.
"""

from __future__ import annotations

from datetime import datetime
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from sales0.clock import utcnow
from sales0.config import get_settings
from sales0.errors import DomainError
from sales0.db.models import LinkedInAccount
from sales0.jobs.runner import get_runner
from sales0.logging import get_logger
from sales0.services import linkedin_accounts as accounts
from sales0.services._common import clip, require_local_browser
from sales0.services.views import SessionStatusView

log = get_logger("sales0.services.session")

# Phase 1.1 wording: the user resolves a stop in sales0's own Chrome window, which
# Connect LinkedIn opens on LinkedIn (never "a normal browser" — that has no sales0 login).
_SAFETY_TEMPLATES: dict[str, str] = {
    "logout": "Logged out of LinkedIn (login page at {path}) — press Connect LinkedIn to log in again",
    "checkpoint": "Checkpoint page at {path} — press Connect LinkedIn and resolve it in the sales0 Chrome window",
    "captcha": "Captcha shown at {path} — press Connect LinkedIn and solve it in the sales0 Chrome window",
    "rate_limited": "LinkedIn rate-limited the session at {path} — wait a few hours, then Re-check",
}

# Data flow step 2: the profile has no li_at cookie at all (not a safety stop).
NOT_LOGGED_IN_MESSAGE = "Not logged in to LinkedIn in sales0's browser — press Connect LinkedIn in Setup"
CHROME_MISSING_LABEL = "Google Chrome (not installed)"


def _path(url: str | None) -> str:
    if not url:
        return "an unknown page"
    parts = urlsplit(url)
    return parts.path or url


HOSTED_FIX = "run `sales0 worker --connect` on the laptop"


def hosted_wording(message: str) -> str:
    """Hosted mode: LinkedIn is connected on the laptop worker, not from this page."""
    return (
        message.replace("press Connect LinkedIn and resolve it in the sales0 Chrome window", f"{HOSTED_FIX} and resolve it in the Chrome window")
        .replace("press Connect LinkedIn and solve it in the sales0 Chrome window", f"{HOSTED_FIX} and solve it in the Chrome window")
        .replace("press Connect LinkedIn to log in again", f"{HOSTED_FIX} to log in again")
        .replace("then Re-check", "then start the worker again")
        .replace("press Connect LinkedIn in Setup", HOSTED_FIX)
    )


# SMA-187 Phase 4: an account that reads through scraper0 is fixed on the person's own machine (their runner), never
# from Setup's Connect LinkedIn; the same wording locally and hosted.
SCRAPER0_LOGIN_COMMAND = "uv run scraper0 agent login linkedin-com"
_SCRAPER0_SAFETY_TEMPLATES: dict[str, str] = {
    "logout": "Logged out of LinkedIn (login page at {path}) — run `{login}` on {who} machine to log in again",
    "checkpoint": "Checkpoint page at {path} — run `{login}` on {who} machine and resolve it in its Chrome window",
    "captcha": "Captcha shown at {path} — run `{login}` on {who} machine and solve it in its Chrome window",
    "rate_limited": "LinkedIn rate-limited the session at {path} — wait a few hours, then press Check scraper0 in Setup",
}


def _whose(email: str | None) -> str:
    return f"{email}'s" if email else "the account owner's"


def scraper0_login_fix(email: str | None) -> str:
    """The fix for a scraper0 account that is not signed in to LinkedIn on its runner."""
    return f"run `{SCRAPER0_LOGIN_COMMAND}` on {_whose(email)} machine"


def scraper0_not_logged_in_message(email: str | None) -> str:
    return f"Not logged in to LinkedIn on the scraper0 runner — {scraper0_login_fix(email)}"


def _backend_and_email(db: Session | None, account_id: int | None) -> tuple[str, str | None]:
    if db is None:
        return "browser", None
    backend = accounts.read_backend_of(db, account_id)
    return backend, (accounts.scraper0_run_as(db, account_id) if backend == "scraper0" else None)


def not_logged_in_message(db: Session | None = None, account_id: int | None = None) -> str:
    """Why a run found no LinkedIn login. With ``db``, a scraper0 account gets the runner's login instruction;
    without it (old callers) today's browser text."""
    backend, email = _backend_and_email(db, account_id)
    if backend == "scraper0":
        return scraper0_not_logged_in_message(email)
    return hosted_wording(NOT_LOGGED_IN_MESSAGE) if get_settings().is_hosted else NOT_LOGGED_IN_MESSAGE


def safety_message(kind: str, url: str | None, *, read_backend: str = "browser", email: str | None = None) -> str:
    """The account-status text of a LinkedIn safety stop. ``read_backend="scraper0"`` names the fix on the person's
    machine (``email`` = their scraper0 email) instead of Setup's Connect LinkedIn."""
    if read_backend == "scraper0":
        template = _SCRAPER0_SAFETY_TEMPLATES.get(kind, "LinkedIn stopped the session ({kind}) at {path}")
        message = template.format(path=_path(url), kind=kind, login=SCRAPER0_LOGIN_COMMAND, who=_whose(email))
        return clip(message, 300) or ""
    template = _SAFETY_TEMPLATES.get(kind, "LinkedIn stopped the session ({kind}) at {path}")
    message = template.format(path=_path(url), kind=kind)
    if get_settings().is_hosted:
        message = hosted_wording(message)
    return clip(message, 300) or ""


def get_session_row(db: Session, account_id: int | None = None) -> LinkedInAccount:
    """The ORM row of a LinkedIn account (None = the default account). Compat name; the singleton is gone."""
    return accounts.resolve_account(db, account_id)


def mark_connected(
    db: Session, *, now: datetime | None = None, connected: bool = False, account_id: int | None = None
) -> None:
    accounts.mark_connected(db, account_id, now=now, connected=connected)


def mark_not_connected(
    db: Session, message: str | None, *, now: datetime | None = None, account_id: int | None = None
) -> None:
    accounts.mark_not_connected(db, message, account_id, now=now)


def mark_needs_attention(
    db: Session, kind: str, url: str | None, *, now: datetime | None = None, account_id: int | None = None
) -> str:
    backend, email = _backend_and_email(db, account_id)
    message = safety_message(kind, url, read_backend=backend, email=email)
    accounts.mark_needs_attention(db, kind, message, account_id, now=now)
    return message


def note_error(db: Session, message: str, *, now: datetime | None = None, account_id: int | None = None) -> None:
    """Record a non-state-changing error (e.g. the check itself crashed)."""
    accounts.note_error(db, message, account_id, now=now)


def mark_successful_run(db: Session, *, now: datetime | None = None, account_id: int | None = None) -> None:
    accounts.mark_successful_run(db, account_id, now=now)


def browser_info() -> tuple[str, str | None, str | None]:
    """(label, note, channel) for the Setup browser line; never raises.

    Called through the module attribute so tests can stub ``resolve_browser``.
    """
    if get_settings().is_hosted:  # no browser in the hosted image; the laptop worker owns it
        return "Laptop worker", None, None
    from sales0.scraper import browser as browser_mod
    from sales0.scraper.errors import BrowserUnavailable

    try:
        choice = browser_mod.resolve_browser(get_settings())
    except BrowserUnavailable as exc:
        return CHROME_MISSING_LABEL, str(exc) or None, None
    except Exception as exc:  # noqa: BLE001 — a detection bug must not 500 every page
        log.exception("browser_resolve_failed", error_type=type(exc).__name__)
        return "Browser unknown", "Could not detect the browser — see the server log", None
    return choice.label, choice.note, choice.channel


def browser_channel() -> str | None:
    """The resolved channel for log lines (``chrome|chromium``), or None when unavailable."""
    try:
        return browser_info()[2]
    except Exception:  # noqa: BLE001 — logging must never fail a job
        return None


def session_status(db: Session, account_id: int | None = None) -> SessionStatusView:
    from sales0.services.runs import safety_cooldown_until

    row = get_session_row(db, account_id)
    runner = get_runner()
    busy = runner.busy()
    stored = row.status if row.status in ("not_connected", "connected", "needs_attention") else "not_connected"
    label, note, channel = browser_info()
    return SessionStatusView(
        status="busy" if busy else stored,  # type: ignore[arg-type]
        busy_action=busy,  # type: ignore[arg-type]
        last_checked_at=row.last_checked_at,
        last_successful_run_at=row.last_successful_run_at,
        last_error=row.last_error,
        mode=get_settings().linkedin_mode,
        connect_elapsed_s=runner.connect_elapsed_s() if busy == "connect" else None,
        stored_status=stored,  # type: ignore[arg-type]
        last_connected_at=row.last_connected_at,
        browser_label=label,
        browser_note=note,
        browser_channel=channel,  # type: ignore[arg-type]
        cooldown_until=safety_cooldown_until(db, account_id=row.id),
    )


SCRAPER0_BROWSER_ACTION = (
    "That account reads LinkedIn through its scraper0 runner - use Check scraper0, or switch Reads through back to "
    "This app's browser first."
)


def _refuse_scraper0_account(db: Session, row: LinkedInAccount) -> None:
    """Connect / Re-check are browser actions; a scraper0 account's login lives on the person's runner."""
    if accounts.read_backend_of(db, row.id) == "scraper0":
        raise DomainError("account_reads_through_scraper0", SCRAPER0_BROWSER_ACTION, 409)


refuse_scraper0_account = _refuse_scraper0_account  # public name: the cookie-paste route refuses before storing


def start_connect(db: Session, account_id: int | None = None) -> SessionStatusView:
    from sales0.jobs import connect_job

    require_local_browser("Connect LinkedIn")
    row = get_session_row(db, account_id)
    if row.disabled:
        raise DomainError("account_disabled", "That LinkedIn account is disabled - enable it first.", 409)
    _refuse_scraper0_account(db, row)
    if row.backend == "db":
        raise DomainError(
            "account_uses_cookie",
            "That account logs in with a pasted li_at cookie - paste a new cookie instead of opening a window.",
            409,
        )
    aid = row.id
    get_runner().submit("connect", lambda: connect_job.execute(linkedin_account_id=aid))
    return session_status(db, aid)


def assert_recheck_allowed(db: Session, account_id: int | None = None) -> None:
    """Raise ``safety_cooldown`` (429) while the account is in its safety cool-down (fixscrape D #4).

    A Re-check loads linkedin.com/feed, which right after a checkpoint / captcha / rate-limit stop is exactly
    the extra hit that makes LinkedIn dig in. Connect stays allowed: it is how the user resolves the warning.
    """
    from sales0.services.runs import cooldown_clock, safety_cooldown_until

    row = get_session_row(db, account_id)
    now = utcnow()
    until = safety_cooldown_until(db, now, row.id)
    if until is None:
        return
    minutes = max(1, -(-int((until - now).total_seconds()) // 60))
    raise DomainError(
        "safety_cooldown",
        f"LinkedIn asked us to slow down - Re-check is paused for {minutes} more minute{'' if minutes == 1 else 's'} "
        f"(until {cooldown_clock(until, now)}). To resolve a LinkedIn warning use Connect LinkedIn instead.",
        429,
    )


def start_check(db: Session, account_id: int | None = None) -> SessionStatusView:
    from sales0.jobs import check_job

    require_local_browser("Re-check")
    row = get_session_row(db, account_id)
    if row.disabled:
        raise DomainError("account_disabled", "That LinkedIn account is disabled - enable it first.", 409)
    _refuse_scraper0_account(db, row)
    assert_recheck_allowed(db, row.id)
    aid = row.id
    get_runner().submit("check", lambda: check_job.execute(linkedin_account_id=aid))
    return session_status(db, aid)


__all__ = [
    "assert_recheck_allowed",
    "CHROME_MISSING_LABEL",
    "NOT_LOGGED_IN_MESSAGE",
    "not_logged_in_message",
    "SCRAPER0_BROWSER_ACTION",
    "refuse_scraper0_account",
    "SCRAPER0_LOGIN_COMMAND",
    "scraper0_login_fix",
    "scraper0_not_logged_in_message",
    "browser_channel",
    "browser_info",
    "get_session_row",
    "mark_connected",
    "mark_needs_attention",
    "mark_not_connected",
    "mark_successful_run",
    "note_error",
    "safety_message",
    "session_status",
    "start_check",
    "start_connect",
]
