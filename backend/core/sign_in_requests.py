"""One asking for a sign-in mail, and the check of the code that mail carries.

Whoever asks for a mail is answered with a handle, which names that request and
nothing else, and sends it back with the code. A code is worth something only
with the handle of the request it was mailed for, so the tries at it are counted
per request, and nobody else's touch them. A right one spends the link in the
same mail (core/auth.py, consume_magic_link_in), so of the two only the first
to be used signs in.

Whoever asks again sends the handle they hold and keeps it, so the code already
mailed stays good until a newer one is mailed in its place. What a typed code is
answered depends on what was asked and tried, and never on whether a mail went.

The handle is kept as a hash and is itself the key the rest of the row is hashed
under (core/users.py, SignInRequest).
"""

import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass
from enum import Enum

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from core import typed_codes
from core.auth import MAGIC_LINK_EXPIRY_S, consume_magic_link_in
from core.users import SignInRequest, async_session_maker, normalise_email

# How many codes a request may be sent, right or wrong. Past that the link in
# the same mail still works.
MAX_TRIES = 5

# How long the code in a mail is: 25.6 billion of them, against that many tries.
_CODE_LETTERS = 8

# What an HMAC under a handle is of, so that one of an address never equals one
# of a code.
_OF_ADDRESS = b"address:"
_OF_CODE = b"code:"

# What `new_handle` makes.
_HANDLE = re.compile(r"[A-Za-z0-9_-]{43}")

# Stands in for the hash of a code in a request that has none: as long as one,
# and equal to none, which are all hexadecimal.
_NO_CODE = "-" * 64


def _bytes(text: str) -> bytes:
    """`text` as bytes, whatever a JSON body put in it: a lone surrogate, which
    plain UTF-8 refuses, included."""
    return text.encode("utf-8", "surrogatepass")


def _handle_hash(handle: str) -> str:
    return hashlib.sha256(_bytes(handle)).hexdigest()


def new_handle() -> str:
    """A name for one request, for the client that made it to keep."""
    return secrets.token_urlsafe(32)


def handle_for(sent: str | None) -> str:
    """The handle an ask for a mail is answered with: the one it sent, or a new one.

    One it sent counts by its shape alone, so the answer waits for no database
    and does not say whether such a request is on record.
    """
    return sent if sent is not None and _HANDLE.fullmatch(sent) else new_handle()


def address_hash(handle: str, address: str) -> str:
    """An address as the request's row keeps it: an HMAC keyed by the handle."""
    return hmac.new(_bytes(handle), _OF_ADDRESS + _bytes(normalise_email(address)), hashlib.sha256).hexdigest()


def code_hash(handle: str, code: str) -> str:
    """A code as the request's row keeps it, however it was typed: an HMAC keyed by the handle."""
    return hmac.new(_bytes(handle), _OF_CODE + _bytes(typed_codes.normalised(code)), hashlib.sha256).hexdigest()


async def record(session: AsyncSession, handle: str, email: str, *, now: float) -> None:
    """Write down that a mail was asked for, in the caller's transaction and
    before anything is known of its address.

    A first ask makes the request's row. Another with the same handle gives it a
    new expiry and nothing else: the code already mailed stays until
    `attach_code` replaces it, and so do the tries, since an ask that gave them
    back would let one code be guessed at for as long as somebody asks. With no
    tries left, or for another address, the row starts over, and without its
    code, so that no code has more than its tries.

    All of it goes the same for every address, whatever becomes of the mail. A
    row that started over only once a link was minted would tell an address that
    gets one from an address that does not.

    The rows past their expiry go too, whoever's they were. That is the first
    statement and a write, so called first in a transaction it takes SQLite's
    write lock before anything is read.
    """
    handle_hash, asked_for = _handle_hash(handle), address_hash(handle, email)
    starts_over = and_(
        SignInRequest.handle_hash == handle_hash,
        or_(SignInRequest.address_hash != asked_for, SignInRequest.tries >= MAX_TRIES),
    )
    await session.execute(delete(SignInRequest).where(or_(SignInRequest.expires_at < now, starts_over)))
    expires_at = now + MAGIC_LINK_EXPIRY_S
    await session.execute(
        sqlite_insert(SignInRequest)
        .values(handle_hash=handle_hash, address_hash=asked_for, created_at=now, expires_at=expires_at)
        .on_conflict_do_update(index_elements=[SignInRequest.handle_hash], set_={"expires_at": expires_at})
    )


async def attach_code(session: AsyncSession, handle: str, link_hash: str) -> str:
    """Make the code for a request's mail, and return it as the mail shows it.

    `link_hash` is the link in the same mail, which the code redeems. Called
    after `record` in the transaction that mints that link, so the row is there,
    and both take the place of an earlier mail's at once: a request never has
    the code of one mail with the link of another.
    """
    code = typed_codes.make(_CODE_LETTERS)
    await session.execute(
        update(SignInRequest)
        .where(SignInRequest.handle_hash == _handle_hash(handle))
        .values(link_hash=link_hash, code_hash=code_hash(handle, code))
    )
    return typed_codes.shown(code)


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
    typed = code_hash(handle, code)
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


async def spend(handle: str, *, now: float | None = None) -> bool:
    """End a live request that signs somebody in by other than its mailed code,
    and say whether this call ended it.

    One statement, so of two sign-ins with one request only one is told so. The
    tries do not matter here: `check` has counted the one that led to this.
    """
    now = time.time() if now is None else now
    async with async_session_maker() as session:
        async with session.begin():
            ended = await session.scalar(
                delete(SignInRequest)
                .where(SignInRequest.handle_hash == _handle_hash(handle), SignInRequest.expires_at >= now)
                .returning(SignInRequest.handle_hash)
            )
            return ended is not None
