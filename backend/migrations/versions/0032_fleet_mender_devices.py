"""fleet_mender_devices: what Mender knows about each device, for the admin
console's fleet pages.

Revision ID: 0032
Revises: 0031
"""

import sqlalchemy as sa
from alembic import op

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None

# One new table that nothing but the admin console's fleet routes reads or
# writes. Code from before this revision has no query that names it.
rollback_safety = "additive"


def upgrade() -> None:
    op.create_table(
        "fleet_mender_devices",
        sa.Column("mender_device_id", sa.String(length=64), nullable=False),
        # No foreign key to nodes: Mender can know a device the registry does not.
        sa.Column("node_id", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_checkin_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("inventory_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("os_version", sa.String(length=64), nullable=True),
        sa.Column("retina_node", sa.String(length=64), nullable=True),
        sa.Column("artifact_name", sa.String(length=256), nullable=True),
        sa.Column("device_type", sa.String(length=128), nullable=True),
        sa.Column("mender_client", sa.String(length=64), nullable=True),
        sa.Column("kernel", sa.String(length=128), nullable=True),
        sa.Column("update_poll_s", sa.Integer(), nullable=True),
        sa.Column("inventory_poll_s", sa.Integer(), nullable=True),
        sa.Column("deployments_total", sa.Integer(), nullable=True),
        sa.Column("deployments_failed", sa.Integer(), nullable=True),
        sa.Column("last_deployment_name", sa.String(length=256), nullable=True),
        sa.Column("last_deployment_artifact", sa.String(length=256), nullable=True),
        sa.Column("last_deployment_status", sa.String(length=32), nullable=True),
        sa.Column("last_deployment_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_failure_name", sa.String(length=256), nullable=True),
        sa.Column("last_failure_artifact", sa.String(length=256), nullable=True),
        sa.Column("last_failure_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_failure_reason", sa.String(length=512), nullable=True),
        sa.Column("open_deployments", sa.JSON(), nullable=True),
        sa.Column("generated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reported_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.String(length=128), nullable=False),
        sa.PrimaryKeyConstraint("mender_device_id"),
    )
    # Not unique: Mender can hold two devices under one node_id, and which is
    # the node is not this table's to decide.
    op.create_index("ix_fleet_mender_devices_node_id", "fleet_mender_devices", ["node_id"])


def downgrade() -> None:
    # The table goes whole. A later upgrade starts it empty, and the fleet
    # pages show the node's own word until the next batch lands.
    op.drop_index("ix_fleet_mender_devices_node_id", table_name="fleet_mender_devices")
    op.drop_table("fleet_mender_devices")
