"""When a desktop's next epoch starts, on probation, and starting it.

An epoch is the stretch over which what a desktop sends can be weighed as one:
the same computer, the same owner, the same two positions. An administrator
graduates one epoch, never the node, so whatever starts another takes the trust
away with it.
"""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from config.constants import node_fuzz_site_km
from core.nodes import Desktop, NodeEvent
from services.geo import haversine_km
from services.node_config import canonical_config

# The node_events actor of an epoch the node itself started, by its
# configuration or by running on two computers at once.
NODE_ACTOR = "node"

# Events a node may write itself in an hour. A configuration can change many
# times a second, and each move starts an epoch, but a history of them all would
# say no more and grow without end.
_OWN_EVENTS_PER_HOUR = 20

# What a configuration is weighed against. All of it is in the condition of the
# write that follows, so nothing is written on a reading that no longer holds.
_WEIGHED = (
    Desktop.epoch,
    Desktop.anchor_rx_lat,
    Desktop.anchor_rx_lon,
    Desktop.anchor_tx_lat,
    Desktop.anchor_tx_lon,
    Desktop.anchor_tx_callsign,
)


def _anchors(config: Mapping[str, Any]) -> dict[str, Any]:
    """The anchors an epoch started at `config` has, None for what it leaves out.

    Read as every other reader of a configuration places the node, so the 0, 0
    that stands for an unknown position is none here either.
    """
    placed = canonical_config(dict(config))
    return {
        "anchor_rx_lat": placed["rx_lat"],
        "anchor_rx_lon": placed["rx_lon"],
        "anchor_tx_lat": placed["tx_lat"],
        "anchor_tx_lon": placed["tx_lon"],
        "anchor_tx_callsign": (placed.get("tx_callsign") or "").strip() or None,
    }


def _next_epoch(config: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    return {
        "epoch": Desktop.epoch + 1,
        "epoch_started_at": now,
        "trust_state": "probation",
        **_anchors(config),
    }


def _left(held: Mapping[str, Any], new: Mapping[str, Any]) -> str | None:
    """How the node left where its epoch started, as the event kind, or None if it has not.

    An end the epoch has no anchor for yet cannot be left.
    """
    removed, moved = {}, {}
    for end in ("rx", "tx"):
        was = held[f"anchor_{end}_lat"], held[f"anchor_{end}_lon"]
        now = new[f"anchor_{end}_lat"], new[f"anchor_{end}_lon"]
        removed[end] = None not in was and None in now
        moved[end] = None not in (*was, *now) and haversine_km(*was, *now) > node_fuzz_site_km()
    if any(removed.values()):
        return "position_removed"
    if moved["rx"]:
        return "moved"
    was_named, now_named = held["anchor_tx_callsign"], new["anchor_tx_callsign"]
    renamed = was_named and now_named and was_named.casefold() != now_named.casefold()
    return "transmitter_changed" if moved["tx"] or renamed else None


async def _own_events_spent(session: AsyncSession, node_id: str, now: datetime) -> bool:
    """Whether the node has written its hour's events. Reads its newest ones
    alone, however long its history is."""
    earliest = await session.scalar(
        select(NodeEvent.occurred_at)
        .where(NodeEvent.node_id == node_id, NodeEvent.actor == NODE_ACTOR)
        .order_by(NodeEvent.id.desc())
        .offset(_OWN_EVENTS_PER_HOUR - 1)
        .limit(1)
    )
    return earliest is not None and earliest > now - timedelta(hours=1)


async def follow_config(
    session: AsyncSession, node_id: str, config: Mapping[str, Any], *, now: datetime | None = None
) -> str | None:
    """Weigh a configuration the desktop sent against where its epoch started,
    and start the next epoch, on probation, if the node has left there. Flushes,
    and returns the event kind that says how it left, or None. The epoch is
    recorded under it, unless the node has written _OWN_EVENTS_PER_HOUR already.

    It has left when the receiver or the transmitter is further from its anchor
    than one site is wide (NODE_FUZZ_SITE_KM), when the transmitter has another
    callsign, and when a position is gone. A retune and a small correction are
    neither, and nor is a position or callsign the epoch did not have yet, which
    becomes its anchor. An anchor once held stays for the whole epoch, so small
    steps add up to a move.

    What is weighed can change until this transaction holds SQLite's write
    lock: the owner may be linking the node again. The write applies only to the
    epoch and anchors it was decided on, and when those are gone the
    configuration is weighed again, against what took their place.

    A node with no desktops row, as a copied registry has, has no epoch to
    start and is on probation already.

    The caller commits, and expires the caches as start_epoch says.
    """
    now = now or datetime.now(UTC)
    new = _anchors(config)
    while True:
        # Columns rather than the row, which the session may have read before.
        row = (await session.execute(select(*_WEIGHED).where(Desktop.node_id == node_id))).one_or_none()
        if row is None:
            return None
        held = row._asdict()
        kind = _left(held, new)
        if kind is not None:
            values = _next_epoch(config, now)
        else:
            values = {name: value for name, value in new.items() if value is not None and held[name] is None}
        if not values:
            return None
        unchanged = [column.is_not_distinct_from(held[column.key]) for column in _WEIGHED]
        written = await session.execute(
            update(Desktop)
            .where(Desktop.node_id == node_id, *unchanged)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        if cast(CursorResult, written).rowcount == 1:
            break
    if kind is None:
        return None
    if not await _own_events_spent(session, node_id, now):
        session.add(NodeEvent(node_id=node_id, kind=kind, epoch=held["epoch"] + 1, actor=NODE_ACTOR, occurred_at=now))
        await session.flush()
    return kind


async def start_epoch(
    session: AsyncSession,
    desktop: Desktop,
    config: Mapping[str, Any],
    *,
    kind: str,
    actor: str,
    now: datetime | None = None,
) -> int:
    """Start the desktop's next epoch at the positions in `config`, record it as
    a `kind` event by `actor`, flush, and return the epoch.

    `config` is validate_config's output; a position it does not have leaves
    that anchor empty. The database counts the epoch up, so a `desktop` read
    before somebody else started one takes neither that epoch nor its number.
    `desktop` is read again, and holds what was written.

    The caller commits. After that, and before the pipeline is handed the
    configuration, it expires the probation and publication caches: until then
    they may still say graduated, and a frame would be released under the trust
    this took away.
    """
    now = now or datetime.now(UTC)
    await session.execute(
        update(Desktop)
        .where(Desktop.node_id == desktop.node_id)
        .values(**_next_epoch(config, now))
        .execution_options(synchronize_session=False)
    )
    await session.refresh(desktop)
    epoch = desktop.epoch
    session.add(NodeEvent(node_id=desktop.node_id, kind=kind, epoch=epoch, actor=actor, occurred_at=now))
    await session.flush()
    return epoch
