"""node_link_requests, desktops and probation_evidence: computers linked to their
owner by a code, and what shows whether a node on probation can be trusted.

Revision ID: 0039
Revises: 0038
"""

import sqlalchemy as sa
from alembic import op

revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None

# Three new tables. Code from before this revision has no query that names them.
rollback_safety = "additive"


def upgrade() -> None:
    op.create_table(
        "node_link_requests",
        # SHA-256 hex of the device code the computer holds.
        sa.Column("device_hash", sa.String(length=64), nullable=False),
        # HMAC-SHA256 hex under the server's secret, as source_hash and
        # ipv6_48_hash are behind their address family.
        sa.Column("user_code_hash", sa.String(length=64), nullable=False),
        sa.Column("machine_hash", sa.String(length=64), nullable=False),
        sa.Column("device_type", sa.String(length=32), nullable=False),
        sa.Column("app_version", sa.String(length=32), nullable=True),
        sa.Column("source_hash", sa.String(length=80), nullable=False),
        sa.Column("ipv6_48_hash", sa.String(length=80), nullable=True),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("expires_at", sa.Float(), nullable=False),
        sa.Column("answered_at", sa.Float(), nullable=True),
        sa.Column("user_id", sa.String(length=255), nullable=True),
        sa.Column("choice", sa.String(length=16), nullable=True),
        sa.Column("chosen_node_id", sa.String(length=32), nullable=True),
        sa.Column("node_id", sa.String(length=32), nullable=True),
        sa.Column("registered_at", sa.Float(), nullable=True),
        sa.PrimaryKeyConstraint("device_hash"),
    )
    op.create_index("ix_node_link_requests_user_code_hash", "node_link_requests", ["user_code_hash"], unique=True)
    op.create_index("ix_node_link_requests_expires_at", "node_link_requests", ["expires_at"])
    op.create_index("ix_node_link_requests_user_id", "node_link_requests", ["user_id"])
    op.create_index("ix_node_link_requests_node_id", "node_link_requests", ["node_id"])

    op.create_table(
        "desktops",
        sa.Column("node_id", sa.String(length=32), nullable=False),
        sa.Column("machine_hash", sa.String(length=64), nullable=True),
        sa.Column("device_type", sa.String(length=32), nullable=False),
        sa.Column("app_version", sa.String(length=32), nullable=True),
        sa.Column("linked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("epoch", sa.Integer(), server_default="0", nullable=False),
        sa.Column("epoch_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("trust_state", sa.String(length=16), server_default="probation", nullable=False),
        sa.Column("anchor_rx_lat", sa.Float(), nullable=True),
        sa.Column("anchor_rx_lon", sa.Float(), nullable=True),
        sa.Column("anchor_tx_lat", sa.Float(), nullable=True),
        sa.Column("anchor_tx_lon", sa.Float(), nullable=True),
        sa.Column("anchor_tx_callsign", sa.String(length=32), nullable=True),
        sa.Column("released_by_user_id", sa.String(length=255), nullable=True),
        sa.Column("released_owned_since", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["node_id"], ["nodes.node_id"]),
        sa.PrimaryKeyConstraint("node_id"),
    )
    op.create_index("ix_desktops_machine_hash", "desktops", ["machine_hash"])
    op.create_index("ix_desktops_released_by_user_id", "desktops", ["released_by_user_id"])

    op.create_table(
        "probation_evidence",
        sa.Column("node_id", sa.String(length=32), nullable=False),
        sa.Column("epoch", sa.Integer(), nullable=False),
        sa.Column("day", sa.String(length=10), nullable=False),
        sa.Column("frames", sa.Integer(), server_default="0", nullable=False),
        sa.Column("detections", sa.Integer(), server_default="0", nullable=False),
        sa.Column("minutes_online", sa.Integer(), server_default="0", nullable=False),
        sa.Column("looks", sa.Integer(), server_default="0", nullable=False),
        sa.Column("matches", sa.Integer(), server_default="0", nullable=False),
        sa.Column("chance_matches", sa.Integer(), server_default="0", nullable=False),
        sa.Column("delay_error_sum", sa.Float(), server_default="0", nullable=False),
        sa.Column("delay_error_sq_sum", sa.Float(), server_default="0", nullable=False),
        sa.Column("doppler_error_sum", sa.Float(), server_default="0", nullable=False),
        sa.Column("doppler_error_sq_sum", sa.Float(), server_default="0", nullable=False),
        sa.Column("delay_histogram", sa.JSON(), server_default="[]", nullable=False),
        sa.Column("doppler_histogram", sa.JSON(), server_default="[]", nullable=False),
        sa.Column("wide_delay_histogram", sa.JSON(), server_default="[]", nullable=False),
        sa.Column("aircraft", sa.JSON(), server_default="{}", nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["node_id"], ["nodes.node_id"]),
        sa.PrimaryKeyConstraint("node_id", "epoch", "day"),
    )


def downgrade() -> None:
    # Desktop nodes keep their nodes rows, tokens, configurations and claims,
    # but which computer each runs on and how far it was trusted are gone:
    # upgraded again, every one is on probation until its owner links it anew.
    op.drop_table("probation_evidence")
    op.drop_index("ix_desktops_released_by_user_id", table_name="desktops")
    op.drop_index("ix_desktops_machine_hash", table_name="desktops")
    op.drop_table("desktops")
    op.drop_index("ix_node_link_requests_node_id", table_name="node_link_requests")
    op.drop_index("ix_node_link_requests_user_id", table_name="node_link_requests")
    op.drop_index("ix_node_link_requests_expires_at", table_name="node_link_requests")
    op.drop_index("ix_node_link_requests_user_code_hash", table_name="node_link_requests")
    op.drop_table("node_link_requests")
