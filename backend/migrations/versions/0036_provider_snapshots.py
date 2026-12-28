"""provider_snapshots: the last answer each upstream provider query gave, and
when any process may fetch it again.

Revision ID: 0036
Revises: 0035
"""

import sqlalchemy as sa
from alembic import op

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None

# One new table. Code from before this revision has no query that names it.
rollback_safety = "additive"


def upgrade() -> None:
    op.create_table(
        "provider_snapshots",
        sa.Column("key", sa.String(length=64), nullable=False),
        # Null until the first fetch that succeeds: a lease or a failed attempt
        # writes the row before any body arrives.
        sa.Column("body", sa.LargeBinary(), nullable=True),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_fetch_at", sa.DateTime(timezone=True), nullable=False),
        # Null when the latest attempt got no HTTP answer.
        sa.Column("last_status", sa.Integer(), nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("key"),
    )


def downgrade() -> None:
    # Copies of upstream answers only. A later upgrade starts the table empty,
    # and the first request for each key fetches it again.
    op.drop_table("provider_snapshots")
