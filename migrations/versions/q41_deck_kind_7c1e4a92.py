"""q41 (SMA-215): a deck's type (custom profile / proposal / standard deck) and its date of creation, chosen at the first
upload, so Metrics counts each new custom profile and proposal once, in the period it was made. Decks already in sales0
get a type guessed from their name (a person can change it on the Decks page) and their upload day as the date.

Revision ID: q41_deck_kind_7c1e4a92
Revises: q40_mail_li_connect_8b2d4e17
Create Date: 2026-12-13
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

import sqlalchemy as sa
from alembic import op

revision: str = "q41_deck_kind_7c1e4a92"
down_revision: str | Sequence[str] | None = "q40_mail_li_connect_8b2d4e17"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _guess(name: str) -> str:
    text = (name or "").lower()
    if "proposal" in text:
        return "proposal"
    if "profile" in text or "cv" in text.split() or "resume" in text:
        return "custom_profile"
    return "standard"


def upgrade() -> None:
    op.add_column("decks", sa.Column("kind", sa.String(16), nullable=False, server_default="standard"))
    op.add_column("decks", sa.Column("made_on", sa.Date()))
    conn = op.get_bind()
    decks = sa.table("decks", sa.column("id", sa.Integer), sa.column("name", sa.String), sa.column("filename", sa.String),
                     sa.column("created_at", sa.DateTime), sa.column("kind", sa.String), sa.column("made_on", sa.Date))
    for did, name, filename, created in conn.execute(sa.select(decks.c.id, decks.c.name, decks.c.filename, decks.c.created_at)).all():
        if isinstance(created, str):
            made = date.fromisoformat(created[:10])
        else:
            made = created.date() if created is not None else None
        conn.execute(decks.update().where(decks.c.id == did).values(kind=_guess(f"{name} {filename}"), made_on=made))


def downgrade() -> None:
    with op.batch_alter_table("decks") as batch:
        batch.drop_column("made_on")
        batch.drop_column("kind")
