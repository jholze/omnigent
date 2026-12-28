"""agent account MCP role preset

Revision ID: mp1a2b3c4d5e
Revises: us5e6f7a8b9c
Create Date: 2026-12-25 00:00:00.000000

An agent account may carry an MCP role preset (lead, observer, admin).
Existing accounts keep NULL, which stays the full tool catalog. Downgrade
drops only that column.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "mp1a2b3c4d5e"
down_revision: str | None = "us5e6f7a8b9c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "chat_agent_accounts"
_COLUMN = "mcp_preset"


def upgrade() -> None:
    """Add the nullable preset column. Existing rows keep the full catalog."""
    op.add_column(_TABLE, sa.Column(_COLUMN, sa.String(length=32), nullable=True))


def downgrade() -> None:
    """Drop the preset column."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.drop_column(_COLUMN)
