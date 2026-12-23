"""Scraper errors.

- ``AccountSafetyStop`` aborts the whole run (never retried, never pushed through).
- ``ScrapeError`` fails one keyword (or the run-start open) without touching the account.
- ``SessionMissing`` (Phase 1.1): the profile has no LinkedIn session cookie at all, detected
  before ANY LinkedIn request. Not a safety stop and not a ``ScrapeError``.
- ``BrowserUnavailable`` (Phase 1.1): the requested browser is missing or failed to launch.
- ``BrowserClosed``: the browser died under an open searcher (e.g. Chrome quit to install an update). Not
  LinkedIn's doing: never a safety stop, never part of the consecutive-error breaker.
- SMA-187 Phase 4 (scraper0 backend): ``BackendUnavailable`` (the account cannot be served by its read backend:
  the run fails with the fix named, no cool-down), ``RunnerLost`` (a keyword / profile error the breakers skip),
  ``partial`` on ``AccountSafetyStop`` / ``ScrapeError`` (the posts read before the stop; scraper0 only) and
  ``SessionMissing(url, message=)``.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Literal, get_args

if TYPE_CHECKING:
    from sales0.scraper.types import KeywordScrapeResult

SafetyKind = Literal["logout", "checkpoint", "captcha", "rate_limited"]
SAFETY_KINDS: frozenset[str] = frozenset(get_args(SafetyKind))

_MESSAGES: dict[str, str] = {
    "logout": "LinkedIn session is logged out",
    "checkpoint": "LinkedIn showed a security checkpoint",
    "captcha": "LinkedIn showed a captcha",
    "rate_limited": "LinkedIn rate-limited the session",
}

SESSION_MISSING_MESSAGE = "Not logged in to LinkedIn in sales0's browser — press Connect LinkedIn in Setup"


class AccountSafetyStop(Exception):
    """LinkedIn showed a logout/checkpoint/captcha/rate-limit page. Never push through or retry.

    Deliberately NOT a ``ScrapeError`` subclass, so a per-keyword ``except ScrapeError``
    can never swallow it.
    """

    def __init__(self, kind: SafetyKind, url: str, *, partial: KeywordScrapeResult | None = None) -> None:
        if kind not in SAFETY_KINDS:
            raise ValueError(f"Unknown safety stop kind: {kind!r}")
        self.kind: SafetyKind = kind
        self.url: str = url
        # scraper0 only: the posts read before the stop (saved and triaged before the stop is handled).
        self.partial: KeywordScrapeResult | None = partial
        super().__init__(f"{_MESSAGES[kind]} ({kind}) at {url}")

    @property
    def message(self) -> str:
        return _MESSAGES[self.kind]


class ScrapeError(Exception):
    """A non-safety page failure (navigation error, timeout). The job marks the keyword ``error``.

    ``partial`` (scraper0 only; the browser never sets it): the posts read before the failure.
    ``breaker_exempt``: True for errors the consecutive-error breakers must not count (``RunnerLost``).
    """

    breaker_exempt: bool = False

    def __init__(self, *args: object, partial: KeywordScrapeResult | None = None) -> None:
        super().__init__(*args)
        self.partial: KeywordScrapeResult | None = partial


class SessionMissing(Exception):
    """No (non-expired) ``li_at`` cookie in the profile; raised before any LinkedIn request.

    Deliberately neither an ``AccountSafetyStop`` nor a ``ScrapeError``: the run ends
    ``failed`` + ``not_connected`` with no cool-down.
    """

    def __init__(self, url: str, message: str | None = None) -> None:
        self.url: str = url
        self._message: str | None = message
        super().__init__(f"{message or SESSION_MISSING_MESSAGE} ({url})")

    @property
    def message(self) -> str:
        return self._message or SESSION_MISSING_MESSAGE


BROWSER_CLOSED_MESSAGE = (
    "Chrome closed during the run (it may have restarted to install an update). LinkedIn did not stop the run, "
    "so there is no cool-down: start the run again."
)


class BrowserClosed(Exception):
    """The page, context or browser closed under an open searcher (Chrome restarted for an update, crashed,
    or was quit). Every later page action would fail the same way, so it is raised at once instead of
    counting toward the consecutive-error breaker (which would misreport it as a LinkedIn rate limit).

    Deliberately neither a ``ScrapeError`` (a per-keyword ``except ScrapeError`` must not swallow it and grind
    through the remaining keywords on a dead browser) nor an ``AccountSafetyStop`` (no cool-down). The
    searcher is closed before it is raised; the caller may open a new one.
    """

    @property
    def message(self) -> str:
        return BROWSER_CLOSED_MESSAGE


class BrowserUnavailable(ScrapeError):
    """Google Chrome was requested but is not installed, or the browser failed to launch."""


class BackendUnavailable(Exception):
    """The account's read backend cannot serve it (scraper0 not configured or unreachable, the key refused, the
    runner offline / outdated / not paired, the action not locked, scraper0's pause, a refused input).

    Deliberately NOT a ``ScrapeError`` (a per-keyword ``except ScrapeError`` must not swallow it: every later call
    would get the same answer) and NOT an ``AccountSafetyStop`` (no cool-down). The run fails with ``message``.
    ``cooldown_until`` is set when scraper0 is pausing the account (already stored on the account by the caller).
    """

    def __init__(self, message: str, *, code: str | None = None, cooldown_until: datetime | None = None) -> None:
        self.message: str = message
        self.code: str | None = code
        self.cooldown_until: datetime | None = cooldown_until
        super().__init__(message)


RUNNER_LOST_MESSAGE = "scraper0 runner stopped answering mid-call — retry later"


class RunnerLost(ScrapeError):
    """scraper0's ``runner_lost``: the person's machine stopped answering mid-call. The keyword / profile ends
    ``error``; not LinkedIn's doing, so the consecutive-error breakers skip it (``breaker_exempt``)."""

    breaker_exempt = True

    def __init__(self, message: str = RUNNER_LOST_MESSAGE, *, partial: KeywordScrapeResult | None = None) -> None:
        super().__init__(message, partial=partial)


ADMIN_STOP_MESSAGE = "Stopped by an admin."


class CancelledRead(ScrapeError):
    """scraper0's ``cancelled`` (capability reaction table, "cancelled" row): the read was cancelled by an admin
    Stop. The posts read so far (``partial``) are kept, no error is counted (``breaker_exempt``) and the run ends
    as an admin Stop: ``aborted`` "Stopped by an admin.", no cool-down. The jobs catch it before ``ScrapeError``."""

    breaker_exempt = True

    def __init__(self, message: str = ADMIN_STOP_MESSAGE, *, partial: KeywordScrapeResult | None = None) -> None:
        super().__init__(message, partial=partial)
