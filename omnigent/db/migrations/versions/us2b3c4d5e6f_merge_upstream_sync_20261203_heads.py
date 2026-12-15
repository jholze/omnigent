"""merge fork and upstream heads (upstream sync 2026-12-03)

Revision ID: us2b3c4d5e6f
Revises: us1a2b3c4d5e, 7a1d9c4e82b6
Create Date: 2026-12-03 00:00:00.000000

The fork head (the 2026-11-18 sync merge, ``us1a2b3c4d5e``) and the upstream
head (ticket filter columns, ``7a1d9c4e82b6``) both descend from the last
synced upstream revision. This revision joins them so the graph has one head.
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "us2b3c4d5e6f"
down_revision: str | tuple[str, ...] | None = ("us1a2b3c4d5e", "7a1d9c4e82b6")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
