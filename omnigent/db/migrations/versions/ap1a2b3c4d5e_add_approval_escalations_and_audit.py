"""approval escalations and approval audit

Revision ID: ap1a2b3c4d5e
Revises: us3c4d5e6f7a
Create Date: 2026-12-07 12:00:00.000000

Automatic approvals (ADR-0012). ``approval_escalations`` holds tool-approval
requests waiting for a project member bot; ``approval_audit`` records every
policy, bot, and timeout decision. Neither table stores tokens, secrets, model
text, or file contents.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from omnigent.db.db_models import Uuid16

revision: str = "ap1a2b3c4d5e"
down_revision: str | None = "us3c4d5e6f7a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the escalation and audit tables."""
    op.create_table(
        "approval_escalations",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("id", sa.String(128), nullable=False),
        sa.Column("session_id", Uuid16(), nullable=False),
        sa.Column("project_id", sa.String(32), nullable=False),
        sa.Column("tool_name", sa.String(128), nullable=False),
        sa.Column("args_summary", sa.LargeBinary(), nullable=False),
        sa.Column("risk_class", sa.String(4), nullable=False),
        sa.Column("rule_id", sa.String(160), nullable=False),
        sa.Column("policy_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending_bot"),
        sa.Column("decided_by", sa.String(192), nullable=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("deadline_at", sa.BigInteger(), nullable=False),
        sa.Column("decided_at", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
    )
    op.create_index(
        "ix_approval_escalations_status_project",
        "approval_escalations",
        ["workspace_id", "status", "project_id"],
    )
    op.create_table(
        "approval_audit",
        sa.Column("workspace_id", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("id", Uuid16(), nullable=False),
        sa.Column("at", sa.BigInteger(), nullable=False),
        sa.Column("session_id", Uuid16(), nullable=False),
        sa.Column("elicitation_id", sa.String(128), nullable=True),
        sa.Column("project_id", sa.String(32), nullable=True),
        sa.Column("tool_name", sa.String(128), nullable=False),
        sa.Column("risk_class", sa.String(4), nullable=False),
        sa.Column("rule_id", sa.String(160), nullable=False),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("decided_by", sa.String(192), nullable=False),
        sa.Column("policy_hash", sa.String(64), nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "id"),
    )
    op.create_index(
        "ix_approval_audit_session",
        "approval_audit",
        ["workspace_id", "session_id", "at"],
    )


def downgrade() -> None:
    """Drop the audit and escalation tables."""
    op.drop_index("ix_approval_audit_session", table_name="approval_audit")
    op.drop_table("approval_audit")
    op.drop_index("ix_approval_escalations_status_project", table_name="approval_escalations")
    op.drop_table("approval_escalations")
