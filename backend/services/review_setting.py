"""The setting behind the review sign-in: the one address it opens, and a hash
of the one code that opens it.

It is two lines of the server's environment, as scripts/review_code.py prints
them:

    REVIEW_SIGNIN_EMAIL=<address>
    REVIEW_SIGNIN_CODE_HASH=hmac-sha256:<salt>:<hash>

The code is stored nowhere. The hash is of the address and the code together,
keyed by the salt, so a hash made for one address opens no other. Its parts are
separated by colons, because Docker Compose reads the usual dollar sign as a
variable.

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

_SALT_BYTES = 16
_HASH_BYTES = 32
_LINE = re.compile("hmac-sha256:([A-Za-z0-9_-]+):([A-Za-z0-9_-]+)")

_NOT_A_LINE = f"{CODE_HASH} is not a line printed by scripts.review_code."


class Unusable(Exception):
    """The setting is wrong. The message says which line and why, and never
    quotes it: what is wrong may be that the code itself was pasted in."""


def _hash(address: str, code: str, salt: bytes) -> bytes:
    # A fast hash is right here. The code is made by the script and never chosen,
    # so it has 69 random bits, too many to try even at this price. And the check
    # is open to anyone who can ask for a mail, so it has to cost next to nothing.
    # A line end can be in neither the address nor the code.
    return hmac.new(salt, f"{address}\n{code}".encode(), hashlib.sha256).digest()


@dataclass(frozen=True)
class Setting:
    """A setting that can be used."""

    # As accounts are keyed.
    address: str = field(repr=False)
    salt: bytes = field(repr=False)
    digest: bytes = field(repr=False)

    def opens_with(self, code: str) -> bool:
        """Whether this is the code, as `typed_codes.make` writes one."""
        return hmac.compare_digest(_hash(self.address, code, self.salt), self.digest)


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
    return f"hmac-sha256:{_encoded(salt)}:{_encoded(_hash(address, code, salt))}"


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
    salt, digest = _decoded(parts[1]), _decoded(parts[2])
    if len(digest) != _HASH_BYTES:
        raise Unusable(_NOT_A_LINE)
    if len(salt) < _SALT_BYTES:
        raise Unusable(f"{CODE_HASH} is weak: its salt is shorter than what scripts.review_code uses.")
    return Setting(address, salt, digest)


def address_in_use(env: Mapping[str, str]) -> str | None:
    """The address the fixed code opens, as accounts are keyed, or None while
    the review sign-in is off, whether unset or unusable."""
    try:
        setting = read(env)
    except Unusable:
        return None
    return None if setting is None else setting.address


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
