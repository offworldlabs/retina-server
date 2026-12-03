"""push_tokens, notification_preferences, node_push_mutes, node_push_episodes,
push_tickets and push_leases: the devices that reach node owners, what they want
to hear, and what the offline watcher has told them.

Revision ID: 0032
Revises: 0031
"""

import sqlalchemy as sa
from alembic import op

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None

# Six new tables. Code from before this revision has no query that names any
# of them, and their keys block none of its deletes: every key onto "user",
# user_sessions or nodes cascades, so a logout or an account deletion by that
# code takes the new rows with it.
rollback_safety = "additive"


def upgrade() -> None:
    op.create_table(
        "push_tokens",
        sa.Column("token", sa.String(length=255), nullable=False),
        # CHAR(36), as "user".id is: see 0001.
        sa.Column("user_id", sa.CHAR(36), nullable=False),
        sa.Column("session_id", sa.String(length=36), nullable=False),
        sa.Column("platform", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        # The token goes when its session ends, whatever ends it.
        sa.ForeignKeyConstraint(["session_id"], ["user_sessions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("token"),
    )
    op.create_index("ix_push_tokens_user_id", "push_tokens", ["user_id"])
    # One token per session.
    op.create_index("ix_push_tokens_session_id", "push_tokens", ["session_id"], unique=True)

    op.create_table(
        "push_tickets",
        # Expo's receipt id.
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("token", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["token"], ["push_tokens.token"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_push_tickets_token", "push_tickets", ["token"])
    op.create_index("ix_push_tickets_created_at", "push_tickets", ["created_at"])

    op.create_table(
        "notification_preferences",
        sa.Column("user_id", sa.CHAR(36), nullable=False),
        sa.Column("node_offline", sa.Boolean(), server_default="1", nullable=False),
        sa.Column("node_online", sa.Boolean(), server_default="1", nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )

    op.create_table(
        "node_push_mutes",
        sa.Column("user_id", sa.CHAR(36), nullable=False),
        sa.Column("node_id", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["node_id"], ["nodes.node_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", "node_id"),
    )

    op.create_table(
        "node_push_episodes",
        sa.Column("node_id", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("offline_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_heard_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        # No foreign key: the row is the node's, and must not change or go
        # when that account does.
        sa.Column("notified_user_id", sa.CHAR(36), nullable=True),
        sa.Column("notified_tenure", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_offline_push_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_offline_push_user_id", sa.CHAR(36), nullable=True),
        sa.ForeignKeyConstraint(["node_id"], ["nodes.node_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("node_id"),
    )

    op.create_table(
        "push_leases",
        sa.Column("name", sa.String(length=32), nullable=False),
        sa.Column("holder", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("name"),
    )


def downgrade() -> None:
    # Every registered device, preference and mute goes, and the watcher's
    # record of what it sent. A later upgrade starts them empty, which reads
    # as both pushes on, no node muted and no node observed yet. Tickets go
    # before the tokens they point at.
    op.drop_table("push_leases")
    op.drop_table("node_push_episodes")
    op.drop_table("node_push_mutes")
    op.drop_table("notification_preferences")
    op.drop_index("ix_push_tickets_created_at", table_name="push_tickets")
    op.drop_index("ix_push_tickets_token", table_name="push_tickets")
    op.drop_table("push_tickets")
    op.drop_index("ix_push_tokens_session_id", table_name="push_tokens")
    op.drop_index("ix_push_tokens_user_id", table_name="push_tokens")
    op.drop_table("push_tokens")
