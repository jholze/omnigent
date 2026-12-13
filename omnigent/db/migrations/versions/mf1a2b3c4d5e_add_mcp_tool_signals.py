"""mcp tool signals

Revision ID: mf1a2b3c4d5e
Revises: us4d5e6f7a8b
Create Date: 2026-12-13 12:00:00.000000

Failed and unconfirmed ``/mcp`` tool calls plus agent feedback. Rows hold
argument names and redacted text only, never argument values or tokens.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16

revision: str = "mf1a2b3c4d5e"
down_revision: str | None = "us4d5e6f7a8b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the signal table and its time indexes."""
    op.create_table(
        "mcp_tool_signals",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("tool", sa.String(64), nullable=False),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("error_template", sa.String(300), nullable=True),
        sa.Column("arg_keys", sa.String(300), nullable=True),
        sa.Column("intent", sa.String(200), nullable=True),
        sa.Column("severity", sa.String(16), nullable=True),
        sa.Column("tried", sa.Text(), nullable=True),
        sa.Column("happened", sa.Text(), nullable=True),
        sa.Column("suggestion", sa.Text(), nullable=True),
        sa.Column("principal_kind", sa.String(16), nullable=False),
        sa.Column("account_id", sa.String(64), nullable=True),
        sa.Column("owner_key", sa.String(160), nullable=False),
        sa.Column("session_id", sa.String(64), nullable=True),
        sa.Column("fingerprint", sa.String(40), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
    )
    op.create_index(
        "ix_mcp_tool_signals_owner_time",
        "mcp_tool_signals",
        ["workspace_id", "owner_key", "created_at"],
    )
    op.create_index("ix_mcp_tool_signals_time", "mcp_tool_signals", ["workspace_id", "created_at"])


def downgrade() -> None:
    """Drop the signal table."""
    op.drop_index("ix_mcp_tool_signals_time", table_name="mcp_tool_signals")
    op.drop_index("ix_mcp_tool_signals_owner_time", table_name="mcp_tool_signals")
    op.drop_table("mcp_tool_signals")
