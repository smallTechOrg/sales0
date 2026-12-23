"""Setup -> LinkedIn accounts -> **Check scraper0**: one ``GET /v1/runners`` for an account, worded as one status line.

Never submits a read action. The API key never appears in a line (``Scraper0Error`` messages name the setting only).
Side effects (capabilities/scraper0-backend.md -> Settings and UI): ``ok`` marks the account connected, ``signed_out``
marks it not connected with the login instruction, a pause shown by scraper0 is stored on the account, and a runner
that shows no pause clears only the stored scraper0 pause (never sales0's own cool-down). Commits.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import TYPE_CHECKING, Literal

from sqlalchemy.orm import Session

from sales0.clock import utcnow
from sales0.config import get_settings
from sales0.errors import DomainError
from sales0.logging import get_logger
from sales0.services import linkedin_accounts

if TYPE_CHECKING:
    from sales0.scraper.scraper0_client import RunnerInfo, Scraper0Client

log = get_logger("sales0.services.scraper0_status")

StatusState = Literal["ok", "offline", "signed_out", "not_paired", "paused", "unreachable", "not_configured", "no_email"]

NOT_CONFIGURED_LINE = "scraper0 not configured (SALES0_SCRAPER0_BASE_URL, SALES0_SCRAPER0_API_KEY)"
NO_EMAIL_LINE = "Set the scraper0 email for this account in Setup first (its owner has no email)."
LOGIN_COMMAND = "uv run scraper0 agent login linkedin-com"
NOT_SCRAPER0_MESSAGE = (
    "That account reads LinkedIn with this app's browser - switch Reads through to scraper0 first."
)
DISABLED_MESSAGE = "That LinkedIn account is disabled - enable it first."


@dataclass(frozen=True)
class Scraper0Status:
    state: StatusState
    line: str
    runner_name: str | None = None
    page_loads_today: int | None = None
    page_loads_cap: int | None = None
    paused_until: datetime | None = None


def _clock(until: datetime, now: datetime, tz: tzinfo | str | None = None) -> str:
    from sales0.services import runs as runs_service

    return runs_service.cooldown_clock(until, now, tz)  # type: ignore[arg-type]


def _runner_label(runner: RunnerInfo) -> str:
    return f"Runner '{runner.name}'" if runner.name else "Runner"


def _loads(runner: RunnerInfo) -> str | None:
    if runner.page_loads_today is None:
        return None
    cap = f" / {runner.page_loads_cap}" if runner.page_loads_cap is not None else ""
    return f"{runner.page_loads_today}{cap} page loads today"


def _status(state: StatusState, line: str, runner: RunnerInfo | None = None, paused_until: datetime | None = None) -> Scraper0Status:
    return Scraper0Status(
        state=state,
        line=line,
        runner_name=runner.name if runner else None,
        page_loads_today=runner.page_loads_today if runner else None,
        page_loads_cap=runner.page_loads_cap if runner else None,
        paused_until=paused_until,
    )


def not_paired_line(who: str) -> str:
    """The line of an email with no paired runner. ``who`` = the email, or "this account's email" (CLI: no email)."""
    return (
        f"No scraper0 runner is paired for {who} in this workspace - run `scraper0 agent pair`, "
        "or fix the scraper0 email in Setup"
    )


def word_runner(runner: RunnerInfo, machine: str, now: datetime, *, tz: tzinfo | str | None = None) -> Scraper0Status:
    """The state and line of one found runner (no side effects). Shared by Setup's Check scraper0 and the
    ``scraper0-check`` CLI. ``machine`` names where the fix is run: "<email>'s machine" (Setup) or "that machine"
    (the CLI, which never prints the email)."""
    label = _runner_label(runner)
    if runner.status != "online":
        return _status("offline", f"{label} offline - start `scraper0 agent run` on {machine}", runner)
    if runner.session_state != "ok":
        return _status(
            "signed_out", f"{label} online · LinkedIn signed out - run `{LOGIN_COMMAND}` on {machine}", runner
        )
    parts = [f"{label} online", "LinkedIn signed in"]
    loads = _loads(runner)
    if loads:
        parts.append(loads)
    until = runner.cooldown_until
    if until is not None and until > now:
        kind = f" ({runner.cooldown_kind})" if runner.cooldown_kind else ""
        parts.append(f"paused until {_clock(until, now, tz)}{kind}")
        return _status("paused", " · ".join(parts), runner, paused_until=until)
    return _status("ok", " · ".join(parts), runner)


def _word(runner: RunnerInfo, email: str, now: datetime) -> Scraper0Status:
    return word_runner(runner, f"{email}'s machine", now)


def _refuse_unless_scraper0(db: Session, account_id: int) -> None:
    """Check scraper0 is for an enabled account that reads through scraper0 (409 otherwise; nothing is sent)."""
    row = linkedin_accounts.get_account(db, account_id)  # 404 for an unknown account
    if row.disabled:
        raise DomainError("account_disabled", DISABLED_MESSAGE, 409)
    if linkedin_accounts.read_backend_of(db, account_id) != "scraper0":
        raise DomainError("account_reads_through_browser", NOT_SCRAPER0_MESSAGE, 409)


def check(db: Session, account_id: int, *, client: Scraper0Client | None = None, now: datetime | None = None) -> Scraper0Status:
    """One ``GET /v1/runners`` for the account's scraper0 email; stores what it learns (see the module docstring).

    Raises ``DomainError``: ``not_found`` (404), ``account_disabled`` (409, a disabled account) and
    ``account_reads_through_browser`` (409, the account does not read through scraper0); nothing is sent then.
    scraper0 not configured is the ``not_configured`` status (checked first: the Setup row shows it for any account)."""
    from sales0.scraper.scraper0_client import Scraper0Error

    linkedin_accounts.get_account(db, account_id)  # 404 for an unknown account
    settings = get_settings()
    now = now or utcnow()
    if client is None and not settings.scraper0_configured:
        return _status("not_configured", NOT_CONFIGURED_LINE)
    _refuse_unless_scraper0(db, account_id)
    email = linkedin_accounts.scraper0_run_as(db, account_id)
    if not email:
        return _status("no_email", NO_EMAIL_LINE)
    owned = client is None
    if client is None:
        from sales0.services import read_backend

        client = read_backend.scraper0_client(settings)
    try:
        runner = client.find_runner(email, deadline=time.monotonic() + settings.scraper0_step_budget_s)
    except Scraper0Error as exc:
        log.warning("scraper0_check_failed", linkedin_account_id=account_id, kind=exc.kind)
        return _status("unreachable", exc.message)
    finally:
        if owned:
            client.close()
    if runner is None:
        status = _status("not_paired", not_paired_line(email))
        log.info("scraper0_check", linkedin_account_id=account_id, state=status.state)
        return status
    status = _word(runner, email, now)
    if status.state == "ok":
        linkedin_accounts.mark_connected(db, account_id, now=now)
    elif status.state == "signed_out":
        linkedin_accounts.mark_not_connected(
            db, f"scraper0 runner is signed out of LinkedIn - run `{LOGIN_COMMAND}` on that machine", account_id, now=now
        )
    if runner.cooldown_until is not None and runner.cooldown_until > now:  # stored whatever else the runner shows
        linkedin_accounts.note_scraper0_cooldown(db, account_id, runner.cooldown_until, runner.cooldown_kind)
    else:  # no pause shown: clear only scraper0's stored pause, never sales0's own cool-down
        linkedin_accounts.note_scraper0_cooldown(db, account_id, None, None, clear=True)
    db.commit()
    log.info("scraper0_check", linkedin_account_id=account_id, state=status.state)
    return status


__all__ = [
    "DISABLED_MESSAGE", "NOT_CONFIGURED_LINE", "NOT_SCRAPER0_MESSAGE", "Scraper0Status", "check", "not_paired_line",
    "word_runner",
]
