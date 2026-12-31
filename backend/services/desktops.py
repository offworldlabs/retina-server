"""Which desktops an account has, and how many more it may link.

The page where an owner approves a computer and the registration that follows
both ask here, so the two cannot disagree. Nothing here writes.

An answer can change under its reader until SQLite's write lock is held. So a
caller that acts on one writes first: in a transaction whose first statement
was a write, what is read here stands until the commit.
"""

import os
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.node_links import APPROVED, NodeLinkRequest
from core.nodes import Desktop, Node, NodeClaim

ENABLED_ENV = "DESKTOP_LINKING_ENABLED"

MAX_DESKTOPS_PER_ACCOUNT = 10

SystemName = Literal["macOS", "Linux", "Windows"]

# The middle of a device type, `desktop-macos-arm64`, as people know it.
_SYSTEM_NAMES: dict[str, SystemName] = {"macos": "macOS", "linux": "Linux", "windows": "Windows"}


def linking_enabled() -> bool:
    """Whether computers can be linked to accounts here. Exactly `1`, nothing else."""
    return os.environ.get(ENABLED_ENV, "") == "1"


def system_name(device_type: str) -> SystemName:
    """The operating system in a device type, as it is shown to people."""
    return _SYSTEM_NAMES[device_type.split("-")[1]]


@dataclass(frozen=True)
class Held:
    """One of an account's desktops."""

    desktop: Desktop
    # The node's own: active, retired or blocked.
    status: str
    # Whether the account owns it now, rather than having unlinked it.
    linked: bool


async def held_by(session: AsyncSession, user_id: str) -> list[Held]:
    """The desktops an account owns, then those it unlinked that nobody owns
    since, each newest link first.

    One that somebody else owns by now is not among them, whoever unlinked it
    before.
    """
    rows = await session.execute(
        select(Desktop, Node.status, NodeClaim.user_id)
        .join(Node, Node.node_id == Desktop.node_id)
        .outerjoin(NodeClaim, NodeClaim.node_id == Desktop.node_id)
        .where(
            or_(
                NodeClaim.user_id == user_id,
                and_(NodeClaim.user_id.is_(None), Desktop.released_by_user_id == user_id),
            )
        )
        .order_by(NodeClaim.user_id.is_(None), Desktop.linked_at.desc(), Desktop.node_id)
        # Rows this session read before it held the write lock are read again.
        .execution_options(populate_existing=True)
    )
    return [Held(desktop=desktop, status=status, linked=owner is not None) for desktop, status, owner in rows]


def machine_blocked(held: list[Held], machine_hash: str) -> bool:
    """Whether an administrator blocked a node of this account on this computer."""
    return any(one.status == "blocked" and one.desktop.machine_hash == machine_hash for one in held)


async def places_taken(session: AsyncSession, user_id: str, *, now: float, besides: str | None = None) -> int:
    """How many of MAX_DESKTOPS_PER_ACCOUNT an account uses: the desktops it
    owns, and those its approvals not yet used will add.

    `besides` is the device_hash of a request to leave out: the one being
    answered or registered.
    """
    owned = set(
        await session.scalars(
            select(Desktop.node_id)
            .join(Node, Node.node_id == Desktop.node_id)
            .join(NodeClaim, NodeClaim.node_id == Desktop.node_id)
            .where(NodeClaim.user_id == user_id, Node.status != "retired")
        )
    )
    approvals = select(NodeLinkRequest.choice, NodeLinkRequest.chosen_node_id).where(
        NodeLinkRequest.user_id == user_id, NodeLinkRequest.state == APPROVED, NodeLinkRequest.expires_at >= now
    )
    if besides is not None:
        approvals = approvals.where(NodeLinkRequest.device_hash != besides)
    new = 0
    # A set, since two approvals for one node bring back one node.
    brought_back: set[str | None] = set()
    for choice, node_id in await session.execute(approvals):
        if choice == "new":
            new += 1
        elif node_id not in owned:
            brought_back.add(node_id)
    return len(owned) + new + len(brought_back)
