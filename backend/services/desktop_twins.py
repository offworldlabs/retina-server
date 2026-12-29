"""Two computers running as one desktop: noticing it, and stopping both.

A computer copied after it was linked, a virtual machine or a disk image say,
has the token and passes for the machine the node was linked on
(services/node_auth.py). What gives the two away is the heartbeat's `boot_id`,
new for each start of the node's software. A restart never goes back to an old
one, so boot ids that keep taking turns are two processes alive at once.

What was heard is kept in memory and per token. A restart of the server only
delays the notice, and a node linked again has a new token, so nothing heard
before that counts against it.
"""

import logging
import threading
import time
from collections import deque

from sqlalchemy.ext.asyncio import AsyncSession

from core.nodes import Desktop
from services import probation, publication
from services.desktop_trust import NODE_ACTOR, start_epoch
from services.node_auth import revoke_live_token
from services.node_config_store import active_config, config_fields

logger = logging.getLogger(__name__)

# How far apart the first and the last sign of a second computer may be.
WINDOW_S = 600.0
# Boot ids and returns remembered per token. More than the heartbeats a node may
# send in a minute, so even that many computers are each known a turn later.
_MAX_REMEMBERED = 64

# Why the token was revoked, and the kind of the event.
_TWO_COMPUTERS = "two_computers"


class _Heard:
    """The heartbeats that came with one token."""

    def __init__(self) -> None:
        self.at = 0.0
        # When each boot id was last heard, the latest one last.
        self._boots: dict[str, float] = {}
        # Each boot id that was heard again after another one, and when.
        self._returns: deque[tuple[float, str]] = deque(maxlen=_MAX_REMEMBERED)

    def beat(self, boot_id: str, now: float) -> bool:
        """Note a heartbeat, and answer whether it shows two processes alive.

        That takes three returns, the first and the last by the same process: A,
        B, A, B, A. A restart makes none. With a late heartbeat of the process
        that ended it makes two, A, B, A, B. A loop of such restarts makes more,
        but no process returns there again once another one has.
        """
        since = now - WINDOW_S
        self.at = now
        self._boots = {boot: at for boot, at in self._boots.items() if at > since}
        while self._returns and self._returns[0][0] <= since:
            self._returns.popleft()
        returned = boot_id in self._boots and boot_id != next(reversed(self._boots))
        self._boots.pop(boot_id, None)
        self._boots[boot_id] = now
        if len(self._boots) > _MAX_REMEMBERED:
            del self._boots[next(iter(self._boots))]
        if not returned:
            return False
        self._returns.append((now, boot_id))
        return boot_id in [boot for _, boot in self._returns][:-2]


_lock = threading.Lock()
# By the token's hash, the one silent the longest first.
_heard: dict[str, _Heard] = {}


def two_alive(token_hash: str, boot_id: str) -> bool:
    """Note a desktop's heartbeat, and answer whether two computers are behind its token."""
    now = time.monotonic()
    with _lock:
        heard = _heard.pop(token_hash, None) or _Heard()
        twins = heard.beat(boot_id, now)
        _heard[token_hash] = heard
        while _heard[first := next(iter(_heard))].at <= now - WINDOW_S:
            del _heard[first]
    return twins


async def stop(session: AsyncSession, node_id: str, token_hash: str) -> None:
    """End the token both computers hold and start the node's next epoch, on
    probation. Commits.

    The node stays its owner's, who links either computer again. Ending the
    token is the transaction's first write and only applies to a live one. So
    of two heartbeats at once one does all this, and one that was still on its
    way when the node was linked again does nothing to its new token.
    """
    ended = await revoke_live_token(session, token_hash, reason=_TWO_COMPUTERS)
    if ended:
        desktop = await session.get_one(Desktop, node_id)
        config = await active_config(session, node_id)
        declared = {} if config is None else config_fields(config)
        await start_epoch(session, desktop, declared, kind=_TWO_COMPUTERS, actor=NODE_ACTOR)
    await session.commit()
    with _lock:
        _heard.pop(token_hash, None)
    if ended:
        probation.invalidate()
        publication.invalidate()
        logger.warning("node_api: %s ran on two computers at once, so its token was revoked", node_id)
