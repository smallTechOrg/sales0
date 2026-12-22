"""q44 (SMA-187 Phase 4): scraper0 as a second LinkedIn read backend.

Seven in-place columns (no rebuild of a referenced table) and the leaf table ``scraper0_run_state``:

* ``linkedin_accounts.read_backend`` (``browser`` | ``scraper0``, default ``browser``: every existing account keeps
  reading with the browser; service-validated, no CHECK), ``scraper0_run_as``, ``scraper0_cooldown_until``,
  ``scraper0_cooldown_kind``.
* ``worker_tasks.read_backend`` (NULL = a laptop-worker task, as today), ``scraper0_job_id``, ``scraper0_next_poll_at``.
* ``scraper0_run_state``: the hosted step driver's state, one row per driver-owned run.

Downgrade drops the table and the seven columns (native ``DROP COLUMN``, never a rebuild) and deletes nothing else.

Revision ID: q44_scraper0_6b1e9d27
Revises: q43_drop_gmail_3e8f1a5c
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "q44_scraper0_6b1e9d27"
down_revision: str | Sequence[str] | None = "q43_drop_gmail_3e8f1a5c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KINDS = "'discovery', 'watch'"
_PHASES = "'preflight', 'submit', 'poll', 'upload', 'links', 'finish', 'ingest', 'complete', 'done'"


def upgrade() -> None:
    op.add_column(
        "linkedin_accounts", sa.Column("read_backend", sa.String(10), nullable=False, server_default="browser")
    )
    op.add_column("linkedin_accounts", sa.Column("scraper0_run_as", sa.String(254)))
    op.add_column("linkedin_accounts", sa.Column("scraper0_cooldown_until", sa.DateTime(timezone=True)))
    op.add_column("linkedin_accounts", sa.Column("scraper0_cooldown_kind", sa.String(20)))
    op.add_column("worker_tasks", sa.Column("read_backend", sa.String(10)))
    op.add_column("worker_tasks", sa.Column("scraper0_job_id", sa.String(64)))
    op.add_column("worker_tasks", sa.Column("scraper0_next_poll_at", sa.DateTime(timezone=True)))

    op.create_table(
        "scraper0_run_state",
        sa.Column(
            "run_id",
            sa.Integer(),
            sa.ForeignKey("scrape_runs.id", ondelete="CASCADE", name="fk_scraper0_run_state_run_id_scrape_runs"),
            primary_key=True,
        ),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("phase", sa.String(12), nullable=False, server_default="preflight"),
        sa.Column("row_id", sa.Integer()),
        sa.Column("pass_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("passes", sa.JSON()),
        sa.Column("merger", sa.JSON()),
        sa.Column("pending", sa.JSON()),
        sa.Column("short_links", sa.JSON()),
        sa.Column("link_refs", sa.JSON()),
        sa.Column("keyword_error", sa.String(300)),
        sa.Column("budget_hit", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("outcome", sa.JSON()),
        sa.Column("job_id", sa.String(64)),
        sa.Column("job_action", sa.String(20)),
        sa.Column("job_submitted_at", sa.DateTime(timezone=True)),
        sa.Column("next_poll_at", sa.DateTime(timezone=True)),
        sa.Column("not_before", sa.DateTime(timezone=True)),
        sa.Column("cancel_sent", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("busy_retried", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("interval_waits", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("consecutive_errors", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("page_loads", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("run_id", name="pk_scraper0_run_state"),
        sa.CheckConstraint(f"kind IN ({_KINDS})", name="ck_scraper0_run_state_kind"),
        sa.CheckConstraint(f"phase IN ({_PHASES})", name="ck_scraper0_run_state_phase"),
    )
    op.create_index("ix_scraper0_run_state_phase", "scraper0_run_state", ["phase"])


def downgrade() -> None:
    op.drop_index("ix_scraper0_run_state_phase", table_name="scraper0_run_state")
    op.drop_table("scraper0_run_state")
    # Native DROP COLUMN (PostgreSQL; SQLite >= 3.35, none of these columns is indexed or constrained): a batch
    # rebuild of the FK-referenced linkedin_accounts would fire ON DELETE SET NULL on scrape_runs / worker_tasks.
    for table, columns in (
        ("worker_tasks", ("scraper0_next_poll_at", "scraper0_job_id", "read_backend")),
        ("linkedin_accounts", ("scraper0_cooldown_kind", "scraper0_cooldown_until", "scraper0_run_as", "read_backend")),
    ):
        for name in columns:
            op.execute(f"ALTER TABLE {table} DROP COLUMN {name}")
