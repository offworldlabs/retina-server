"""The setting behind the review sign-in: the one address it opens, and a hash
of the one code that opens it.

It is two lines of the server's environment, as scripts/review_code.py prints
them:

    REVIEW_SIGNIN_EMAIL=<address>
    REVIEW_SIGNIN_CODE_HASH=scrypt:<n>:<r>:<p>:<salt>:<hash>

The code is stored nowhere. The hash is of the address and the code together,
so a hash made for one address opens no other. Its parts are separated by
colons, because Docker Compose reads the usual dollar sign as a variable.

Nothing of the app is imported here but core/typed_codes.py: the script runs
where there is no database and none of the server's other settings.
"""

import hashlib
import hmac
import re
import secrets
from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections.abc import Mapping
from dataclasses import dataclass, field

from pydantic import validate_email

from core import typed_codes

EMAIL = "REVIEW_SIGNIN_EMAIL"
CODE_HASH = "REVIEW_SIGNIN_CODE_HASH"

# Twice what a mailed code has: this one does not expire.
CODE_LETTERS = 16

# In the address, before the @, so that nobody's own account gets a fixed code
# by a slip.
_MARK = "review"

# What a new hash costs, and the least an accepted one may: 16 MiB a check.
_N, _R, _P = 2**14, 8, 1
_SALT_BYTES = 16
_HASH_BYTES = 32
# The most: a mistyped cost must not take the server's memory with each check.
_MOST_MEMORY = 64 * 2**20
_MOST_P = 4

# The length of a number is bounded because int() raises for a very long one.
_NUMBER = "([1-9][0-9]{0,18})"
_LINE = re.compile(f"scrypt:{_NUMBER}:{_NUMBER}:{_NUMBER}:([A-Za-z0-9_-]+):([A-Za-z0-9_-]+)")

_NOT_A_LINE = f"{CODE_HASH} is not a line printed by scripts.review_code."


class Unusable(Exception):
    """The setting is wrong. The message says which line and why, and never
    quotes it: what is wrong may be that the code itself was pasted in."""


def _scrypt(address: str, code: str, *, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        # A line end can be in neither.
        f"{address}\n{code}".encode(),
        salt=salt,
        n=n,
        r=r,
        p=p,
        # All that these costs take. The default allows 32 MiB.
        maxmem=128 * r * (n + p + 2),
        dklen=_HASH_BYTES,
    )


@dataclass(frozen=True)
class Setting:
    """A setting that can be used."""

    # As accounts are keyed.
    address: str = field(repr=False)
    n: int
    r: int
    p: int
    salt: bytes = field(repr=False)
    digest: bytes = field(repr=False)

    def opens_with(self, code: str) -> bool:
        """Whether this is the code, as `typed_codes.make` writes one. Runs
        scrypt, so it is slow whatever the answer."""
        made = _scrypt(self.address, code, salt=self.salt, n=self.n, r=self.r, p=self.p)
        return hmac.compare_digest(made, self.digest)


def typed_code(typed: str) -> str | None:
    """What was typed, as `typed_codes.make` writes a code, or None if it cannot be one."""
    code = typed_codes.normalised(typed)
    return code if len(code) == CODE_LETTERS and set(code) <= set(typed_codes.ALPHABET) else None


def usable_address(typed: str) -> str:
    """The address as accounts are keyed, if the review sign-in may open it.

    Judged by what judges an address the sign-in route is sent (EmailStr), so
    one accepted here can be asked for there. Raises Unusable.
    """
    try:
        _, accepted = validate_email(typed)
    except ValueError:
        raise Unusable(f"{EMAIL} is not an email address.") from None
    # core.users.normalise_email, which cannot be imported here.
    address = accepted.strip().lower()
    if _MARK not in address.partition("@")[0]:
        raise Unusable(f'{EMAIL} has no "{_MARK}" before the @.')
    return address


def code_hash(address: str, code: str) -> str:
    """The value of REVIEW_SIGNIN_CODE_HASH for this address and code, under a new salt."""
    salt = secrets.token_bytes(_SALT_BYTES)
    made = _scrypt(address, code, salt=salt, n=_N, r=_R, p=_P)
    return f"scrypt:{_N}:{_R}:{_P}:{_encoded(salt)}:{_encoded(made)}"


def read(env: Mapping[str, str]) -> Setting | None:
    """The setting in `env`, or None when neither line is set.

    Raises Unusable for anything between that and a setting that can be used.
    """
    typed, line = env.get(EMAIL, "").strip(), env.get(CODE_HASH, "").strip()
    if not typed and not line:
        return None
    if not typed:
        raise Unusable(f"{EMAIL} is not set.")
    if not line:
        raise Unusable(f"{CODE_HASH} is not set.")
    address = usable_address(typed)
    parts = _LINE.fullmatch(line)
    if parts is None:
        raise Unusable(_NOT_A_LINE)
    n, r, p = (int(number) for number in parts.group(1, 2, 3))
    salt, digest = _decoded(parts[4]), _decoded(parts[5])
    if n & (n - 1) or len(digest) != _HASH_BYTES:
        raise Unusable(_NOT_A_LINE)
    if n < _N or r < _R or len(salt) < _SALT_BYTES:
        raise Unusable(f"{CODE_HASH} is weak: its scrypt cost or salt is below what scripts.review_code uses.")
    if 128 * n * r > _MOST_MEMORY or p > _MOST_P:
        raise Unusable(f"{CODE_HASH} asks for far more work than scripts.review_code does.")
    return Setting(address, n, r, p, salt, digest)


def _encoded(raw: bytes) -> str:
    return urlsafe_b64encode(raw).decode().rstrip("=")


def _decoded(text: str) -> bytes:
    """What `_encoded` made `text` from. Raises Unusable for what it did not write."""
    try:
        raw = urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except ValueError:
        raise Unusable(_NOT_A_LINE) from None
    if _encoded(raw) != text:
        raise Unusable(_NOT_A_LINE)
    return raw
