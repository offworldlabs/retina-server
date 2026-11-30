"""What an owner has set up for push notifications: the device of each app
session, the two node pushes they want, and the nodes they have muted.

The tables are core/push.py's. A token is written against the session that
registered it and goes when that session ends, by the foreign key and nothing
here. routes/owner.py answers these.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import delete, exists, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from core.push import NodePushMute, NotificationPreference, PushToken
from core.users import async_session_maker


class TokenNotStored(RuntimeError):
    """The database would not take a push token just now. Its text never
    quotes the token."""


@dataclass(frozen=True)
class Preferences:
    """Which node pushes an account wants."""

    node_offline: bool
    node_online: bool


async def register_token(user_id: str, session_id: str, token: str, platform: str) -> bool:
    """Bind `token` to the account and the app session asking, as that session's one token.

    A token the session had before is replaced. One already known under another
    session, or another account, moves here: Expo hands a device the same token
    whoever signs in on it. Moved in place rather than deleted and written
    again, since a delete would take the token's unread receipts with it.

    False, having written nothing, when the session or the account has gone
    since the request was resolved. TokenNotStored, having written nothing,
    when the database fails otherwise, as when it is locked.
    """
    now = datetime.now(UTC)
    try:
        async with async_session_maker() as db:
            async with db.begin():
                # First, as the session may hold one token only, and the write
                # lock it takes keeps the two statements together.
                await db.execute(delete(PushToken).where(PushToken.session_id == session_id, PushToken.token != token))
                await db.execute(
                    sqlite_insert(PushToken)
                    .values(
                        token=token,
                        user_id=user_id,
                        session_id=session_id,
                        platform=platform,
                        created_at=now,
                        updated_at=now,
                    )
                    .on_conflict_do_update(
                        index_elements=[PushToken.token],
                        set_={"user_id": user_id, "session_id": session_id, "platform": platform, "updated_at": now},
                    )
                )
    except IntegrityError:
        # The session or the account the foreign keys name is no longer there.
        return False
    except SQLAlchemyError as error:
        # Its text would quote the statements' parameters, the token among
        # them; the driver's own message does not.
        cause = getattr(error, "orig", None) or type(error).__name__
        raise TokenNotStored(f"Could not store a push token: {cause}") from None
    return True


async def unregister_token(session_id: str) -> None:
    """Forget the session's token, if it has one."""
    async with async_session_maker() as db:
        async with db.begin():
            await db.execute(delete(PushToken).where(PushToken.session_id == session_id))


def _choice(user_id: str):
    return select(NotificationPreference.node_offline, NotificationPreference.node_online).where(
        NotificationPreference.user_id == user_id
    )


async def preferences(user_id: str) -> Preferences:
    """The account's choice, both on for an account that has never made one."""
    async with async_session_maker() as db:
        row = (await db.execute(_choice(user_id))).first()
    return Preferences(True, True) if row is None else Preferences(row.node_offline, row.node_online)


async def change_preferences(user_id: str, *, node_offline: bool | None, node_online: bool | None) -> Preferences:
    """Set the pushes given, leave the one given as None as it was, and answer
    the choice as it now stands. Nothing is written when neither is given."""
    changes = {
        name: value
        for name, value in (("node_offline", node_offline), ("node_online", node_online))
        if value is not None
    }
    if not changes:
        return await preferences(user_id)
    now = datetime.now(UTC)
    async with async_session_maker() as db:
        async with db.begin():
            # A first change writes the row, the push it leaves out taking the
            # default it already read as.
            await db.execute(
                sqlite_insert(NotificationPreference)
                .values(user_id=user_id, updated_at=now, **changes)
                .on_conflict_do_update(
                    index_elements=[NotificationPreference.user_id], set_={**changes, "updated_at": now}
                )
            )
            row = (await db.execute(_choice(user_id))).one()
    return Preferences(row.node_offline, row.node_online)


def _mute(user_id: str, node_id: str):
    return (NodePushMute.user_id == user_id) & (NodePushMute.node_id == node_id)


async def muted(user_id: str, node_id: str) -> bool:
    """Whether the account has muted the node."""
    async with async_session_maker() as db:
        return bool(await db.scalar(select(exists().where(_mute(user_id, node_id)))))


async def set_muted(user_id: str, node_id: str, mute: bool) -> bool:
    """Mute the node for the account, or unmute it, and answer whether it is muted now.

    Not muted after all when there is no account row to mute it for, as for an
    Access identity, which no push reaches anyway, or when the node has gone.
    """
    try:
        async with async_session_maker() as db:
            async with db.begin():
                if not mute:
                    await db.execute(delete(NodePushMute).where(_mute(user_id, node_id)))
                    return False
                await db.execute(
                    sqlite_insert(NodePushMute)
                    .values(user_id=user_id, node_id=node_id, created_at=datetime.now(UTC))
                    .on_conflict_do_nothing()
                )
    except IntegrityError:
        return False
    return True
