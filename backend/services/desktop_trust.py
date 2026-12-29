"""Starting a desktop's next epoch, on probation.

An epoch is the stretch over which what a desktop sends can be weighed as one:
the same computer, the same owner, the same two positions. An administrator
graduates one epoch, never the node, so whatever starts another takes the trust
away with it.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from core.nodes import Desktop, NodeEvent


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
        .values(
            epoch=Desktop.epoch + 1,
            epoch_started_at=now,
            trust_state="probation",
            anchor_rx_lat=config.get("rx_lat"),
            anchor_rx_lon=config.get("rx_lon"),
            anchor_tx_lat=config.get("tx_lat"),
            anchor_tx_lon=config.get("tx_lon"),
            anchor_tx_callsign=config.get("tx_callsign"),
        )
        .execution_options(synchronize_session=False)
    )
    await session.refresh(desktop)
    epoch = desktop.epoch
    session.add(NodeEvent(node_id=desktop.node_id, kind=kind, epoch=epoch, actor=actor, occurred_at=now))
    await session.flush()
    return epoch
