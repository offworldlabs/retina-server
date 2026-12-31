"""sign_in_requests: each asking for a sign-in mail, and what the code in that
mail is checked against.

Revision ID: 0038
Revises: 0037
"""

import sqlalchemy as sa
from alembic import op

revision = "0038"
down_revision = "0037"
branch_labels = None
depends_on = None

# One new table. Code from before this revision has no query that names it.
rollback_safety = "additive"


def upgrade() -> None:
    op.create_table(
        "sign_in_requests",
        # SHA-256 hex of the handle the client that asked was given.
        sa.Column("handle_hash", sa.String(length=64), nullable=False),
        # HMAC-SHA256 hex under that handle, as code_hash is.
        sa.Column("address_hash", sa.String(length=64), nullable=False),
        # magic_links.token_hash of the link in the same mail. No foreign key:
        # a link's row is deleted when the link dies, and this row stays.
        sa.Column("link_hash", sa.String(length=64), nullable=True),
        sa.Column("code_hash", sa.String(length=64), nullable=True),
        sa.Column("tries", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("expires_at", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("handle_hash"),
    )
    op.create_index("ix_sign_in_requests_expires_at", "sign_in_requests", ["expires_at"])


def downgrade() -> None:
    # Requests that live 15 minutes. The codes in the mails already out stop
    # working; the links beside them are in magic_links and keep working.
    op.drop_index("ix_sign_in_requests_expires_at", table_name="sign_in_requests")
    op.drop_table("sign_in_requests")
