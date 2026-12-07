"""merge fork and upstream heads (upstream sync 2026-12-07)

Revision ID: us3c4d5e6f7a
Revises: us2b3c4d5e6f, 2f989bb985f7
Create Date: 2026-12-07 00:00:00.000000

The fork head (the 2026-12-03 sync merge, ``us2b3c4d5e6f``) and the upstream
head (exact ticket owner ids on MySQL, ``2f989bb985f7``) both descend from
``7a1d9c4e82b6``. This revision joins them so the graph has one head.
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "us3c4d5e6f7a"
down_revision: str | tuple[str, ...] | None = ("us2b3c4d5e6f", "2f989bb985f7")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
