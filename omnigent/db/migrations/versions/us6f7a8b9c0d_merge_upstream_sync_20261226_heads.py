"""Join fork and upstream migration heads without changing the schema."""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "us6f7a8b9c0d"
down_revision: str | tuple[str, ...] | None = ("mp1a2b3c4d5e", "3fd1939f09ed")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
