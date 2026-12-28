"""The key a node proved: when it last registered with a signature, at its
latest held attempt, and the one an approval is good for.

Revision ID: 0033
Revises: 0032
"""

import sqlalchemy as sa
from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None

# Three nullable columns with no default. Code from before this revision has no
# query that names them, and every existing row reads null: no key proved, and
# an approval that is good for any.
rollback_safety = "additive"


def upgrade() -> None:
    op.add_column("nodes", sa.Column("proved_key_fingerprint", sa.String(length=64), nullable=True))
    op.add_column("node_reregister_holds", sa.Column("proved_key_fingerprint", sa.String(length=64), nullable=True))
    op.add_column("node_reregister_approvals", sa.Column("key_fingerprint", sa.String(length=64), nullable=True))


def downgrade() -> None:
    # An open approval given for one key is then good for any, and a later
    # upgrade starts with no key proved. Dropped in place rather than in batch
    # mode, which would rebuild nodes under every table that references it.
    op.drop_column("node_reregister_approvals", "key_fingerprint")
    op.drop_column("node_reregister_holds", "proved_key_fingerprint")
    op.drop_column("nodes", "proved_key_fingerprint")
