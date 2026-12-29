"""Desktops as administrators see them, and the trust decision on each.

Answers whether or not linking is switched on: desktops linked before it was
switched off go on sending, and somebody has to be able to act on them.
"""

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from core.node_ids import DESKTOP, system_of
from core.users import get_async_session, require_admin
from routes.admin_polled_radars import TrustDecision
from services import graduation, probation, publication

router = APIRouter(prefix="/api/admin", tags=["admin"])


def _refused(code: str, detail: str, **held: int | str) -> JSONResponse:
    """A decision the desktop's present state does not allow: `code` for the page, `detail` for people."""
    return JSONResponse({"detail": detail, "code": code, **held}, status_code=409)


@router.get("/desktops")
async def admin_desktops(
    _admin=Depends(require_admin),
    session: AsyncSession = Depends(get_async_session),
):
    return await graduation.desktop_listing(session)


@router.put("/desktops/{node_id}/trust")
async def admin_set_desktop_trust(
    node_id: str,
    body: TrustDecision,
    admin=Depends(require_admin),
    session: AsyncSession = Depends(get_async_session),
):
    """Graduate a desktop's current epoch, or return it to probation."""
    try:
        if system_of(node_id) != DESKTOP:
            raise graduation.NotHeld(node_id)
        await graduation.set_trust(
            session, node_id, trust_state=body.trust_state, epoch=body.epoch, actor=f"admin:{admin['email']}"
        )
    except graduation.NotHeld:
        raise HTTPException(404, "Desktop not found") from None
    except graduation.EpochMoved as exc:
        return _refused(
            "epoch_moved",
            "This desktop has moved or was linked again since you opened the list. Reload and look again.",
            epoch=exc.epoch,
            trust_state=exc.trust_state,
        )
    except graduation.NotLinked:
        return _refused("not_linked", "Only an active desktop linked to an account can be graduated.")
    except graduation.NoPosition:
        return _refused("no_position", "This desktop has not sent both its receiver and its transmitter position yet.")
    await session.commit()
    # After the commit: expired before it, a reader in between would cache the old state again.
    probation.invalidate()
    publication.invalidate()
    return {"node_id": node_id, "epoch": body.epoch, "trust_state": body.trust_state}
