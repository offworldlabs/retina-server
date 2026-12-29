"""What the approval page and the registration share about desktops: which an
account has, how many places they take, and starting one's next epoch."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.node_links import APPROVED, NodeLinkRequest
from core.nodes import Desktop, Node, NodeClaim, NodeEvent
from services.desktop_trust import start_epoch
from services.desktops import held_by, machine_blocked, places_taken

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)


async def _desktop(session, n: int, *, owner=None, released_by=None, status="active") -> str:
    """Desktop `n`, on a computer of its own, linked `n` hours after NOW."""
    node_id = f"dsk{n:08x}"
    session.add(Node(node_id=node_id, node_ref=f"nde{n:012d}", status=status))
    await session.flush()
    if owner is not None:
        session.add(NodeClaim(node_id=node_id, user_id=owner))
    session.add(
        Desktop(
            node_id=node_id,
            machine_hash=f"{n:064x}",
            device_type="desktop-linux-amd64",
            linked_at=NOW + timedelta(hours=n),
            released_by_user_id=released_by,
        )
    )
    await session.commit()
    return node_id


async def test_each_epoch_starts_on_probation_where_the_node_is(node_session):
    node_id = await _desktop(node_session, 1, owner="me")
    async with AsyncSession(node_session.bind, expire_on_commit=False) as other:
        read_before = await other.get(Desktop, node_id)
        await other.commit()

        desktop = await node_session.get(Desktop, node_id)
        here = {"rx_lat": 51.42, "rx_lon": -0.91, "tx_lat": 51.37, "tx_lon": -0.88, "tx_callsign": "Crystal Palace"}
        assert await start_epoch(node_session, desktop, here, kind="linked", actor="me", now=NOW) == 1
        await node_session.execute(update(Desktop).values(trust_state="graduated"))
        await node_session.commit()

        there = {"rx_lat": 52.5, "rx_lon": 1.5, "tx_lat": None}
        assert await start_epoch(other, read_before, there, kind="moved", actor="node", now=NOW) == 2
        await other.commit()

    await node_session.refresh(desktop)
    assert (desktop.epoch, desktop.trust_state, desktop.epoch_started_at) == (2, "probation", NOW)
    assert (desktop.anchor_rx_lat, desktop.anchor_rx_lon) == (52.5, 1.5)
    assert (desktop.anchor_tx_lat, desktop.anchor_tx_lon, desktop.anchor_tx_callsign) == (None, None, None)
    events = await node_session.execute(select(NodeEvent.kind, NodeEvent.epoch, NodeEvent.actor).order_by(NodeEvent.id))
    assert events.all() == [("linked", 1, "me"), ("moved", 2, "node")]


async def test_an_account_has_what_it_owns_and_what_it_unlinked_that_nobody_took(node_session):
    owned = await _desktop(node_session, 1, owner="me")
    unlinked = await _desktop(node_session, 2, released_by="me", status="retired")
    await _desktop(node_session, 3, released_by="me", owner="them")
    blocked = await _desktop(node_session, 4, owner="me", status="blocked")

    held = await held_by(node_session, "me")
    assert [(one.desktop.node_id, one.status, one.linked) for one in held] == [
        (blocked, "blocked", True),
        (owned, "active", True),
        (unlinked, "retired", False),
    ]
    assert machine_blocked(held, f"{4:064x}")
    assert not machine_blocked(held, f"{1:064x}")

    now = NOW.timestamp()
    approvals = [
        ("new", None, now + 60),
        # Lapsed.
        ("new", None, now - 60),
        # Takes the place the node has already.
        ("replace", owned, now + 60),
        # Two approvals that bring back one node.
        ("same", unlinked, now + 60),
        ("same", unlinked, now + 60),
    ]
    for n, (choice, chosen, expires_at) in enumerate(approvals):
        node_session.add(
            NodeLinkRequest(
                device_hash=f"device {n}",
                user_code_hash=f"code {n}",
                machine_hash=f"{n:064x}",
                device_type="desktop-linux-amd64",
                source_hash="other:",
                state=APPROVED,
                created_at=now,
                expires_at=expires_at,
                user_id="me",
                choice=choice,
                chosen_node_id=chosen,
            )
        )
    await node_session.commit()
    # The two owned, the new one and the one brought back.
    assert await places_taken(node_session, "me", now=now) == 4
    assert await places_taken(node_session, "me", now=now, besides="device 0") == 3
