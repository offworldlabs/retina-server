"""One asking for a sign-in mail, and the check of the code that mail carries.

Whoever asks for a mail is answered with a handle, which names that request and
nothing else, and sends it back with the code. A code is worth something only
with the handle of the request it was mailed for, so the tries at it are counted
per request, and nobody else's touch them. A right one spends the link in the
same mail (core/auth.py, consume_magic_link_in), so of the two only the first
to be used signs in.

The handle is kept as a hash and is itself the key the rest of the row is hashed
under (core/users.py, SignInRequest).
"""

import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass
from enum import Enum

from sqlalchemy import delete, select, update

from core import typed_codes
from core.auth import MAGIC_LINK_EXPIRY_S, consume_magic_link_in
from core.users import SignInRequest, async_session_maker, normalise_email

# How many codes a request may be sent, right or wrong. Past that the link in
# the same mail still works.
MAX_TRIES = 5

# What an HMAC under a handle is of, so that one of an address never equals one
# of a code.
_OF_ADDRESS = b"address:"
_OF_CODE = b"code:"

# Stands in for the hash of a code in a request that has none: as long as one,
# and equal to none, which are all hexadecimal.
_NO_CODE = "-" * 64

# Anything longer is not a code, whatever filler came with it. Reading one back
# looks at every character, and a body can hold millions.
_LONGEST_TYPED = 100


def _bytes(text: str) -> bytes:
    """`text` as bytes, whatever a JSON body put in it: a lone surrogate, which
    plain UTF-8 refuses, included."""
    return text.encode("utf-8", "surrogatepass")


def _handle_hash(handle: str) -> str:
    return hashlib.sha256(_bytes(handle)).hexdigest()


def new_handle() -> str:
    """A name for one request, for the client that made it to keep."""
    return secrets.token_urlsafe(32)


def address_hash(handle: str, address: str) -> str:
    """An address as the request's row keeps it: an HMAC keyed by the handle."""
    return hmac.new(_bytes(handle), _OF_ADDRESS + _bytes(normalise_email(address)), hashlib.sha256).hexdigest()


def code_hash(handle: str, code: str) -> str:
    """A code as the request's row keeps it, however it was typed: an HMAC keyed by the handle."""
    return hmac.new(_bytes(handle), _OF_CODE + _bytes(typed_codes.normalised(code)), hashlib.sha256).hexdigest()


async def record(handle: str, email: str, *, now: float | None = None) -> None:
    """Write down that a mail was asked for, before anything is known of its address.

    Every request writes the same row and takes the same time over it, whoever
    the address belongs to. The rows past their expiry go in the same
    transaction, whoever's they were, and its first statement is that write, so
    it waits for SQLite's write lock rather than failing to take it later.
    """
    now = time.time() if now is None else now
    async with async_session_maker() as session:
        async with session.begin():
            await session.execute(delete(SignInRequest).where(SignInRequest.expires_at < now))
            session.add(
                SignInRequest(
                    handle_hash=_handle_hash(handle),
                    address_hash=address_hash(handle, email),
                    created_at=now,
                    expires_at=now + MAGIC_LINK_EXPIRY_S,
                )
            )


class Result(Enum):
    """What came of checking a code."""

    RIGHT = "right"
    WRONG = "wrong"
    # The request is unknown or past its expiry, or its code was already used.
    EXPIRED = "expired"
    TOO_MANY_TRIES = "too_many_tries"


@dataclass(frozen=True)
class Checked:
    """The answer to a check, and what the request it was made for says."""

    result: Result
    # The address the code signs in, when it was right.
    email: str | None = None
    # The request's own, as `address_hash` makes it, when the code was wrong.
    address_hash: str = ""
    # Whether this was the last try the request had.
    last_try: bool = False


async def check(handle: str, code: str, *, now: float | None = None) -> Checked:
    """Check a typed code against the request it was mailed for.

    Each check of a live request costs it a try, whatever was typed. The first
    statement is the write that counts it, so it takes SQLite's write lock
    before anything is read, and checks of one request run one after the other:
    no two are the same try, and only one can find the right code unused.

    A right code redeems the link of the same mail and ends the request, all or
    nothing. A wrong one is answered the same whether the request has a code or
    none, and whatever became of its link, so it says nothing about either.
    """
    now = time.time() if now is None else now
    # An over-long one is hashed as an empty one, which no mail carries.
    typed = code_hash(handle, code if len(code) <= _LONGEST_TYPED else "")
    this_request = SignInRequest.handle_hash == _handle_hash(handle)
    alive = SignInRequest.expires_at >= now
    async with async_session_maker() as session:
        async with session.begin():
            counted = await session.execute(
                update(SignInRequest)
                .where(this_request, alive, SignInRequest.tries < MAX_TRIES)
                .values(tries=SignInRequest.tries + 1)
                .returning(
                    SignInRequest.address_hash, SignInRequest.code_hash, SignInRequest.link_hash, SignInRequest.tries
                )
            )
            row = counted.one_or_none()
            if row is None:
                used_up = await session.scalar(select(SignInRequest.tries).where(this_request, alive))
                return Checked(Result.EXPIRED if used_up is None else Result.TOO_MANY_TRIES)
            asked_for, mailed, link_hash, tries = row
            if not hmac.compare_digest(typed, mailed or _NO_CODE):
                return Checked(Result.WRONG, address_hash=asked_for, last_try=tries == MAX_TRIES)
            email = None if link_hash is None else await consume_magic_link_in(session, link_hash, now=now)
            if email is None:
                return Checked(Result.EXPIRED)
            await session.execute(delete(SignInRequest).where(this_request))
            return Checked(Result.RIGHT, email=email)
