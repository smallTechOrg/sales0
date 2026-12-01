"""Per-user accounts: server-side sessions for "Sign in with Google" via Zer0 (``docs/zer0-identity.md``).

Team members ARE the users (see ``spec/capabilities/per-user-accounts.md``); Zer0 is the only way in. Session ids
are stored only as SHA-256 hashes.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from sales0.clock import ensure_utc
from sales0.config import Settings, get_settings
from sales0.db.models import MemberSession, TeamMember
from sales0.logging import get_logger
from sales0.services._common import now_or

log = get_logger("sales0.team.accounts")

ROTATE_AFTER = timedelta(minutes=15)  # the cookie id is reissued when older than this
ROTATION_GRACE = timedelta(seconds=60)  # the previous id still works briefly (parallel htmx requests)
SESSION_ABSOLUTE_MAX = timedelta(days=90)  # sliding renewal never extends a session past this age


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------- mode
def auth_enabled(settings: Settings | None = None) -> bool:
    """True = "Sign in with Google" via Zer0 is configured and every page needs a session. False = local open mode
    (no login), which ``config.check_startup`` allows on a loopback host only and never in hosted mode."""
    return (settings or get_settings()).zer0_login_enabled


# ---------------------------------------------------------------------------- sessions
@dataclass(frozen=True)
class SessionInfo:
    member: TeamMember
    session_id: int
    new_sid: str | None  # set when the cookie id was rotated: the caller must reissue the cookie
    remember: bool
    expires_at: datetime
    zer0_role: str | None = None  # set for a Zer0 sign-in session (viewer / editor / admin)


def lifetime(settings: Settings, remember: bool) -> timedelta:
    return timedelta(days=settings.session_remember_days if remember else settings.session_days)


def create_session(
    db: Session, member: TeamMember, settings: Settings, *, remember: bool, ip: str | None = None, now: datetime | None = None,
    zer0_role: str | None = None,
) -> tuple[str, datetime]:
    """A new session; returns (raw cookie id, expires_at)."""
    stamp = now_or(now)
    sid = secrets.token_urlsafe(32)
    expires = stamp + min(lifetime(settings, remember), SESSION_ABSOLUTE_MAX)
    db.add(
        MemberSession(
            member_id=member.id, sid_hash=hash_token(sid), remember=remember,
            created_at=stamp, rotated_at=stamp, expires_at=expires, last_ip=(ip or "")[:64] or None,
            zer0_role=zer0_role,
        )
    )
    db.execute(delete(MemberSession).where(MemberSession.expires_at < stamp - timedelta(days=1)))  # housekeeping
    db.flush()
    return sid, expires


def resolve_session(
    db: Session, sid: str | None, settings: Settings, *, ip: str | None = None, now: datetime | None = None
) -> SessionInfo | None:
    """The live session for a cookie id (rotating it when stale), or None."""
    if not sid:
        return None
    stamp = now_or(now)
    digest = hash_token(sid)
    row = db.scalar(
        select(MemberSession).where(
            or_(
                MemberSession.sid_hash == digest,
                (MemberSession.prev_sid_hash == digest) & (MemberSession.prev_expires_at > stamp),
            )
        )
    )
    if row is None or ensure_utc(row.expires_at) <= stamp:
        return None
    hard_stop = ensure_utc(row.created_at) + SESSION_ABSOLUTE_MAX
    if stamp >= hard_stop:  # absolute lifetime reached, however recently it was used
        db.delete(row)
        db.flush()
        return None
    if row.zer0_role is None:
        return None  # an old email + password session: that login is gone, sign in with Google via Zer0
    member = db.get(TeamMember, row.member_id)
    if member is None or not member.active:
        return None
    new_sid: str | None = None
    if row.sid_hash == digest and stamp - ensure_utc(row.rotated_at) >= ROTATE_AFTER:
        new_sid = secrets.token_urlsafe(32)
        row.prev_sid_hash, row.prev_expires_at = row.sid_hash, stamp + ROTATION_GRACE
        row.sid_hash, row.rotated_at = hash_token(new_sid), stamp
        row.expires_at = min(stamp + lifetime(settings, row.remember), hard_stop)
        if ip:
            row.last_ip = ip[:64]
        db.flush()
    return SessionInfo(member, row.id, new_sid, row.remember, ensure_utc(row.expires_at), row.zer0_role)


def revoke_session(db: Session, sid: str | None) -> None:
    if sid:
        db.execute(delete(MemberSession).where(MemberSession.sid_hash == hash_token(sid)))


def revoke_member_sessions(db: Session, member_id: int, *, except_session_id: int | None = None) -> int:
    stmt = delete(MemberSession).where(MemberSession.member_id == member_id)
    if except_session_id is not None:
        stmt = stmt.where(MemberSession.id != except_session_id)
    return db.execute(stmt).rowcount or 0
