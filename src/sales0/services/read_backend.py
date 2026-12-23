"""The ONE place a read path learns which backend reads LinkedIn for an account (SMA-187 Phase 4).

architecture.md -> "## scraper0 backend (SMA-187 Phase 4)" -> "The backend selection seam". ``browser`` (the
default) keeps sales0's own ``LinkedInSearcher``; ``scraper0`` reads through the person's scraper0 runner. The laptop
worker (``worker/runner.py``) keeps its own ``LinkedInSearcher`` factory and never reads through scraper0.
Deprecating the browser later = changing ``open_searcher``'s default and the Setup default, nothing else.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

import httpx
from sqlalchemy.orm import Session

from sales0.config import Settings, get_settings
from sales0.db.engine import session_scope
from sales0.logging import get_logger
from sales0.services import linkedin_accounts

if TYPE_CHECKING:
    from sales0.scraper.scraper0_client import Scraper0Client, Scraper0Target

log = get_logger("sales0.services.read_backend")

ReadBackend = Literal["browser", "scraper0"]

_transport: httpx.BaseTransport | None = None  # test seam only (tests/support/fake_scraper0.py monkeypatches it)


def backend_of(db: Session, account_id: int | None) -> ReadBackend:
    """``browser`` | ``scraper0`` for the account (None = the default account)."""
    return "scraper0" if linkedin_accounts.read_backend_of(db, account_id) == "scraper0" else "browser"


def server_driven(db: Session, account_id: int | None) -> bool:
    """Hosted runs of a scraper0 account are driven by ``services.scraper0_driver`` in short steps."""
    return get_settings().is_hosted and backend_of(db, account_id) == "scraper0"


def scraper0_client(settings: Settings | None = None, *, clock: Callable[[], float] = time.monotonic) -> Scraper0Client:
    """A client on ``SALES0_SCRAPER0_*`` (``BackendUnavailable`` when scraper0 is not configured). ``clock``: the clock
    every ``deadline=`` of the client is read on (the hosted step driver passes its own: one clock per step)."""
    from sales0.scraper.scraper0_client import Scraper0Client

    return Scraper0Client.from_settings(settings or get_settings(), transport=_transport, clock=clock)


def scraper0_target(db: Session, account_id: int | None) -> Scraper0Target | None:
    """The account and the person's scraper0 email; None when no email resolves (Setup must set one)."""
    from sales0.scraper.scraper0_client import Scraper0Target

    account = linkedin_accounts.resolve_account(db, account_id)
    run_as = linkedin_accounts.scraper0_run_as(db, account.id)
    return Scraper0Target(account_id=int(account.id), run_as=run_as) if run_as else None


def _cooldown_recorder(account_id: int | None):  # noqa: ANN202 - a small closure
    def record(until: datetime, kind: str | None) -> None:
        if account_id is None:
            return
        with session_scope() as db:  # its own short session: the job's session may be mid-keyword
            linkedin_accounts.note_scraper0_cooldown(db, account_id, until, kind)

    return record


def open_searcher(settings: Settings, account_id: int | None, *, page_load_budget: int | None = None) -> Any:
    """The searcher of the account's read backend; the account is read in its OWN short session.

    ``browser`` -> ``LinkedInSearcher`` (exactly as before); ``scraper0`` -> ``Scraper0Searcher`` whose pause
    callback stores scraper0's cool-down on the account. Raises ``BackendUnavailable`` when the account reads
    through scraper0 but scraper0 is not configured."""
    with session_scope() as db:
        backend = backend_of(db, account_id)
        target = scraper0_target(db, account_id) if backend == "scraper0" else None
    if backend == "browser":
        from sales0.scraper.search import LinkedInSearcher

        return LinkedInSearcher(
            settings, account=linkedin_accounts.build_handle(account_id), page_load_budget=page_load_budget
        )
    from sales0.scraper.scraper0_backend import Scraper0Searcher

    resolved = target.account_id if target is not None else account_id
    log.info("read_backend_open", linkedin_account_id=resolved, backend=backend, run_as_set=target is not None)
    return Scraper0Searcher(
        settings, target, client=scraper0_client(settings), page_load_budget=page_load_budget,
        on_cooldown=_cooldown_recorder(resolved),
    )


__all__ = ["ReadBackend", "backend_of", "open_searcher", "scraper0_client", "scraper0_target", "server_driven"]
