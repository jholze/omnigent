"""approval escalations and approval audit

Revision ID: ap1a2b3c4d5e
Revises: us3c4d5e6f7a
Create Date: 2026-12-07 12:00:00.000000

Automatic approvals (ADR-0012). ``approval_escalations`` holds tool-approval
requests waiting for a project member bot; ``approval_audit`` records every
policy, bot, and timeout decision. Neither table stores tokens, secrets, model
text, or file contents.

Bot push (ADR-0012 3.7) adds callback settings to ``chat_agent_accounts``
(``callback_auth`` is encrypted) and delivery fields to ``chat_agent_outbox``.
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

_ACCOUNT_PUSH_COLUMNS = (
    "callback_type",
    "callback_auth",
    "push_events",
    "push_secret_version",
    "push_secret_previous_version",
    "push_secret_rotated_at",
)
_OUTBOX_PUSH_COLUMNS = ("last_http_code", "delivered_at")


def upgrade() -> None:
    """Create the escalation and audit tables and add the bot-push columns."""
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
        sa.Column("call_fingerprint", sa.String(length=64), nullable=True),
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
    op.add_column("chat_agent_accounts", sa.Column("callback_type", sa.String(32), nullable=True))
    op.add_column("chat_agent_accounts", sa.Column("callback_auth", sa.Text(), nullable=True))
    op.add_column("chat_agent_accounts", sa.Column("push_events", sa.Text(), nullable=True))
    op.add_column(
        "chat_agent_accounts", sa.Column("push_secret_version", sa.Integer(), nullable=True)
    )
    op.add_column(
        "chat_agent_accounts",
        sa.Column("push_secret_previous_version", sa.Integer(), nullable=True),
    )
    op.add_column(
        "chat_agent_accounts", sa.Column("push_secret_rotated_at", sa.BigInteger(), nullable=True)
    )
    op.add_column("chat_agent_outbox", sa.Column("last_http_code", sa.Integer(), nullable=True))
    op.add_column("chat_agent_outbox", sa.Column("delivered_at", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    """Drop the push columns, then the audit and escalation tables."""
    with op.batch_alter_table("chat_agent_outbox") as batch_op:
        for column in _OUTBOX_PUSH_COLUMNS:
            batch_op.drop_column(column)
    with op.batch_alter_table("chat_agent_accounts") as batch_op:
        for column in _ACCOUNT_PUSH_COLUMNS:
            batch_op.drop_column(column)
    op.drop_index("ix_approval_audit_session", table_name="approval_audit")
    op.drop_table("approval_audit")
    op.drop_index("ix_approval_escalations_status_project", table_name="approval_escalations")
    op.drop_table("approval_escalations")
