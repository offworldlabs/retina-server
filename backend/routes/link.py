"""A signed-in owner answering a computer that asks to be linked to their account.

Absent (404) wherever DESKTOP_LINKING_ENABLED is not exactly `1`, as though
unmounted, along with the computer's side of it (routes/node_link.py).
services/link_approval.py decides; this module speaks HTTP.

The code is in the path, typed in any case, with or without its dash. It names
an open request and lets whoever is signed in answer it, so it is kept out of
the access log (LinkCodeLogFilter).
"""

import logging
import re
from collections.abc import Awaitable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from routes.owner import CookieAccount
from services import desktops, link_approval
from services.client_source import client_source


def _open() -> None:
    if not desktops.linking_enabled():
        raise HTTPException(404, "Not Found")


# A router dependency runs before the body is validated, so a closed switch
# answers 404 whatever was sent.
router = APIRouter(prefix="/api/link", tags=["auth"], dependencies=[Depends(_open)])


def _caller(account: CookieAccount, request: Request) -> link_approval.Caller:
    user, _ = account
    return link_approval.Caller(user_id=str(user.id), source=client_source(request))


#: The account answering. Never an Access identity or the anonymous admin, which
#: cannot own a node.
Caller = Annotated[link_approval.Caller, Depends(_caller)]


class LinkApproval(BaseModel):
    """What the computer becomes: a new node, or one the owner has already."""

    model_config = ConfigDict(extra="forbid")

    choice: link_approval.Choice
    #: The node, for `same` and `replace`; left out or null for `new`.
    node_id: str | None = Field(default=None, max_length=32)


async def _answered(answer: Awaitable[Any]) -> Any:
    try:
        return await answer
    except link_approval.LinkRefused as exc:
        headers = {"Retry-After": str(exc.retry_after_s)} if exc.retry_after_s is not None else None
        return JSONResponse({"detail": exc.message, "code": exc.code}, status_code=exc.status, headers=headers)


@router.get("/{code}")
async def describe_link(code: str, caller: Caller):
    """The computer that shows this code, for its owner to recognise, and which
    of their desktops it can become. Changes nothing."""
    return await _answered(link_approval.describe(code, caller))


@router.post("/{code}/approve")
async def approve_link(code: str, body: LinkApproval, caller: Caller):
    """Link the computer to the caller's account. It registers when its setup is
    finished, and a node it takes over runs on until then."""
    refused = await _answered(link_approval.approve(code, caller, body.choice, body.node_id))
    return refused or {"status": "approved"}


@router.post("/{code}/deny")
async def deny_link(code: str, caller: Caller):
    """Turn the computer away."""
    refused = await _answered(link_approval.deny(code, caller))
    return refused or {"status": "denied"}


# Everything after the prefix but the action, since a code typed with a slash in
# it matches no route and is logged all the same.
_CODE_IN_PATH = re.compile(r"^(/api/link/)[^?]+?(/approve|/deny)?(?=\?|$)")


class LinkCodeLogFilter(logging.Filter):
    """Masks the code in the access log's line for these routes.

    For uvicorn.access, whose records carry the path as the third of their five
    arguments, query string included.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and len(record.args) == 5:
            client, method, path, *rest = record.args
            record.args = (client, method, _CODE_IN_PATH.sub(r"\1***\2", str(path)), *rest)
        return True
