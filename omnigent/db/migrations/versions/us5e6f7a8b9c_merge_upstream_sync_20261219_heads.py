"""merge fork and upstream heads (upstream sync 2026-12-19)

Revision ID: us5e6f7a8b9c
Revises: zb1c2d3e4f5a, c41f7a92d5b6
Create Date: 2026-12-19 00:00:00.000000

The fork head (routing outcomes, ``zb1c2d3e4f5a``) and the upstream head
(``scheduled_tasks.policies``, ``c41f7a92d5b6``) both descend from the
2026-12-07 merge. This revision joins them so the graph has one head.
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "us5e6f7a8b9c"
down_revision: str | tuple[str, ...] | None = ("zb1c2d3e4f5a", "c41f7a92d5b6")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
