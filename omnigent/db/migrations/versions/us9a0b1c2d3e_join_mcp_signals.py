"""Join MCP signals and the upstream sync heads without changing the schema."""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "us9a0b1c2d3e"
down_revision: str | tuple[str, ...] | None = ("mf1a2b3c4d5e", "us8a9b0c1d2e")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
