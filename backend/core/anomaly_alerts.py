"""Anomaly alerts: which accounts want to hear of an anomalous object they could
see, from where, and what the alert watcher has told them.

- `anomaly_alert_settings`: an account's choice: alerts on or off, from its live
  location or a fixed one, and how far away it cares. No row reads as off.
- `anomaly_alert_locations`: the account's latest live location, as the app
  reported it.
- `anomaly_alerts`: one alert to one account about one object's anomalous
  episode, and the prediction it was sent on.
- `anomaly_alert_objects`: the episode each anomalous object is in, so a restart
  does not open a new one.

An account's coordinates are stored in two places only: `fixed_lat`/`fixed_lon`
on its settings, and its location row. An alert stores none, but its look angles
read against its path, the object's position at that moment, place the account
where it was. So an alert row keeps them no longer than it is of use:
- the watcher clears the look angles when the alert's delivery is settled, and
  the path once the prediction can no longer be read;
- the triggers below clear the look angles when the account's place changes, and
  the path too when its location goes, in the statement that deletes or moves the
  location, whoever writes it. They never touch an alert's status.

A location lives no longer than the app session that sent it: logout,
revocation, expiry and account deletion all delete session rows, and ON DELETE
CASCADE takes the location with them. Settings and alerts go with the account.
"""

from datetime import datetime

from sqlalchemy import (
    CHAR,
    DDL,
    Boolean,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    delete,
    event,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from core.timestamps import UTCDateTime
from core.users import Base


class AnomalyAlertSetting(Base):
    """Whether an account wants anomaly alerts, and from where. Written on its
    first change, so an account without a row has them off; goes with the account."""

    __tablename__ = "anomaly_alert_settings"

    # CHAR(36), as "user".id is stored on SQLite.
    user_id: Mapped[str] = mapped_column(CHAR(36), ForeignKey("user.id", ondelete="CASCADE"), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # "live" (the account's location row) or "fixed" (fixed_lat/fixed_lon).
    mode: Mapped[str] = mapped_column(String(8), default="live", server_default="live")
    # Null while no fixed location is set. Latitude is indexed so the watcher's
    # box around a predicted path is a range scan.
    fixed_lat: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    fixed_lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    # The farthest an object may be for the account to hear of it, null for the
    # deployment's own maximum.
    max_distance_km: Mapped[float | None] = mapped_column(Float, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class AnomalyAlertLocation(Base):
    """The account's latest live location, bound to the app session that sent it.
    Goes with that session, or with the account."""

    __tablename__ = "anomaly_alert_locations"

    user_id: Mapped[str] = mapped_column(CHAR(36), ForeignKey("user.id", ondelete="CASCADE"), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(36), ForeignKey("user_sessions.id", ondelete="CASCADE"), index=True)
    # Indexed for the same range scan as fixed_lat.
    lat: Mapped[float] = mapped_column(Float, index=True)
    lon: Mapped[float] = mapped_column(Float)
    # The device's own estimate of its error, in metres.
    accuracy_m: Mapped[float] = mapped_column(Float)
    # When the device took the fix, by its own clock, and when the server stored
    # it. A fix is as old as the earlier of the two says, so a device clock that
    # runs ahead cannot keep one fresh.
    observed_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime())


class AnomalyAlert(Base):
    """One alert to one account about one object's anomalous episode, and the
    prediction it was sent on. Goes with the account."""

    __tablename__ = "anomaly_alerts"
    __table_args__ = (
        # One alert per account, object and episode: the watcher claims one by
        # an insert, and this refuses the second.
        UniqueConstraint("user_id", "object_id", "episode_started_at", name="uq_anomaly_alerts_user_object_episode"),
        # An account's alerts by time, for its hourly cap.
        Index("ix_anomaly_alerts_user_id_created_at", "user_id", "created_at"),
    )

    # Random and url-safe: the alert's push carries it, and its prediction is
    # read by it.
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[str] = mapped_column(CHAR(36), ForeignKey("user.id", ondelete="CASCADE"))
    # The object's "hex" in the public feed.
    object_id: Mapped[str] = mapped_column(String(64))
    # Which of the object's episodes: anomaly_alert_objects.episode_started_at.
    episode_started_at: Mapped[datetime] = mapped_column(UTCDateTime())
    # Where its delivery stands; the alert watcher says what each value means.
    status: Mapped[str] = mapped_column(String(16))
    # How many times its push has gone to the sender.
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    # The first predicted moment the object is visible from the account's
    # location, and where to look then: LOOK_COLUMNS. Null once delivery is
    # settled, or the place they were computed for has changed. A pending alert
    # without them waits for a sighting from where the account is now; with them
    # it is sent again.
    first_t: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    first_az_deg: Mapped[float | None] = mapped_column(Float, nullable=True)
    first_el_deg: Mapped[float | None] = mapped_column(Float, nullable=True)
    first_range_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    # The last predicted moment the object is visible from the account's
    # location; no push goes after it.
    last_t: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    # The object's predicted path, as JSON. Null once the prediction can no
    # longer be read, or the account's live location has gone.
    path_json: Mapped[str | None] = mapped_column(Text, nullable=True)


#: The columns of an alert that say where its account was, with the moments they
#: hold for. Cleared together when delivery settles.
LOOK_COLUMNS = ("first_t", "last_t", "first_az_deg", "first_el_deg", "first_range_m")


class AnomalyAlertObject(Base):
    """The anomalous episode an object is in: when it began, and when the object
    was last seen flagged. Kept so a restart does not open a new episode."""

    __tablename__ = "anomaly_alert_objects"

    object_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    episode_started_at: Mapped[datetime] = mapped_column(UTCDateTime())
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime())


async def delete_account_alert_data(db: AsyncSession, user_id: str) -> None:
    """Delete an account's alert settings, location and alerts on the caller's
    session, without committing: the caller's transaction decides.

    For a deactivation, which keeps the account row, so its cascades never fire.
    `user_id` is the account's own spelling, as "user".id stores it.
    """
    for model in (AnomalyAlert, AnomalyAlertLocation, AnomalyAlertSetting):
        await db.execute(delete(model).where(model.user_id == user_id))


# An alert is computed from one place of its account, and keeps nothing of it past
# that place. When the live location is deleted (logout, revocation or expiry of
# the session that sent it, staleness, alerts off or fixed, the account going),
# the account's alerts lose their path and look angles. When it moves, or the
# settings change the place it is read from (the mode, or the fixed point while
# the mode is fixed), they lose their look angles only: the path is the
# object's, and the prediction route reads the steps from where the account is
# now. The triggers clear what an alert holds of a place and never decide its
# status, which is the watcher's: a pending alert that lost its look waits for a
# sighting from where the account is now, and a push already handed to the
# sender settles by its real outcome. Triggers rather than the writers doing it,
# since a session's end deletes the location by a foreign key's cascade, which no
# code of ours sees. Migration 0033 creates these on a migrated database, and
# these listeners on one create_all builds; the parity test in
# tests/test_migrations.py holds the two to the same statements.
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
    (
        AnomalyAlertLocation,
        """
        CREATE TRIGGER tr_anomaly_alert_locations_gone
        AFTER DELETE ON anomaly_alert_locations
        FOR EACH ROW
        BEGIN{scrub}
        END
        """.format(scrub=_SCRUB.format(account="OLD.user_id")),
    ),
    (
        AnomalyAlertLocation,
        """
        CREATE TRIGGER tr_anomaly_alert_locations_moved
        AFTER UPDATE OF lat, lon ON anomaly_alert_locations
        FOR EACH ROW
        WHEN NEW.lat IS NOT OLD.lat OR NEW.lon IS NOT OLD.lon
        BEGIN{scrub}
        END
        """.format(scrub=_FORGET_LOOK.format(account="NEW.user_id")),
    ),
    (
        AnomalyAlertSetting,
        """
        CREATE TRIGGER tr_anomaly_alert_settings_moved
        AFTER UPDATE OF mode, fixed_lat, fixed_lon ON anomaly_alert_settings
        FOR EACH ROW
        WHEN NEW.mode IS NOT OLD.mode
            OR (NEW.mode = 'fixed' AND (NEW.fixed_lat IS NOT OLD.fixed_lat OR NEW.fixed_lon IS NOT OLD.fixed_lon))
        BEGIN{scrub}
        END
        """.format(scrub=_FORGET_LOOK.format(account="NEW.user_id")),
    ),
)
for _model, _trigger in _TRIGGERS:
    event.listen(_model.__table__, "after_create", DDL(_trigger).execute_if(dialect="sqlite"))
