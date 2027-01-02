"""Join fork and upstream migration heads without changing the schema."""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "sy0102a7b8c9"
down_revision: str | tuple[str, ...] | None = ("am1a2b3c4d5e", "9c27d4e8b6a1")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
