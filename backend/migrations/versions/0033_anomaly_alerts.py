"""anomaly_alert_settings, anomaly_alert_locations, anomaly_alerts and
anomaly_alert_objects: who wants anomaly alerts and from where, and what the
alert watcher has told them.

Revision ID: 0033
Revises: 0032
"""

import sqlalchemy as sa
from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None

# Four new tables, and three triggers on them. Code from before this revision has
# no query that names any of them, and their keys block none of its deletes:
# every key onto "user" or user_sessions cascades, so a logout or an account
# deletion by that code takes the new rows with it, and the triggers go with the
# tables they sit on. Rolling the code back past this revision after alerts
# were on leaves these rows in users.db, where the older daily backup copies
# them off-host without the scrub, so downgrade to 0032 (or empty the three
# account tables) before that image's next backup.
rollback_safety = "additive"


# A copy of core/anomaly_alerts.py's: a revision imports nothing from the app.
# The parity test in tests/test_migrations.py holds the two to the same statements.
_SCRUB = """
            UPDATE anomaly_alerts
            SET path_json = NULL, first_t = NULL, last_t = NULL, first_az_deg = NULL, first_el_deg = NULL,
                first_range_m = NULL
            WHERE user_id = {account} AND (path_json IS NOT NULL OR first_t IS NOT NULL);
"""
_FORGET_LOOK = """
            UPDATE anomaly_alerts
            SET first_t = NULL, last_t = NULL, first_az_deg = NULL, first_el_deg = NULL, first_range_m = NULL
            WHERE user_id = {account} AND first_t IS NOT NULL;
"""
_TRIGGERS = (
    """
        CREATE TRIGGER tr_anomaly_alert_locations_gone
        AFTER DELETE ON anomaly_alert_locations
        FOR EACH ROW
        BEGIN{scrub}
        END
        """.format(scrub=_SCRUB.format(account="OLD.user_id")),
    """
        CREATE TRIGGER tr_anomaly_alert_locations_moved
        AFTER UPDATE OF lat, lon ON anomaly_alert_locations
        FOR EACH ROW
        WHEN NEW.lat IS NOT OLD.lat OR NEW.lon IS NOT OLD.lon
        BEGIN{scrub}
        END
        """.format(scrub=_FORGET_LOOK.format(account="NEW.user_id")),
    """
        CREATE TRIGGER tr_anomaly_alert_settings_moved
        AFTER UPDATE OF mode, fixed_lat, fixed_lon ON anomaly_alert_settings
        FOR EACH ROW
        WHEN NEW.mode IS NOT OLD.mode
            OR (NEW.mode = 'fixed' AND (NEW.fixed_lat IS NOT OLD.fixed_lat OR NEW.fixed_lon IS NOT OLD.fixed_lon))
        BEGIN{scrub}
        END
        """.format(scrub=_FORGET_LOOK.format(account="NEW.user_id")),
)


def upgrade() -> None:
    op.create_table(
        "anomaly_alert_settings",
        # CHAR(36), as "user".id is: see 0001.
        sa.Column("user_id", sa.CHAR(36), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default="0", nullable=False),
        sa.Column("mode", sa.String(length=8), server_default="live", nullable=False),
        sa.Column("fixed_lat", sa.Float(), nullable=True),
        sa.Column("fixed_lon", sa.Float(), nullable=True),
        sa.Column("max_distance_km", sa.Float(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )
    # The watcher's box around a predicted path is a latitude range scan.
    op.create_index("ix_anomaly_alert_settings_fixed_lat", "anomaly_alert_settings", ["fixed_lat"])

    op.create_table(
        "anomaly_alert_locations",
        sa.Column("user_id", sa.CHAR(36), nullable=False),
        sa.Column("session_id", sa.String(length=36), nullable=False),
        sa.Column("lat", sa.Float(), nullable=False),
        sa.Column("lon", sa.Float(), nullable=False),
        sa.Column("accuracy_m", sa.Float(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        # The location goes when the session that sent it ends, whatever ends it.
        sa.ForeignKeyConstraint(["session_id"], ["user_sessions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )
    op.create_index("ix_anomaly_alert_locations_session_id", "anomaly_alert_locations", ["session_id"])
    op.create_index("ix_anomaly_alert_locations_lat", "anomaly_alert_locations", ["lat"])
    op.create_index("ix_anomaly_alert_locations_observed_at", "anomaly_alert_locations", ["observed_at"])

    op.create_table(
        "anomaly_alerts",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("user_id", sa.CHAR(36), nullable=False),
        sa.Column("object_id", sa.String(length=64), nullable=False),
        sa.Column("episode_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        # What says where the account was: null once delivery is settled or the
        # location they were computed for has gone or moved, the path once it
        # can no longer be read.
        sa.Column("first_t", sa.DateTime(timezone=True), nullable=True),
        sa.Column("first_az_deg", sa.Float(), nullable=True),
        sa.Column("first_el_deg", sa.Float(), nullable=True),
        sa.Column("first_range_m", sa.Float(), nullable=True),
        # The last predicted moment the object is visible from the account's
        # location; no push goes after it.
        sa.Column("last_t", sa.DateTime(timezone=True), nullable=True),
        sa.Column("path_json", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        # One alert per account, object and episode.
        sa.UniqueConstraint("user_id", "object_id", "episode_started_at", name="uq_anomaly_alerts_user_object_episode"),
    )
    op.create_index("ix_anomaly_alerts_user_id_created_at", "anomaly_alerts", ["user_id", "created_at"])

    op.create_table(
        "anomaly_alert_objects",
        sa.Column("object_id", sa.String(length=64), nullable=False),
        sa.Column("episode_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("object_id"),
    )
    for trigger in _TRIGGERS:
        op.execute(trigger)


def downgrade() -> None:
    # Every alert setting, location and alert goes, and the watcher's record of
    # each object's episode, and the triggers with the tables they sit on. A
    # later upgrade starts them empty, which reads as alerts off for every
    # account and no episode open.
    op.drop_table("anomaly_alert_objects")
    op.drop_index("ix_anomaly_alerts_user_id_created_at", table_name="anomaly_alerts")
    op.drop_table("anomaly_alerts")
    op.drop_index("ix_anomaly_alert_locations_observed_at", table_name="anomaly_alert_locations")
    op.drop_index("ix_anomaly_alert_locations_lat", table_name="anomaly_alert_locations")
    op.drop_index("ix_anomaly_alert_locations_session_id", table_name="anomaly_alert_locations")
    op.drop_table("anomaly_alert_locations")
    op.drop_index("ix_anomaly_alert_settings_fixed_lat", table_name="anomaly_alert_settings")
    op.drop_table("anomaly_alert_settings")
