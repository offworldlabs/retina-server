"""node_reregister_approvals and node_reregister_holds: the approvals that let
a registered node register again, and its attempts that waited for one.

Revision ID: 0032
Revises: 0031
"""

import sqlalchemy as sa
from alembic import op

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None

# Two new tables. Code from before this revision has no query that names
# either of them.
rollback_safety = "additive"


def upgrade() -> None:
    op.create_table(
        "node_reregister_approvals",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("node_id", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("granted_by_role", sa.String(length=8), nullable=False),
        sa.Column("granted_by_user_id", sa.String(length=255), nullable=True),
        sa.Column("granted_by", sa.String(length=255), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_by", sa.String(length=255), nullable=True),
        sa.CheckConstraint("granted_by_role IN ('owner', 'admin')", name="ck_node_reregister_approvals_role"),
        sa.ForeignKeyConstraint(["node_id"], ["nodes.node_id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_node_reregister_approvals_node_id", "node_reregister_approvals", ["node_id"])
    # One row per node that is neither used nor cancelled, expired or not.
    # Closed rows stay beside it as the record.
    op.create_index(
        "ux_node_reregister_approvals_open",
        "node_reregister_approvals",
        ["node_id"],
        unique=True,
        sqlite_where=sa.text("used_at IS NULL AND cancelled_at IS NULL"),
    )

    op.create_table(
        "node_reregister_holds",
        sa.Column("node_id", sa.String(length=32), nullable=False),
        sa.Column("last_held_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_mailed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["node_id"], ["nodes.node_id"]),
        sa.PrimaryKeyConstraint("node_id"),
    )


def downgrade() -> None:
    # Every approval and held attempt goes. A later upgrade starts both tables
    # empty, so a node waiting for an approval needs it given again.
    op.drop_table("node_reregister_holds")
    op.drop_index("ux_node_reregister_approvals_open", table_name="node_reregister_approvals")
    op.drop_index("ix_node_reregister_approvals_node_id", table_name="node_reregister_approvals")
    op.drop_table("node_reregister_approvals")
