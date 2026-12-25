"""What the map's archive routes share: the query-parameter rules (the fleet
filter, the time instants and the bounding box, each answered with a 422 when
malformed), and the thread pool the tracks and ADS-B routes read their stores on.

Every archive route is behind the data-access gate (core/data_access.py): a
key or a signed-in session of an entitled account, an administrator, or the
radar key. `fleet_filter` holds the gate's rule that a key or a session is
shown real nodes only: the synthetic fleet is for internal access."""

import asyncio
import re
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from core.data_access import Principal, require_data_access
from services import tracks_store
from services.viewport import clip_bbox

Fleet = Literal["real", "synthetic", "all"]

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_EPOCH_MS = re.compile(r"-?[0-9]{1,15}")
_NUMBER = re.compile(r"[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?")


def invalid_parameter(detail: str) -> HTTPException:
    return HTTPException(status_code=422, detail=detail)


def fleet_filter(description: str) -> Callable[..., Fleet]:
    """The `fleet` query parameter of a gated archive route, as a dependency.

    `real` is anyone's the gate admits. `synthetic` and `all` are answered to
    internal access alone, and a 403 to a key or a session, rather than cut to
    the real rows: the caller named a fleet, and an empty or partial answer
    would read as an archive that holds none of it.
    """

    def _fleet(
        fleet: Fleet = Query("real", description=description),
        principal: Principal = Depends(require_data_access),
    ) -> Fleet:
        if fleet != "real" and not principal.internal:
            raise HTTPException(
                status_code=403, detail="Only fleet=real is served to an account; the synthetic fleet is internal."
            )
        return fleet

    return _fleet


def parse_instant_ms(value: str, name: str) -> int:
    """Epoch ms from integer ms or ISO-8601 (Z or an offset; none means UTC; a date is its midnight)."""
    text = value.strip()
    try:
        if _EPOCH_MS.fullmatch(text):
            moment = _EPOCH + timedelta(milliseconds=int(text))
        else:
            moment = datetime.fromisoformat(text)
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=UTC)
        # Rounded up: the first whole millisecond at or after the instant.
        return -((_EPOCH - moment) // timedelta(milliseconds=1))
    except (ValueError, OverflowError):
        raise invalid_parameter(f"{name} must be epoch milliseconds or an ISO-8601 time") from None


def parse_bbox(value: str) -> tracks_store.BBox:
    parts = value.split(",")
    message = "bbox must be south,west,north,east in degrees, with south <= north"
    if len(parts) != 4 or not all(_NUMBER.fullmatch(part.strip()) for part in parts):
        raise invalid_parameter(message)
    south, west, north, east = (float(part) for part in parts)
    # NaN and infinities fail these comparisons too.
    if not (-90 <= south <= north <= 90 and -180 <= west <= 180 and -180 <= east <= 180):
        raise invalid_parameter(message)
    return tracks_store.BBox(south, west, north, east)


def view_bbox(value: str) -> tuple[tracks_store.BBox, bool]:
    """The box a map read asks for, clipped to MAP_VIEWPORT_MAX_KM, and whether it was."""
    return clip_bbox(parse_bbox(value))


class ArchiveViewport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bbox: list[float] = Field(description="The box the rows were read for: south, west, north, east.")
    clipped: bool = Field(description="Whether the box asked for was longer than MAP_VIEWPORT_MAX_KM and cut down.")


def viewport_of(box: tracks_store.BBox, clipped: bool) -> dict:
    return {"viewport": {"bbox": [box.south, box.west, box.north, box.east], "clipped": clipped}}


# A cold day downloads from the object store while its readers wait, which can
# take seconds; on the loop's default executor, shared with every other
# asyncio.to_thread caller, a few visitors to one cold day would stall them all.
# /api/data/tracks, its availability and /api/data/adsb share these threads, so
# a cold day of either archive holds one of them while it loads.
STORE_WORKERS = 4
_store_pool: ThreadPoolExecutor | None = None
_store_pool_lock = threading.Lock()


def _store_executor() -> ThreadPoolExecutor:
    global _store_pool
    with _store_pool_lock:
        if _store_pool is None:
            _store_pool = ThreadPoolExecutor(max_workers=STORE_WORKERS, thread_name_prefix="archive-store")
        return _store_pool


async def in_store_pool(work: Callable[[], bytes]) -> bytes:
    """Runs a route's store work on the archives' own threads, created on first use."""
    return await asyncio.get_running_loop().run_in_executor(_store_executor(), work)
