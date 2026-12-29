"""Join provider health and the upstream sync heads without changing the schema."""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "us7a8b9c0d1e"
down_revision: str | tuple[str, ...] | None = ("ph1a2b3c4d5e", "us6f7a8b9c0d")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
