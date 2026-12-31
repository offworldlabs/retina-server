"""An owner unlinking a desktop.

Not the handing back every other node gets (services/node_claiming.py,
release_node): nobody but its owner can link a desktop, so there is no next
owner to leave it to. Its token dies and it is retired, and its row remembers
the account, which alone can link it again, to the same id and history.
"""

import logging

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.auth import tenure_start
from core.nodes import Desktop, Node, NodeClaim, NodeEvent
from core.users import async_session_maker
from services import node_retirement, publication
from services.node_auth import revoke_tokens
from services.node_claim_store import clear_claim
from services.node_contact_store import delete_contact

logger = logging.getLogger(__name__)


async def unlink(node_id: str, user_id: str) -> bool:
    """Unlink `user_id`'s desktop. False, changing nothing, when they do not own it.

    One an administrator blocked stays blocked, so that unlinking it is no way
    around the block. Whether linking is switched on makes no difference.
    """
    async with async_session_maker() as session:
        async with session.begin():
            if not await _unlink(session, node_id, user_id):
                return False
    # After the commit, so that nothing caches the state before it.
    publication.invalidate()
    try:
        node_retirement.forget_node(node_id)
    except Exception:
        # Unlinked all the same: what forget_node left is in stale_node_ids()
        # for a retire-stale pass, and it has logged what that is.
        logger.warning("Unlinked desktop %s was not wholly forgotten", node_id)
    logger.info("Desktop %s was unlinked by its owner", node_id)
    return True


async def _unlink(session: AsyncSession, node_id: str, user_id: str) -> bool:
    # The claim goes first, on the condition that it is theirs: the write lock
    # this takes keeps a registration of the same computer out until the end.
    claim = (
        await session.execute(
            delete(NodeClaim)
            .where(NodeClaim.node_id == node_id, NodeClaim.user_id == user_id)
            .returning(NodeClaim.owned_since, NodeClaim.owned_since_user_id, NodeClaim.updated_at)
        )
    ).one_or_none()
    if claim is None:
        return False
    await clear_claim(session, node_id)
    await delete_contact(session, node_id)
    await revoke_tokens(session, node_id, reason="unlinked")
    # Without a row on a server that is only sent the registry of another.
    epoch = await session.scalar(
        update(Desktop)
        .where(Desktop.node_id == node_id)
        .values(released_by_user_id=user_id, released_owned_since=tenure_start(user_id, *claim))
        .returning(Desktop.epoch)
    )
    await session.execute(
        update(Node).where(Node.node_id == node_id, Node.status != "blocked").values(status="retired")
    )
    session.add(NodeEvent(node_id=node_id, kind="unlinked", epoch=epoch, actor=user_id))
    return True


async def forget_release(session: AsyncSession, node_id: str) -> None:
    """Take the desktop from the account that unlinked it for good: it is
    somebody else's now, or nobody's by an administrator's decision. The caller
    commits."""
    await session.execute(
        update(Desktop)
        .where(Desktop.node_id == node_id)
        .values(released_by_user_id=None, released_owned_since=None)
        .execution_options(synchronize_session=False)
    )
