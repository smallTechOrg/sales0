"""Re-encrypt every value stored with ``SALES0_SECRET_KEY`` after a key rotation.

Procedure (docs/deploy.md "Rotating SALES0_SECRET_KEY"): set ``SALES0_SECRET_KEY_PREVIOUS`` to the old key and
``SALES0_SECRET_KEY`` to the new one, start the app (startup runs :func:`reencrypt_all`; ``sales0 rotate-secret-key``
runs it by hand), check the logged counts, then remove ``SALES0_SECRET_KEY_PREVIOUS``.

Per value: already readable with the current key -> left alone (so the pass is idempotent); readable only with the
previous key -> rewritten with the current key; readable with neither -> left as-is and counted. Only counts are
logged, never values. A row whose ciphertext changed while the pass ran (a reconnect at the same moment) is not
overwritten: the update is conditional on the value that was read.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import Column, select, update
from sqlalchemy.orm import Session

from sales0.config import Settings, get_settings
from sales0.db.models import AiProviderConfig, GmailConnection, LinkedInAccount
from sales0.logging import get_logger
from sales0.services.team import crypto

log = get_logger("sales0.team.key_rotation")

# Every column written with crypto.encrypt (grep for crypto.encrypt / _encrypt_state when adding one).
ENCRYPTED_COLUMNS: tuple[tuple[type, str], ...] = (
    (GmailConnection, "token_encrypted"),  # services/team/connections.py
    (AiProviderConfig, "api_key_encrypted"),  # services/ai_settings.py
    (LinkedInAccount, "session_state"),  # services/linkedin_accounts.py (db session backend)
)


@dataclass
class ColumnCounts:
    rotated: int = 0  # was on the previous key, now on the current one
    current: int = 0  # already on the current key (nothing to do)
    undecryptable: int = 0  # neither key opens it: left as-is
    changed: int = 0  # rewritten by someone else while this pass ran: left alone


@dataclass
class RotationReport:
    ran: bool
    columns: dict[str, ColumnCounts] = field(default_factory=dict)

    @property
    def rotated(self) -> int:
        return sum(c.rotated for c in self.columns.values())

    @property
    def undecryptable(self) -> int:
        return sum(c.undecryptable for c in self.columns.values())


def _opens(f: Fernet, token: str) -> bytes | None:
    try:
        return f.decrypt(token.encode("ascii"))
    except (InvalidToken, ValueError, UnicodeError):
        return None


def reencrypt_column(db: Session, model: type, column: str, current: Fernet, previous: Fernet) -> ColumnCounts:
    counts = ColumnCounts()
    table = model.__table__  # type: ignore[attr-defined]
    col: Column = table.c[column]
    pk = table.c.id
    # Columns with an onupdate (gmail_connections.updated_at) keep their value: a re-encryption is not an edit.
    keep = [c for c in table.c if c.onupdate is not None]
    rows = db.execute(select(pk, col, *keep).where(col.is_not(None), col != "")).all()
    for row in rows:
        token = row[1]
        if _opens(current, token) is not None:
            counts.current += 1
            continue
        plaintext = _opens(previous, token)
        if plaintext is None:
            counts.undecryptable += 1
            continue
        values = {column: current.encrypt(plaintext).decode("ascii")}
        values.update({c.name: row[2 + i] for i, c in enumerate(keep)})
        result = db.execute(update(table).where(pk == row[0], col == token).values(**values))
        if result.rowcount:
            counts.rotated += 1
        else:
            counts.changed += 1
    return counts


def reencrypt_all(db: Session, settings: Settings | None = None) -> RotationReport:
    """Rewrite every encrypted column with the current key. No-op (``ran=False``) without SALES0_SECRET_KEY_PREVIOUS."""
    settings = settings or get_settings()
    previous = crypto.previous_fernet(settings)
    if previous is None:
        return RotationReport(ran=False)
    current = crypto.fernet(settings)
    report = RotationReport(ran=True)
    for model, column in ENCRYPTED_COLUMNS:
        name = f"{model.__tablename__}.{column}"  # type: ignore[attr-defined]
        counts = reencrypt_column(db, model, column, current, previous)
        report.columns[name] = counts
        log.info(
            "secret_key_rotation_column",
            column=name,
            rotated=counts.rotated,
            already_current=counts.current,
            undecryptable=counts.undecryptable,
            changed_concurrently=counts.changed,
        )
    db.flush()
    event = log.warning if report.undecryptable else log.info
    event(
        "secret_key_rotation_done",
        rotated=report.rotated,
        undecryptable=report.undecryptable,
        message=(
            "Re-encrypted stored secrets with SALES0_SECRET_KEY. When undecryptable is 0 (and no later start rotates "
            "anything), remove SALES0_SECRET_KEY_PREVIOUS."
        ),
    )
    return report
