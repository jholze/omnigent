"""Keep existing agent accounts eligible for scoped approvals."""

import sqlalchemy as sa
from alembic import op

revision = "am1a2b3c4d5e"
down_revision = "us9a0b1c2d3e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "chat_agent_accounts",
        sa.Column("approval_member", sa.Boolean(), nullable=False, server_default=sa.true()),
    )


def downgrade() -> None:
    with op.batch_alter_table("chat_agent_accounts") as batch_op:
        batch_op.drop_column("approval_member")
