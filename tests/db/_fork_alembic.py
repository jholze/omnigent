"""Fork: compare alembic revisions without the fork's own branch head.

The fork's migrations form their own alembic branch, which a merge revision
joins with upstream's chain at every upstream sync. A downgrade to an upstream
revision below that merge leaves the fork branch at its head, so
``alembic_version`` then holds two rows. Upstream migration tests assert only
their own revision; these helpers drop the fork branch head before comparing.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine

from omnigent.db.utils import _get_current_db_revision

# Fork heads a downgrade below a sync merge revision can leave behind.
FORK_BRANCH_HEADS = frozenset({"us1a2b3c4d5e", "us2b3c4d5e6f", "mf1a2b3c4d5e", "zb1c2d3e4f5a"})


def upstream_revision(revision: str | tuple[str, ...] | None) -> str | tuple[str, ...] | None:
    """Return *revision* without fork branch heads, unwrapping a single survivor."""
    if not isinstance(revision, tuple):
        return revision
    rest = tuple(r for r in revision if r not in FORK_BRANCH_HEADS)
    return rest[0] if len(rest) == 1 else rest


def upstream_db_revision(engine: Engine) -> str | tuple[str, ...] | None:
    """:func:`_get_current_db_revision` without fork branch heads."""
    return upstream_revision(_get_current_db_revision(engine))


def upstream_version_num(conn: Connection) -> str | tuple[str, ...] | None:
    """The ``alembic_version`` row(s) without fork branch heads."""
    rows = conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalars().all()
    return upstream_revision(tuple(rows)) if len(rows) != 1 else rows[0]
