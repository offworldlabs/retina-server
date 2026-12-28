"""The aircraft in a signed-in app account's sky, from the server's sky engine.

The position comes in the body of a POST, so no URL, access log or proxy log
along the way holds it. Nothing here stores it, logs it or sends it back: a
refusal names the field and never the value, and an engine failure is logged by
its class alone, since its message can carry the position that was asked about.
"""

import logging
import math
import os
import time

import orjson
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from routes.owner import CookieAccount
from services import sky_aircraft
from services.node_rate_limits import FixedWindowCounters

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth/me", tags=["auth"])

RATE_ENV = "SKY_AIRCRAFT_RATE_PER_MIN"
DEFAULT_RATE_PER_MIN = 60
RATE_BOUNDS = (6, 600)
WINDOW_S = 60

# Keys are account ids, bounded as the polled-radar probe limiter's are.
limiter = FixedWindowCounters(time.monotonic, 10_000, refuse_when_full=True, label="sky aircraft rate limit map")

_rate_warned = False

# The only two keys a body may carry, with the bound each must stay within.
_BOUNDS = {"lat": 90, "lon": 180}
_BAD_BODY = "body must be a JSON object with exactly lat and lon"


def _rate_per_min() -> int:
    """The per-account cap, read when asked so a test or an operator can change it.

    A value that is not a whole number or is out of bounds falls back to the
    default. The warning is logged once and does not quote the value.
    """
    global _rate_warned
    try:
        rate = int(os.getenv(RATE_ENV, DEFAULT_RATE_PER_MIN))
    except ValueError:
        rate = 0
    if RATE_BOUNDS[0] <= rate <= RATE_BOUNDS[1]:
        return rate
    if not _rate_warned:
        _rate_warned = True
        logger.warning("%s is invalid, using the default", RATE_ENV)
    return DEFAULT_RATE_PER_MIN


def _refused(loc: list[str], msg: str) -> JSONResponse:
    """FastAPI's own 422 shape, with a fixed text and no `input`, which would echo the value."""
    return JSONResponse(status_code=422, content={"detail": [{"loc": loc, "msg": msg}]})


def _position(raw: bytes) -> tuple[float, float] | JSONResponse:
    """The body's lat and lon as floats, or the 422 for the first thing wrong with it.

    Read by hand because a declared body parameter is validated before the route
    runs, which would answer a signed-out caller with a 422 ahead of the 401.
    """
    try:
        body = orjson.loads(raw)
    except orjson.JSONDecodeError:
        return _refused(["body"], _BAD_BODY)
    if not isinstance(body, dict) or body.keys() - _BOUNDS.keys():
        return _refused(["body"], _BAD_BODY)
    found = []
    for field, bound in _BOUNDS.items():
        value = body.get(field)
        # A bool is an int in Python and not a coordinate. NaN and infinity fail
        # the comparison, as does anything beyond the bound.
        if isinstance(value, bool) or not isinstance(value, int | float) or not abs(value) <= bound:
            return _refused(["body", field], f"{field} must be a number between -{bound} and {bound}")
        found.append(float(value))
    return found[0], found[1]


def _payload(answer: sky_aircraft.SkyAnswer) -> bytes:
    return orjson.dumps(
        {
            "available": answer.available,
            "stale": answer.stale,
            "age_s": answer.age_s,
            "range_km": answer.range_km,
            "aircraft": answer.aircraft,
        }
    )


@router.post("/sky/aircraft")
async def sky_aircraft_near(request: Request, account: CookieAccount):
    """The aircraft above the horizon around the position in the body, nearest first.

    The order is the caller's session first (401 before anything else), then the
    flag, then the per-account rate, then the body. Off, the answer is the engine's
    unavailable one and costs the caller no rate.
    """
    user, _ = account
    if not sky_aircraft.enabled():
        return Response(content=_payload(sky_aircraft.off_answer()), media_type="application/json")
    wait_s = limiter.admit([((str(user.id), "sky_aircraft"), _rate_per_min(), WINDOW_S)])
    if wait_s is not None:
        return JSONResponse(
            status_code=429,
            content={"detail": "Too many sky requests"},
            headers={"Retry-After": str(max(1, math.ceil(wait_s)))},
        )
    position = _position(await request.body())
    if isinstance(position, JSONResponse):
        return position
    payload = None
    try:
        payload = _payload(await sky_aircraft.aircraft_near(*position))
    except Exception as exc:
        logger.warning("Sky aircraft engine failed: %s", type(exc).__name__)
    # Outside the handler, so a failure of the fallback itself is not chained to
    # the first exception, whose text can carry the position.
    if payload is None:
        payload = _payload(sky_aircraft.off_answer())
    return Response(content=payload, media_type="application/json")
