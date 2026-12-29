"""`/v1/nodes/link`, where a computer asks to be linked to its owner and, once
they have approved, registers as a desktop node.

The router carries no prefix of the node API's: `routes/nodes.py` supplies it at
mount. Unauthenticated, as registration is: the computer has no credential until
this gives it one.

Absent (404) wherever DESKTOP_LINKING_ENABLED is not exactly `1`, as though
unmounted. A desktop already registered does not come through here, so its data
goes on. The owner's side of it is routes/link.py.
"""

from fastapi import APIRouter, Depends, HTTPException

from services import desktops


def _open() -> None:
    if not desktops.linking_enabled():
        raise HTTPException(404, "not_found")


# A router dependency runs before the body is validated, so a closed switch
# answers 404 whatever was sent.
router = APIRouter(prefix="/link", tags=["registration"], dependencies=[Depends(_open)])
