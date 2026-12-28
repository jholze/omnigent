"""add provider_health

Revision ID: ph1a2b3c4d5e
Revises: mp1a2b3c4d5e
Create Date: 2026-12-26 00:00:00.000000

Keeps the provider failover breakers across a server restart. Only a server
with ``fallback.enabled: true`` reads or writes the table, so it stays empty
elsewhere. Deploy the migration before enabling fallback; downgrade drops it.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "ph1a2b3c4d5e"
down_revision: str | None = "mp1a2b3c4d5e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create ``provider_health``."""
    op.create_table(
        "provider_health",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("id", sa.String(64), nullable=False),
        sa.Column("target", sa.Text(), nullable=False),
        sa.Column("health", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
    )


def downgrade() -> None:
    """Drop ``provider_health``."""
    op.drop_table("provider_health")
