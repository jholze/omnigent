"""Add routing_outcomes table for learned model router.

Revision ID: zb1c2d3e4f5a
Revises: us4d5e6f7a8b
Create Date: 2026-12-15 00:00:00.000000

Adds ``routing_outcomes`` to store task outcome records linked to
``routing_decision`` conversation items via ``decision_id``.  The learned
router reads these to select the cheapest model that still meets a quality bar.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "zb1c2d3e4f5a"
down_revision: str | None = "us4d5e6f7a8b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create ``routing_outcomes`` table."""
    op.create_table(
        "routing_outcomes",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("id", sa.String(32), nullable=False),
        sa.Column("decision_id", sa.String(64), nullable=False),
        sa.Column("session_id", sa.String(64), nullable=False),
        sa.Column("harness", sa.String(128), nullable=False, server_default="unknown"),
        sa.Column("model", sa.String(256), nullable=False, server_default="unknown"),
        sa.Column("ci_result", sa.String(16), nullable=False, server_default="unknown"),
        sa.Column("review_result", sa.String(16), nullable=False, server_default="unknown"),
        sa.Column("rework_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_usd", sa.Float(), nullable=True),
        sa.Column("cost_at_decision_usd", sa.Float(), nullable=True),
        sa.Column("quality", sa.String(16), nullable=False, server_default="unknown"),
        sa.Column("recorded_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
        sa.CheckConstraint(
            "ci_result IN ('passed','failed','error','cancelled','unknown')",
            name="ck_routing_outcomes_ci_result",
        ),
        sa.CheckConstraint(
            "review_result IN ('passed','failed','unknown')",
            name="ck_routing_outcomes_review_result",
        ),
        sa.CheckConstraint(
            "quality IN ('pass','fail','unknown')",
            name="ck_routing_outcomes_quality",
        ),
    )
    op.create_index(
        "ix_routing_outcomes_decision_id",
        "routing_outcomes",
        ["workspace_id", "decision_id"],
        unique=True,
    )
    op.create_index(
        "ix_routing_outcomes_session_id",
        "routing_outcomes",
        ["workspace_id", "session_id"],
    )
    op.create_index(
        "ix_routing_outcomes_harness_model_quality",
        "routing_outcomes",
        ["workspace_id", "harness", "model", "quality"],
    )


def downgrade() -> None:
    """Drop ``routing_outcomes`` table."""
    op.drop_index("ix_routing_outcomes_harness_model_quality", table_name="routing_outcomes")
    op.drop_index("ix_routing_outcomes_session_id", table_name="routing_outcomes")
    op.drop_index("ix_routing_outcomes_decision_id", table_name="routing_outcomes")
    op.drop_table("routing_outcomes")
