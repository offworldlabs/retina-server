"""Push notifications to node owners: the devices that reach them, what they want
to hear, and the offline watcher's record of what it has told them.

- `push_tokens`: an Expo push token, bound to the account and to the app session
  that registered it. One token per session.
- `notification_preferences`: an account's choice of the two node pushes. No row
  reads as both on.
- `node_push_mutes`: a node its owner has silenced.
- `node_push_episodes`: the watcher's last observation of a node, and whom it
  told about the current offline episode.
- `push_tickets`: messages Expo accepted whose receipt has not been read yet.
- `push_leases`: which process may run the watcher, until when.

`Delivery` is what the sender reports of each notification, which settles the
watcher's claim on it.

A token lives exactly as long as its session: logout, revocation, expiry and
account deletion all delete session rows, and ON DELETE CASCADE takes the token
and its tickets with them. An account's preferences and mutes go with the
account, and a node's mutes and episode with the node.
"""

from datetime import datetime
from enum import Enum

from sqlalchemy import CHAR, Boolean, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from core.timestamps import UTCDateTime
from core.users import Base


class PushToken(Base):
    """A device an account is reached on, through the app session that registered
    it. Goes with that session, or with the account."""

    __tablename__ = "push_tokens"

    # Expo's own spelling, ExponentPushToken[...] or ExpoPushToken[...].
    token: Mapped[str] = mapped_column(String(255), primary_key=True)
    # CHAR(36), as "user".id is stored on SQLite.
    user_id: Mapped[str] = mapped_column(CHAR(36), ForeignKey("user.id", ondelete="CASCADE"), index=True)
    session_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("user_sessions.id", ondelete="CASCADE"), unique=True, index=True
    )
    # "ios" or "android".
    platform: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class NotificationPreference(Base):
    """Which node pushes an account wants. Written on its first change, so an
    account without a row gets both; goes with the account."""

    __tablename__ = "notification_preferences"

    user_id: Mapped[str] = mapped_column(CHAR(36), ForeignKey("user.id", ondelete="CASCADE"), primary_key=True)
    node_offline: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    node_online: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())


class NodePushMute(Base):
    """One node an account hears nothing about. Goes with the account or the node."""

    __tablename__ = "node_push_mutes"

    user_id: Mapped[str] = mapped_column(CHAR(36), ForeignKey("user.id", ondelete="CASCADE"), primary_key=True)
    node_id: Mapped[str] = mapped_column(String(32), ForeignKey("nodes.node_id", ondelete="CASCADE"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())


class NodePushEpisode(Base):
    """What the watcher last saw of an owned node, and whom it told about the
    offline episode in progress. Goes with the node.

    `changed_at` is when the watcher recorded `status`, and also the version a
    write compares against, so two writers cannot both claim one transition.
    """

    __tablename__ = "node_push_episodes"

    node_id: Mapped[str] = mapped_column(String(32), ForeignKey("nodes.node_id", ondelete="CASCADE"), primary_key=True)
    # "online", "pending", "sending" or "offline": services/push_watcher.py
    # says what each means.
    status: Mapped[str] = mapped_column(String(16))
    changed_at: Mapped[datetime] = mapped_column(UTCDateTime())
    # The node's last-heard time when the current offline episode began.
    offline_since: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    # The node's latest heartbeat seen in the episode, which a push counts the
    # silence from.
    last_heard_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    # How many times the episode's "offline" push has gone to the sender.
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Who got this episode's "offline" push, null while nobody has, and while
    # the row is "sending" the account it is claimed for. No foreign key: the
    # row is the node's, and must not change or go when that account does.
    notified_user_id: Mapped[str | None] = mapped_column(CHAR(36), nullable=True)
    # That account's tenure start when it was told, so a later tenure of the
    # same account is not taken for the one that heard.
    notified_tenure: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    # The last "offline" push for the node, and the account it went to, whose
    # cooldown counts from it. Kept across episodes.
    last_offline_push_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_offline_push_user_id: Mapped[str | None] = mapped_column(CHAR(36), nullable=True)


class Delivery(Enum):
    """What became of one notification, as the sender reports it: of its
    messages, the first of ACCEPTED, UNKNOWN, RETRY and FINAL that any had."""

    #: Expo took at least one of its messages.
    ACCEPTED = "accepted"
    #: One may have been taken: its request may have reached Expo, and the
    #: answer was lost on the way back or could not be read. Never sent again,
    #: and owed no "back online".
    UNKNOWN = "unknown"
    #: None was taken, nor can have been, for a reason that may clear: each
    #: of the sender's tries met a connect failure, a rate limit (429) or a
    #: server error (5xx), Expo answered MessageRateExceeded, or the send
    #: raised before any request.
    RETRY = "retry"
    #: None was taken, and sending again would not change that: no live
    #: device, a refusal, or an error ticket of any other kind.
    FINAL = "final"


class PushTicket(Base):
    """A message Expo accepted, waiting for its receipt. Goes once the receipt is
    read, or with the token it was sent to."""

    __tablename__ = "push_tickets"

    # Expo's receipt id.
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    token: Mapped[str] = mapped_column(String(255), ForeignKey("push_tokens.token", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)


class PushLease(Base):
    """Which process may do one job alone, until `expires_at`. A lease that has
    expired is free to take."""

    __tablename__ = "push_leases"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    holder: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())
