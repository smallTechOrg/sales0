"""PostgreSQL's ``alembic_version.version_num`` is VARCHAR(32): a longer revision id fails the upgrade there (SQLite
does not check the length, so only production would find out - it did: q31 stopped the deploy of PR 35)."""

from __future__ import annotations

import re

from sales0.config import REPO_ROOT

MAX = 32


def test_every_revision_id_fits_alembic_version() -> None:
    too_long = []
    for path in sorted((REPO_ROOT / "migrations" / "versions").glob("*.py")):
        match = re.search(r'^revision: str = "([^"]+)"', path.read_text(encoding="utf-8"), re.M)
        assert match, f"{path.name}: no revision id"
        if len(match.group(1)) > MAX:
            too_long.append(f"{path.name}: {match.group(1)} ({len(match.group(1))})")
    assert not too_long, "revision ids longer than 32 characters: " + "; ".join(too_long)
