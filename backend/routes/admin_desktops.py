"""Desktops as administrators see them, and the trust decision on each.

Answers whether or not linking is switched on: desktops linked before it was
switched off go on sending, and somebody has to be able to act on them.
"""

from fastapi import APIRouter

router = APIRouter(prefix="/api/admin", tags=["admin"])
