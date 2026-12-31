"""An administrator graduating a polled radar or a desktop, or returning it to
probation.

Graduation releases an unvetted operator's data into the solve, the archive and
the public map, so it applies only to the epoch the administrator was shown.
The poller starts a new epoch, back on probation, whenever what a radar
declares may have come from another box, and a desktop starts one when it is
linked or has moved (services/desktop_trust.py); a decision taken against the
old epoch is refused rather than applied to whatever answers now.

Nothing here commits, as in services/polled_radars.py: the route owns the
transaction, and expires the probation and publication caches after committing.
"""

from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime
from typing import Literal, cast

from sqlalchemy import and_, exists, func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from core.node_ids import DESKTOP, POLLED_BLAH2, system_of
from core.nodes import Desktop, Node, NodeClaim, NodeEvent, PolledRadar
from core.users import User, accounts_by_id
from services import probation, probation_evidence
from services.desktops import system_name
from services.owner_nodes import current_labels

TrustState = Literal["probation", "graduated"]

# The node_events kind each TrustState is recorded as, keyed on the value
# the probation fence reads so the two cannot drift apart.
_KINDS = {probation.GRADUATED: "graduated", "probation": "returned_to_probation"}

# Which table holds the epoch and trust of a node, by the system in its id.
_MODELS: dict[str | None, type[PolledRadar] | type[Desktop]] = {POLLED_BLAH2: PolledRadar, DESKTOP: Desktop}

# Both ends of the epoch are known, so there is something to have vetted.
_POSITIONED = and_(Desktop.anchor_rx_lat.is_not(None), Desktop.anchor_tx_lat.is_not(None))

# How many of each node's events a list carries. A desktop writes one for every
# new epoch, so the whole record of one can outgrow the page.
_EVENTS_SHOWN = 50


class NotHeld(LookupError):
    """No polled radar or desktop has this node id."""


class EpochMoved(Exception):
    """The node is no longer at the epoch the decision was taken against."""

    def __init__(self, epoch: int, trust_state: str):
        super().__init__(f"the node is at epoch {epoch}, {trust_state}")
        self.epoch = epoch
        self.trust_state = trust_state


class NotLinked(Exception):
    """The desktop is retired or blocked, or no account owns it."""


class NoPosition(Exception):
    """The desktop's epoch lacks its receiver's or its transmitter's position."""


def _linked(node_id: str) -> ColumnElement[bool]:
    return and_(
        exists().where(Node.node_id == node_id, Node.status == "active"),
        exists().where(NodeClaim.node_id == node_id, NodeClaim.user_id.is_not(None)),
    )


async def set_trust(session: AsyncSession, node_id: str, *, trust_state: str, epoch: int, actor: str) -> None:
    """Put the node's current epoch in `trust_state` and record who did. The caller commits.

    The state the node already holds is recorded as nothing. Raises NotHeld for
    an id no polled radar or desktop holds, and EpochMoved when the node is not
    at `epoch`. A desktop graduates only while it is linked and both its
    positions are known, and raises NotLinked or NoPosition otherwise;
    returning it to probation asks for neither.
    """
    if trust_state not in _KINDS:
        raise ValueError(f"trust_state must be one of {tuple(_KINDS)}, not {trust_state!r}")
    model = _MODELS.get(system_of(node_id))
    if model is None:
        raise NotHeld(node_id)
    # Everything the decision rests on goes in the write's own condition: a new
    # epoch can start, or the owner unlink the node, between a read and a later
    # write.
    conditions = [model.node_id == node_id, model.epoch == epoch, model.trust_state != trust_state]
    needs_vetting = model is Desktop and trust_state == probation.GRADUATED
    if needs_vetting:
        conditions += [_linked(node_id), _POSITIONED]
    changed = await session.execute(
        update(model).where(*conditions).values(trust_state=trust_state).execution_options(synchronize_session=False)
    )
    if cast(CursorResult, changed).rowcount == 1:
        session.add(NodeEvent(node_id=node_id, kind=_KINDS[trust_state], epoch=epoch, actor=actor))
        await session.flush()
        return
    # Read under the write lock the refused write took, so what it says is why.
    held = (await session.execute(select(model.epoch, model.trust_state).where(model.node_id == node_id))).one_or_none()
    if held is None:
        raise NotHeld(node_id)
    if held.epoch != epoch:
        raise EpochMoved(held.epoch, held.trust_state)
    if needs_vetting:
        if not await session.scalar(select(_linked(node_id))):
            raise NotLinked(node_id)
        if not await session.scalar(select(_POSITIONED).where(Desktop.node_id == node_id)):
            raise NoPosition(node_id)


def _iso(when: datetime | None) -> str | None:
    return None if when is None else when.isoformat()


async def _events(session: AsyncSession, node_ids: Iterable[str]) -> defaultdict[str, list[dict]]:
    """The newest node_events rows of each of these nodes, newest first."""
    events: defaultdict[str, list[dict]] = defaultdict(list)
    place = func.row_number().over(partition_by=NodeEvent.node_id, order_by=NodeEvent.id.desc()).label("place")
    ranked = select(NodeEvent, place).where(NodeEvent.node_id.in_(node_ids)).subquery()
    newest = aliased(NodeEvent, ranked)
    rows = await session.scalars(select(newest).where(ranked.c.place <= _EVENTS_SHOWN).order_by(newest.id.desc()))
    for event in rows:
        events[event.node_id].append(
            {"kind": event.kind, "epoch": event.epoch, "actor": event.actor, "at": _iso(event.occurred_at)}
        )
    return events


async def _owners(session: AsyncSession, node_ids: Iterable[str]) -> dict[str, dict]:
    """Whose each of these nodes is, a node nobody claimed left out."""
    claims = list(await session.scalars(select(NodeClaim).where(NodeClaim.node_id.in_(node_ids))))
    accounts = await accounts_by_id(session, [claim.user_id for claim in claims if claim.user_id])
    return {claim.node_id: _owner(claim, accounts) for claim in claims}


def _owner(claim: NodeClaim, accounts: dict[str, User]) -> dict:
    """The owner, and whether they have signed in.

    An account an administrator made reads not signed in until its first link
    is redeemed. An owner with no account row is an administrator's own Access
    identity, signed in by definition.
    """
    account = accounts.get(claim.user_id) if claim.user_id else None
    # The account's address, since an administrator's reassignment leaves the claim none.
    return {
        "email": account.email if account is not None else claim.email,
        "signed_in": account is None or account.is_verified,
    }


async def listing(session: AsyncSession) -> list[dict]:
    """Every polled radar with its trust and the decisions about it, newest first.

    The address is shown, since only administrators and the radar's owner may
    see it. The credential never is.
    """
    radars = (
        await session.execute(
            select(PolledRadar, Node.node_ref)
            .join(Node, Node.node_id == PolledRadar.node_id)
            .order_by(PolledRadar.created_at, PolledRadar.node_id)
        )
    ).all()
    epochs = {radar.node_id: radar.epoch for radar, _ in radars}
    events = await _events(session, epochs)
    owners = await _owners(session, epochs)
    evidence = await probation_evidence.summaries(session, epochs)
    return [
        {
            "node_id": radar.node_id,
            "node_ref": node_ref,
            "endpoint": radar.endpoint_key,
            "liveness": radar.liveness,
            "last_frame_at": _iso(radar.last_frame_at),
            "epoch": radar.epoch,
            "trust_state": radar.trust_state,
            "events": events[radar.node_id],
            "owner": owners.get(radar.node_id),
            "evidence": evidence.get(radar.node_id),
        }
        for radar, node_ref in radars
    ]


async def desktop_listing(session: AsyncSession) -> list[dict]:
    """Every desktop with its trust, the evidence for it and the decisions about
    it, newest linked first.

    One its owner unlinked stays in the list, as retired and with no owner. The
    computer's hash is not shown.
    """
    desktops = (
        await session.execute(
            select(Desktop, Node)
            .join(Node, Node.node_id == Desktop.node_id)
            .order_by(Desktop.linked_at.desc(), Desktop.node_id)
        )
    ).all()
    epochs = {desktop.node_id: desktop.epoch for desktop, _ in desktops}
    events = await _events(session, epochs)
    owners = await _owners(session, epochs)
    labels = await current_labels(session, epochs)
    evidence = await probation_evidence.summaries(session, epochs)
    return [
        {
            "node_id": desktop.node_id,
            "node_ref": node.node_ref,
            # A v1 configuration carries no name, so the owner's own or the ref.
            "name": labels.get(desktop.node_id) or node.node_ref,
            "device_type": desktop.device_type,
            "system": system_name(desktop.device_type),
            "app_version": desktop.app_version,
            "status": node.status,
            "linked_at": _iso(desktop.linked_at),
            "last_seen_at": _iso(node.last_seen_at),
            "epoch": desktop.epoch,
            "epoch_started_at": _iso(desktop.epoch_started_at),
            "trust_state": desktop.trust_state,
            "has_position": None not in (desktop.anchor_rx_lat, desktop.anchor_tx_lat),
            "events": events[desktop.node_id],
            "owner": owners.get(desktop.node_id),
            "evidence": evidence.get(desktop.node_id),
        }
        for desktop, node in desktops
    ]
