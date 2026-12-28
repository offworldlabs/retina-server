"""Sky objects other than aircraft for a signed-in app account, under one per-account rate.

Satellites, balloons and launches are served here and spend the same counter.
The satellite and launch routes take no position, since the app works out where
each satellite is and which launch is near enough to be seen. The balloon route
takes one in the body, as the aircraft route does, and never logs it. A failure
is logged by its class alone.
"""

import logging
import math
import os
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from routes.owner import CookieAccount
from routes.sky_aircraft import _position
from services import sky_balloons, sky_launches, sky_satellites
from services.node_rate_limits import FixedWindowCounters
from services.sky_balloons import SkyBalloonsAnswer
from services.sky_launches import SkyLaunchesAnswer
from services.sky_satellites import SkySatellitesAnswer

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth/me", tags=["auth"])

RATE_ENV = "SKY_OBJECTS_RATE_PER_MIN"
DEFAULT_RATE_PER_MIN = 30
RATE_BOUNDS = (6, 600)
WINDOW_S = 60

# One counter per account for every sky-object route; keys are account ids,
# bounded as the aircraft route's are.
limiter = FixedWindowCounters(time.monotonic, 10_000, refuse_when_full=True, label="sky objects rate limit map")

_rate_warned = False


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


def _json(answer: BaseModel) -> Response:
    # Written by the model itself, and not validated again by FastAPI on every
    # request: the answer was validated when it was built.
    return Response(content=answer.model_dump_json(), media_type="application/json")


@router.get("/sky/satellites", response_model=SkySatellitesAnswer)
async def sky_satellite_elements(account: CookieAccount):
    """The element sets of the brightest satellites, from the copy of CelesTrak's list the server keeps.

    The order is the caller's session first (401 before anything else), then the
    flag, then the per-account rate. Off, the answer is the unavailable one and
    costs the caller no rate, no database read and no upstream request.
    """
    user, _ = account
    if not sky_satellites.enabled():
        return _json(sky_satellites.off_answer())
    wait_s = limiter.admit([((str(user.id), "sky_objects"), _rate_per_min(), WINDOW_S)])
    if wait_s is not None:
        return JSONResponse(
            status_code=429,
            content={"detail": "Too many sky requests"},
            headers={"Retry-After": str(max(1, math.ceil(wait_s)))},
        )
    answer = None
    try:
        answer = await sky_satellites.satellites()
    except Exception as exc:
        logger.warning("Sky satellites failed: %s", type(exc).__name__)
    if answer is None:
        answer = sky_satellites.off_answer()
    return _json(answer)


@router.post("/sky/balloons", response_model=SkyBalloonsAnswer)
async def sky_balloons_near(request: Request, account: CookieAccount):
    """The live weather balloons near the place in the body, nearest first.

    The order is the caller's session first (401 before anything else), then the
    flag, then the per-account rate, then the body. Off, the answer is the
    unavailable one and costs the caller no rate and no body read. The place is
    only used for the distance: nothing here stores, logs or sends it.
    """
    user, _ = account
    if not sky_balloons.enabled():
        return _json(sky_balloons.off_answer())
    wait_s = limiter.admit([((str(user.id), "sky_objects"), _rate_per_min(), WINDOW_S)])
    if wait_s is not None:
        return JSONResponse(
            status_code=429,
            content={"detail": "Too many sky requests"},
            headers={"Retry-After": str(max(1, math.ceil(wait_s)))},
        )
    position = _position(await request.body())
    if isinstance(position, JSONResponse):
        return position
    answer = None
    try:
        answer = await sky_balloons.balloons_near(*position)
    except Exception as exc:
        logger.warning("Sky balloons failed: %s", type(exc).__name__)
    # Outside the handler, so a failure of the fallback itself is not chained to
    # the first exception, whose text can carry the position.
    if answer is None:
        answer = sky_balloons.off_answer()
    return _json(answer)


@router.get("/sky/launches", response_model=SkyLaunchesAnswer)
async def sky_upcoming_launches(account: CookieAccount):
    """The upcoming rocket launches from an hour ago to a week ahead, from the copy of Launch Library 2's schedule the server keeps.

    The order is the caller's session first (401 before anything else), then the
    flag, then the per-account rate. Off, the answer is the unavailable one and
    costs the caller no rate, no database read and no upstream request.
    """
    user, _ = account
    if not sky_launches.enabled():
        return _json(sky_launches.off_answer())
    wait_s = limiter.admit([((str(user.id), "sky_objects"), _rate_per_min(), WINDOW_S)])
    if wait_s is not None:
        return JSONResponse(
            status_code=429,
            content={"detail": "Too many sky requests"},
            headers={"Retry-After": str(max(1, math.ceil(wait_s)))},
        )
    answer = None
    try:
        answer = await sky_launches.launches()
    except Exception as exc:
        logger.warning("Sky launches failed: %s", type(exc).__name__)
    if answer is None:
        answer = sky_launches.off_answer()
    return _json(answer)


class SkySources(BaseModel):
    satellites: bool
    balloons: bool
    launches: bool


@router.get("/sky/sources", response_model=SkySources)
async def sky_sources(account: CookieAccount):
    """Which sky sources this server has switched on.

    The app asks only the sources that are on, and never sends a place to one
    that is off. It costs no rate and touches no database or upstream.
    """
    return SkySources(
        satellites=sky_satellites.enabled(),
        balloons=sky_balloons.enabled(),
        launches=sky_launches.enabled(),
    )
