"""merge fork and upstream heads (upstream sync v0.25.0)

Revision ID: us4d5e6f7a8b
Revises: ap1a2b3c4d5e, 6f11a0d98172
Create Date: 2026-12-13 00:00:00.000000

The fork head (approval escalations, ``ap1a2b3c4d5e``) and the upstream head
(per-project ticket numbers, ``6f11a0d98172``) both descend from
``2f989bb985f7``. This revision joins them so the graph has one head.
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "us4d5e6f7a8b"
down_revision: str | tuple[str, ...] | None = ("ap1a2b3c4d5e", "6f11a0d98172")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
