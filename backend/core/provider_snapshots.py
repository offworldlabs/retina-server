"""Upstream provider answers kept in the database rather than in process memory.

A provider such as CelesTrak asks its clients to fetch a query at most once per
update window. A copy held in memory is lost on a restart and doubled by a second
process, and either would fetch again inside the window. One module reads and
writes the table, and nothing else does: services/provider_snapshots.py.
"""

from datetime import datetime

from sqlalchemy import Integer, LargeBinary, String
from sqlalchemy.orm import Mapped, mapped_column

from core.timestamps import UTCDateTime
from core.users import Base


class ProviderSnapshot(Base):
    """The last answer one provider query gave, and when it may be asked again.

    One row per query, under a key naming the provider and the query, for
    example "celestrak:visual". `body` is the upstream bytes as received, already
    decompressed, and `fetched_at` when they arrived. Both are null until the
    first fetch that succeeds, because a row is written as soon as a process
    takes the fetch lease or records a failed attempt, either of which can come
    before any body. A failed refresh never clears them, so the last good answer
    outlives it.

    `next_fetch_at` is the earliest time any process may fetch the key again.
    `last_status` is the HTTP status of the latest attempt, null when it got no
    HTTP answer at all (a timeout or a network error). `lease_until` is set while
    a fetch is in flight and holds every other process off until then.
    """

    __tablename__ = "provider_snapshots"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    body: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    fetched_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    next_fetch_at: Mapped[datetime] = mapped_column(UTCDateTime())
    last_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
