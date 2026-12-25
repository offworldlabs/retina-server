"""Sign-in with a fixed code, for whoever a store sends to try the app.

They are given an address and a code, and have no way into its mailbox. So for
this one address the code check of the sign-in routes also takes a code that
does not change, and everything around it is what everybody has: the mail is
asked for, the request allows five tries, and the session is an account's.

It is off until the server's owner sets it up (services/review_setting.py), and
it opens only the account whose address is the one in that setting, never one
with any sign of being an administrator's.
"""

import asyncio
import hmac
import logging
import os
import uuid
from concurrent.futures import ThreadPoolExecutor

from core import sign_in_requests
from core.users import (
    MagicLinkRefused,
    RetiredAddress,
    User,
    _account_at,
    async_session_maker,
    get_or_create_magic_link_user,
    is_access_address,
)
from services import review_setting

logger = logging.getLogger(__name__)

# One check at a time, on a thread of its own: each takes the memory and the
# time its hash was made to take, and would otherwise hold up the event loop or
# the executor the frame workers share.
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="review-sign-in")

_DEACTIVATED = "the account is deactivated."


class _Refused(Exception):
    """The account may not be opened with the code. The message is why, for the log."""


async def account_for(handle: str, code: str, address_hash: str) -> User | None:
    """The account the fixed code signs in, or None for every other case.

    `handle` and `address_hash` are the request's: what its client sent, and
    the hash of the address it was made for (core/sign_in_requests.py).

    Every code of the right shape is hashed, once and before the request's
    address is looked at, so the time an answer takes says nothing about the
    address. No database session is open meanwhile.
    """
    try:
        setting = review_setting.read(os.environ)
    except review_setting.Unusable:
        # log_state has said so.
        return None
    typed = review_setting.typed_code(code)
    if setting is None or typed is None:
        return None
    right = await asyncio.get_running_loop().run_in_executor(_executor, setting.opens_with, typed)
    asked_for = hmac.compare_digest(address_hash, sign_in_requests.address_hash(handle, setting.address))
    if not (right and asked_for):
        return None
    try:
        # Before the account is found or made, which for a retired address
        # finds the account that left it, and marks what it finds verified.
        await _openable(setting.address)
        await get_or_create_magic_link_user(setting.address)
        # And again after, for whatever changed in between.
        return await _openable(setting.address)
    except MagicLinkRefused:
        why = _DEACTIVATED
    except _Refused as refused:
        why = str(refused)
    logger.warning("Refusing a review sign-in: %s", why)
    return None


async def _openable(address: str) -> User | None:
    """The account at the address, or None when there is none yet.

    Raises _Refused for one the code must not open. An administrator is an
    Access identity and never an account (core/users.py), so an account flagged
    as one, or at the address of one, is somebody's own.
    """
    if is_access_address(address):
        raise _Refused("Cloudflare Access knows the address as an administrator's.")
    async with async_session_maker() as session:
        # An account that takes an address back takes it off this list
        # (services/account_email.py), so what is on it is another's.
        if await session.get(RetiredAddress, address) is not None:
            raise _Refused("the address is one another account used before.")
        account = await _account_at(session, address)
    if account is None:
        return None
    if account.is_superuser:
        raise _Refused("the account is flagged as an administrator's.")
    if not account.is_active:
        raise _Refused(_DEACTIVATED)
    return account


# Lazy import for the reason services/tcp_handler.py gives: routes.admin must be
# importable first. The session is open by then, so a failure to record it is
# logged rather than raised.
def record(account_id: uuid.UUID, client: str) -> None:
    """Put a sign-in with the fixed code in the event log, by account and not by address."""
    try:
        from routes.admin import log_event

        log_event(
            "user",
            f"Review sign-in to account {account_id}",
            "info",
            {"user_id": str(account_id), "client": client},
        )
    except Exception:
        logger.warning("Could not record a review sign-in in the event log", exc_info=True)


def log_state() -> None:
    """Say once, at boot, that the fixed code works, or why the setting for it
    does not. Silent when there is no setting."""
    try:
        setting = review_setting.read(os.environ)
    except review_setting.Unusable as why:
        logger.error("Review sign-in is off: %s", why)
        return
    if setting is not None:
        logger.warning(
            "Review sign-in is on: the account at %s also signs in with its fixed code.", review_setting.EMAIL
        )
