"""Which nodes are on probation, and the cache that answers it.

A stock blah2 radar is run by an operator nobody has vetted, and a desktop is
whatever computer its owner linked. So a node of either system that has not
graduated feeds its own analytics and tracker and nothing else: not the
bistatic solve, not the archive, not a public payload. Each system has its own
fence, on by default: POLLED_RADAR_PROBATION_ENABLED=0 and
DESKTOP_PROBATION_ENABLED=0 switch them off. The frame workers ask per frame
from executor threads, so the answer is cached, on the same synchronous-engine
pattern as services/publication.py.

Fails closed: an id of either system is on probation unless the cache positively
knows it as graduated, so a cold cache, a failed read and an id with no row all
gate. The two are read and cached apart, so a table that cannot be read gates
its own nodes only. Ids of every other system are never on probation and are
answered from their prefix before a flag or the cache is read.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import NamedTuple

from sqlalchemy import and_, create_engine, select
from sqlalchemy.pool import NullPool

from core.node_ids import DESKTOP, POLLED_BLAH2, system_of
from core.nodes import Desktop, Node, PolledRadar
from core.users import DATABASE_URL

logger = logging.getLogger(__name__)

GRADUATED = "graduated"

_FENCED = (POLLED_BLAH2, DESKTOP)

# Node id, epoch, and whether the node has graduated. An unlinked desktop keeps
# its row and the trust in it, where an unlinked polled radar loses the row, so
# a desktop's node must be active as well.
_ROWS = {
    POLLED_BLAH2: select(PolledRadar.node_id, PolledRadar.epoch, PolledRadar.trust_state == GRADUATED),
    DESKTOP: select(
        Desktop.node_id, Desktop.epoch, and_(Desktop.trust_state == GRADUATED, Node.status == "active")
    ).join(Node, Node.node_id == Desktop.node_id),
}

# A backstop for a writer that does not call invalidate(): a node sent back to
# probation is gated within this window regardless.
_TTL_S = 5.0
_ERROR_RETRY_S = 2.0


class _Answer(NamedTuple):
    """One read of a system's nodes, replaced whole so no thread sees half of it."""

    graduated: frozenset[str]
    # Every other node the read found, with its epoch.
    held: dict[str, int]
    expires_at: float
    # False when the read failed and the two above say nothing.
    was_read: bool = True


_lock = threading.Lock()
_answers: dict[str, _Answer] = {}
_engine = None


def enabled(system: str = POLLED_BLAH2) -> bool:
    """Whether a system's fence is switched on. On unless set to exactly `0`.

    Read per call so switching it needs no restart.
    """
    if system == POLLED_BLAH2:
        return os.environ.get("POLLED_RADAR_PROBATION_ENABLED") != "0"
    if system == DESKTOP:
        return os.environ.get("DESKTOP_PROBATION_ENABLED") != "0"
    raise ValueError(f"{system!r} nodes have no probation")


def any_enabled() -> bool:
    """Whether either fence is switched on."""
    return any(enabled(system) for system in _FENCED)


def _reset_for_tests() -> None:
    """Drop the cached answers and the engine. Tests only."""
    global _engine
    with _lock:
        _answers.clear()
        if _engine is not None:
            _engine.dispose()
        _engine = None


def _sync_engine():
    # Synchronous and NullPool for the reasons services/publication.py gives:
    # the callers are executor threads with no event loop to await on.
    global _engine
    if _engine is None:
        _engine = create_engine(f"sqlite:///{DATABASE_URL.split('///', 1)[1]}", poolclass=NullPool)
    return _engine


def _query(system: str) -> tuple[frozenset[str], dict[str, int]]:
    with _sync_engine().connect() as conn:
        rows = conn.execute(_ROWS[system]).all()
    return (
        frozenset(nid for nid, _, graduated in rows if graduated),
        {nid: epoch for nid, epoch, graduated in rows if not graduated},
    )


def _answer(system: str) -> _Answer:
    answer = _answers.get(system)
    if answer is not None and time.monotonic() < answer.expires_at:
        return answer
    with _lock:
        answer = _answers.get(system)
        if answer is not None and time.monotonic() < answer.expires_at:
            return answer
        try:
            graduated, held = _query(system)
            answer = _Answer(graduated, held, time.monotonic() + _TTL_S)
        except Exception:
            # Not the last known set: that could hold open a node that has
            # since gone back to probation.
            answer = _Answer(frozenset(), {}, time.monotonic() + _ERROR_RETRY_S, was_read=False)
            logger.exception("probation: could not read which %s nodes graduated; gating every one of them", system)
        _answers[system] = answer
        return answer


def invalidate() -> None:
    """Expire the cache after a committed change to a node's trust, epoch or status.

    The change shows in the public feed once ``publication.invalidate`` follows.
    """
    with _lock:
        _answers.clear()


def _fenced_system(node_id: str | None) -> str | None:
    """The system whose fence a node is behind, or None for a node behind none."""
    # Prefix, then flag: fleet frames must not pay for either the environment or the cache.
    if not (isinstance(node_id, str) and node_id.startswith(_FENCED)):
        return None
    system = system_of(node_id)
    return system if system is not None and enabled(system) else None


def standing(node_id: str | None) -> bool | None:
    """Whether a node is on probation, or None when that could not be read.

    For a caller that keeps what it already has when a read fails. Whatever
    holds a node's data back asks in_probation, which counts None as yes.
    """
    system = _fenced_system(node_id)
    if system is None:
        return False
    answer = _answer(system)
    return node_id not in answer.graduated if answer.was_read else None


def in_probation(node_id: str | None) -> bool:
    """Whether a node's data is held back from everything but its own analytics and tracker."""
    return standing(node_id) is not False


def held_epoch(node_id: str | None) -> int | None:
    """The epoch a node on probation is in. None for a node that is not on
    probation, and for one no row or no read says the epoch of."""
    system = _fenced_system(node_id)
    return None if system is None or node_id is None else _answer(system).held.get(node_id)
