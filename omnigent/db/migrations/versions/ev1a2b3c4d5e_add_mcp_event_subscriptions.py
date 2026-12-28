"""add mcp_event_subscriptions

Revision ID: ev1a2b3c4d5e
Revises: ph1a2b3c4d5e
Create Date: 2026-12-27 00:00:00.000000

Holds the webhook subscriptions of the MCP Events extension. Only a server with
``mcp_events.enabled: true`` reads or writes the table, so it stays empty
elsewhere. Deploy the migration before turning that on; downgrade drops it.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16

revision: str = "ev1a2b3c4d5e"
down_revision: str | None = "ph1a2b3c4d5e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "mcp_event_subscriptions"


def upgrade() -> None:
    """Create ``mcp_event_subscriptions``."""
    op.create_table(
        _TABLE,
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("principal_id", sa.String(160), nullable=False),
        sa.Column("account_generation", sa.String(32), nullable=True),
        sa.Column("event_name", sa.String(32), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("project_id", Uuid16(), nullable=True),
        sa.Column("session_id", Uuid16(), nullable=True),
        sa.Column("secret", sa.Text(), nullable=False),
        sa.Column("previous_secret", sa.Text(), nullable=True),
        sa.Column("secret_rotated_at", sa.BigInteger(), nullable=True),
        sa.Column("refresh_before", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
    )
    op.create_index(
        "ix_mcp_event_subscriptions_event_expiry",
        _TABLE,
        ["workspace_id", "event_name", "refresh_before"],
    )
    op.create_index(
        "ix_mcp_event_subscriptions_principal", _TABLE, ["workspace_id", "principal_id"]
    )


def downgrade() -> None:
    """Drop ``mcp_event_subscriptions``."""
    op.drop_table(_TABLE)
