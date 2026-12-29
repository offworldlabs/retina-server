"""A signed-in owner answering a computer that asks to be linked to their account.

Absent (404) wherever DESKTOP_LINKING_ENABLED is not exactly `1`, as though
unmounted, along with the computer's side of it (routes/node_link.py).
"""

from fastapi import APIRouter, Depends, HTTPException

from services import desktops


def _open() -> None:
    if not desktops.linking_enabled():
        raise HTTPException(404, "Not Found")


# A router dependency runs before the body is validated, so a closed switch
# answers 404 whatever was sent.
router = APIRouter(prefix="/api/link", tags=["auth"], dependencies=[Depends(_open)])
