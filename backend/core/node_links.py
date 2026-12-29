"""A computer asking to be linked to an account, and the codes it asks with.

The computer is answered with two codes, as RFC 8628 lays out. It keeps the
device code, which is a secret and the only thing that brings it the outcome and
its registration. The user code is short, and its owner types it into the site
or opens it as a link, and approves.

Neither code is stored or logged. The device code is random enough for a plain
hash. The user code and the caller's address could both be found by trying them
all, so they are kept as HMACs under the server's secret.
"""

import hashlib
import hmac
import secrets
from ipaddress import ip_network

from sqlalchemy import Float, String
from sqlalchemy.orm import Mapped, mapped_column

from core import typed_codes
from core.users import JWT_SECRET, Base

# How long a request waits for an answer.
PENDING_S = 900
# How long an approval waits for the computer: its setup may be finished the
# next day.
APPROVED_S = 86_400
# How long the computer is told to wait between polls.
POLL_INTERVAL_S = 5

# What becomes of a request. An answer is final, and only an approved request
# becomes registered.
PENDING = "pending"
APPROVED = "approved"
DENIED = "denied"
REGISTERED = "registered"

# What an HMAC under the server's secret is of, so that one of a code never
# equals one of an address, nor a signature made under the same secret.
_OF_USER_CODE = b"node link user code:"
_OF_SOURCE = b"node link source:"

_OTHER = "other"


class NodeLinkRequest(Base):
    """One computer asking to be linked, from its code to its registration.

    No `nodes` row exists for it until it registers, so what the owner decided
    waits here: who approved, and which node the computer becomes. No column is
    a foreign key, since a row lives a day at most and is nobody's record of
    anything.
    """

    __tablename__ = "node_link_requests"

    device_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    # Unique, so a code typed on the site is never two computers'.
    user_code_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # As desktops.machine_hash, which it is compared with.
    machine_hash: Mapped[str] = mapped_column(String(64))
    device_type: Mapped[str] = mapped_column(String(32))
    app_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_hash: Mapped[str] = mapped_column(String(80))
    # The same of the /48 around an IPv6 source, null for any other.
    ipv6_48_hash: Mapped[str | None] = mapped_column(String(80), nullable=True)
    state: Mapped[str] = mapped_column(String(16), default=PENDING)
    created_at: Mapped[float] = mapped_column(Float)
    # The end of the wait the request is in, which an approval moves on. The
    # request is live up to and at this time.
    expires_at: Mapped[float] = mapped_column(Float, index=True)
    answered_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    # The account that answered, in node_claims.user_id's spelling.
    user_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    # `new`, `same` or `replace`, the last two with the node chosen.
    choice: Mapped[str | None] = mapped_column(String(16), nullable=True)
    chosen_node_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # The node it registered as.
    node_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    registered_at: Mapped[float | None] = mapped_column(Float, nullable=True)

    def __repr__(self) -> str:
        return f"NodeLinkRequest(state={self.state!r}, choice={self.choice!r}, node_id={self.node_id!r})"


def _bytes(text: str) -> bytes:
    """`text` as bytes, whatever a caller sent: a lone surrogate, which plain
    UTF-8 refuses, included."""
    return text.encode("utf-8", "surrogatepass")


def _keyed(purpose: bytes, text: str) -> str:
    return hmac.new(_bytes(JWT_SECRET), purpose + _bytes(text), hashlib.sha256).hexdigest()


def new_device_code() -> str:
    """The secret a computer polls and registers with: 256 bits, 43 characters."""
    return secrets.token_urlsafe(32)


def device_hash(code: str) -> str:
    """A device code as the request's row keeps it."""
    return hashlib.sha256(_bytes(code)).hexdigest()


def user_code_hash(typed: str) -> str:
    """A user code as the request's row keeps it, however it was typed."""
    return _keyed(_OF_USER_CODE, typed_codes.normalised(typed))


def source_hash(source: str) -> str:
    """Where a request came from, as its row keeps it: `source` is what
    services.client_source made of the caller.

    The address family stays readable in front, for `same_network`.
    """
    try:
        family = f"v{ip_network(source, strict=False).version}"
    except ValueError:
        family = _OTHER
    return f"{family}:{_keyed(_OF_SOURCE, source)}"


def same_network(a: str, b: str) -> bool | None:
    """Whether two `source_hash`es are of one network, or None when they cannot say.

    One home reaches the server over IPv4 from one device and over IPv6 from
    another, and nothing in the two addresses says that it is one home.
    """
    family = a.partition(":")[0]
    if family == _OTHER or family != b.partition(":")[0]:
        return None
    return a == b
