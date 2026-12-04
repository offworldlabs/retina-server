"""The signed-in account's anomaly alerts: whether it wants them and from where,
the live location its app sends for them (services/anomaly_alert_subscriptions.py),
and the prediction each alert was sent on, which only that account reads.

Every route takes `CookieAccount`: an app or console session of a real
account. An Access identity or the anonymous admin has no account to alert,
and is 401.

While alerts are off for the whole deployment (services/anomaly_alert_config.py,
active()), nothing is stored and nothing is counted: a change answers the
settings unchanged and a location 204, with `available` false, so the app keeps
one code path. Turning alerts off is the exception, so an account can take back
what it left before the switch.

The bodies carry coordinates, so nothing here logs, and a refusal's detail
names the field and never the value. A body outside the schema is answered by
routes/nodes.py's validation handler, which leaves the values out as well.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from routes.owner import CookieAccount
from services import anomaly_alert_config, anomaly_alert_subscriptions
from services.anomaly_alert_subscriptions import KEEP, AlertSettings, LocationOutcome
from services.anomaly_prediction import PathPoint
from services.anomaly_visibility import Sighting, sighting

router = APIRouter(prefix="/api/auth/me", tags=["auth"])

# (requests admitted, window in seconds) per account. A settings screen changes
# a few times a day; the app sends a location at most every few minutes while
# it moves, and the counter allows one every ten seconds within a burst.
SETTINGS_LIMITS: tuple[tuple[int, int], ...] = ((30, 3600), (200, 86400))
LOCATION_LIMITS: tuple[tuple[int, int], ...] = ((60, 600), (1440, 86400))
SETTINGS_SCOPE = "anomaly_alert_settings"
LOCATION_SCOPE = "anomaly_alert_location"

#: How far ahead of the server's clock a fix may claim to have been taken.
MAX_CLOCK_AHEAD_S = 300.0

# Finite numbers only: NaN and the infinities fail in the model, so they are a
# 422 like any other value out of range.
Latitude = Annotated[float, Field(ge=-90, le=90, allow_inf_nan=False)]
Longitude = Annotated[float, Field(ge=-180, le=180, allow_inf_nan=False)]

_UNAVAILABLE_S = "5"

_NOT_SIGNED_IN: dict[int | str, dict[str, Any]] = {
    401: {"description": "No session of an account: signed out, or an Access identity or the anonymous admin."}
}
_REFUSED: dict[int | str, dict[str, Any]] = {
    422: {
        "description": "The body does not fit the schema, or breaks a rule. `detail` says which field, never "
        "the value sent."
    }
}
_TOO_MANY: dict[int | str, dict[str, Any]] = {
    429: {
        "description": "Too many requests from this account. Wait `Retry-After` seconds, then ask again.",
        "headers": {
            "Retry-After": {
                "description": "Whole seconds until every full window has room again.",
                "required": True,
                "schema": {"type": "integer", "minimum": 1},
            }
        },
    }
}
_NOT_NOW: dict[int | str, dict[str, Any]] = {
    503: {"description": "The database is busy. Wait `Retry-After` seconds, then ask again."}
}
_NOT_LIVE: dict[int | str, dict[str, Any]] = {
    409: {"description": "Not stored: the account has alerts off, or has them from a fixed location."}
}
_NO_PREDICTION: dict[int | str, dict[str, Any]] = {
    404: {
        "description": "No alert of this account's has that id, its read window has passed, or this server sends "
        "no anomaly alerts. The answer is the same for each."
    }
}

#: anomaly_alerts.id is String(32): a longer id names no alert, and is not looked up.
_ALERT_ID_LENGTH = 32


class FixedLocation(BaseModel):
    """A place, in degrees."""

    model_config = ConfigDict(extra="forbid", strict=True)

    lat: Latitude
    lon: Longitude


class AnomalyAlertChange(BaseModel):
    """What the account changes about its alerts. A key left out is left alone,
    and so is null for `enabled` and `mode`; null clears the other two."""

    # Strict and closed, as routes/owner.py's NodeEdit is.
    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool | None = None
    mode: Literal["live", "fixed"] | None = None
    fixed_location: FixedLocation | None = None
    #: Within max_range_km, which the settings answer.
    max_distance_km: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None


class LiveLocation(BaseModel):
    """Where the app's device is, and when it took the fix."""

    model_config = ConfigDict(extra="forbid", strict=True)

    lat: Latitude
    lon: Longitude
    #: The device's own estimate of its error, in metres.
    accuracy_m: Annotated[float, Field(ge=0, le=10000, allow_inf_nan=False)]
    #: When the fix was taken, in seconds since the epoch.
    observed_at: Annotated[float, Field(gt=0, allow_inf_nan=False)]


class PredictedPosition(BaseModel):
    """Where the object is predicted to be at `t`."""

    model_config = ConfigDict(from_attributes=True)

    #: Seconds since the epoch.
    t: float
    lat: float
    lon: float
    #: Height above the ellipsoid, in metres.
    alt_m: float
    #: How far from here the object may be by then, in metres.
    sigma_m: float


class SkyPosition(BaseModel):
    """Where to look for the object at `t`, from the account's location."""

    model_config = ConfigDict(from_attributes=True)

    #: Seconds since the epoch.
    t: float
    #: Degrees clockwise from true north, in [0, 360).
    az_deg: float
    #: Degrees above the horizon.
    el_deg: float
    #: The straight-line distance, in metres.
    range_m: float
    #: High enough and near enough to be worth looking for.
    visible: bool


class AnomalyAlertPrediction(BaseModel):
    """An alert's predicted path, and where to look along it from where the
    account is now."""

    alert_id: str
    #: The object's "hex" in the public feed.
    object_id: str
    #: When the alert was raised, in seconds since the epoch.
    created_at: float
    path: list[PredictedPosition]
    #: One per path point, in order; empty while the account has no usable location.
    steps: list[SkyPosition]
    #: The earliest visible step, if any.
    first_visible: SkyPosition | None
    #: The highest visible step, the earliest of equals, if any.
    best: SkyPosition | None


class AnomalyAlertSettings(BaseModel):
    """The account's alerts as they stand, and this server's limits on them."""

    enabled: bool
    mode: Literal["live", "fixed"]
    fixed_location: FixedLocation | None
    max_distance_km: float | None
    #: The farthest away an object alerts at all, in km.
    max_range_km: float
    #: When the stored live location was taken, in seconds since the epoch.
    live_location_at: float | None
    #: False while this server sends no anomaly alerts.
    available: bool


def _answer(stored: AlertSettings) -> AnomalyAlertSettings:
    fixed = (
        None
        if stored.fixed_lat is None or stored.fixed_lon is None
        else FixedLocation(lat=stored.fixed_lat, lon=stored.fixed_lon)
    )
    return AnomalyAlertSettings(
        enabled=stored.enabled,
        mode="fixed" if stored.mode == "fixed" else "live",
        fixed_location=fixed,
        max_distance_km=stored.max_distance_km,
        max_range_km=anomaly_alert_config.max_range_km(),
        live_location_at=None if stored.live_location_at is None else stored.live_location_at.timestamp(),
        available=anomaly_alert_config.active(),
    )


async def _admit(scope: str, user_id: str, limits: tuple[tuple[int, int], ...]) -> None:
    wait = await anomaly_alert_subscriptions.admit(scope, user_id, limits)
    if wait is not None:
        raise HTTPException(
            status_code=429, detail=f"Too many requests; try again in {wait} s.", headers={"Retry-After": str(wait)}
        )


def _not_stored() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail="Anomaly alerts are temporarily unavailable",
        headers={"Retry-After": _UNAVAILABLE_S},
    )


def _signed_out() -> HTTPException:
    # Signed out, or deleted, while the request was on its way.
    return HTTPException(status_code=401, detail="Not authenticated")


@router.get("/anomaly-alerts", response_model=AnomalyAlertSettings, responses=_NOT_SIGNED_IN)
async def my_anomaly_alerts(account: CookieAccount) -> AnomalyAlertSettings:
    """The caller's anomaly alerts: off, until they choose."""
    user, _ = account
    return _answer(await anomaly_alert_subscriptions.settings(str(user.id)))


@router.patch(
    "/anomaly-alerts",
    response_model=AnomalyAlertSettings,
    responses={**_NOT_SIGNED_IN, **_REFUSED, **_TOO_MANY, **_NOT_NOW},
)
async def change_my_anomaly_alerts(account: CookieAccount, body: AnomalyAlertChange) -> AnomalyAlertSettings:
    """Change the caller's anomaly alerts, and answer them as they now stand.

    Alerts on from a fixed location need one, given now or before. Turning them
    off always works, and leaves no location stored: the fixed one is cleared,
    one sent with the change included, and the live one deleted, as are the
    alerts already sent.
    """
    user, _ = account
    user_id = str(user.id)
    now = datetime.now(UTC)
    try:
        if not anomaly_alert_config.active():
            if body.enabled is False:
                return _answer(await anomaly_alert_subscriptions.withdraw(user_id, now=now))
            return _answer(await anomaly_alert_subscriptions.settings(user_id))
        # Turning alerts off is never refused by the counter, because withdrawing must always work
        # (it only deletes, and nginx's session zone still bounds the requests).
        if body.enabled is not False:
            await _admit(SETTINGS_SCOPE, user_id, SETTINGS_LIMITS)
        given = body.model_fields_set
        place = body.fixed_location
        stored = await anomaly_alert_subscriptions.change_settings(
            user_id,
            now=now,
            enabled=body.enabled,
            mode=body.mode,
            fixed_location=KEEP if "fixed_location" not in given else None if place is None else (place.lat, place.lon),
            max_distance_km=body.max_distance_km if "max_distance_km" in given else KEEP,
        )
    except anomaly_alert_subscriptions.Refused as refused:
        raise HTTPException(status_code=422, detail=str(refused)) from None
    except anomaly_alert_subscriptions.AccountGone:
        raise _signed_out() from None
    except anomaly_alert_subscriptions.NotStored:
        raise _not_stored() from None
    return _answer(stored)


@router.put(
    "/anomaly-alerts/location",
    status_code=204,
    responses={**_NOT_SIGNED_IN, **_NOT_LIVE, **_REFUSED, **_TOO_MANY, **_NOT_NOW},
)
async def send_my_location(account: CookieAccount, body: LiveLocation) -> None:
    """Store where the caller's device is, for alerts from its live location.

    It lives as long as the app session that sent it, and no longer than
    ANOMALY_ALERT_LIVE_STALE_S after it was taken. A fix taken more than five
    minutes ahead of the server's clock, or already that old, is 422.
    """
    if not anomaly_alert_config.active():
        return
    user, session = account
    user_id = str(user.id)
    await _admit(LOCATION_SCOPE, user_id, LOCATION_LIMITS)
    now = datetime.now(UTC)
    # Compared as numbers before any conversion: a datetime cannot hold every
    # number the schema admits.
    if body.observed_at > now.timestamp() + MAX_CLOCK_AHEAD_S:
        raise HTTPException(status_code=422, detail="observed_at is ahead of the server's clock")
    if body.observed_at <= now.timestamp() - anomaly_alert_config.live_stale_s():
        raise HTTPException(status_code=422, detail="observed_at is too old to alert from")
    try:
        outcome = await anomaly_alert_subscriptions.store_live_location(
            user_id,
            session.id,
            body.lat,
            body.lon,
            body.accuracy_m,
            datetime.fromtimestamp(body.observed_at, UTC),
            now=now,
        )
    except anomaly_alert_subscriptions.NotStored:
        raise _not_stored() from None
    if outcome is LocationOutcome.OFF:
        raise HTTPException(status_code=409, detail="Anomaly alerts are off")
    if outcome is LocationOutcome.FIXED:
        raise HTTPException(status_code=409, detail="Anomaly alerts use a fixed location")
    if outcome is LocationOutcome.GONE:
        raise _signed_out()


@router.get(
    "/anomaly-alerts/predictions/{alert_id}",
    response_model=AnomalyAlertPrediction,
    responses={**_NOT_SIGNED_IN, **_NO_PREDICTION},
)
async def my_alert_prediction(account: CookieAccount, alert_id: str) -> AnomalyAlertPrediction:
    """Where the object of one of the caller's alerts is predicted to go, and
    where to look for it along the way from the caller's location now.

    Only the account the alert went to reads it, and only for
    ANOMALY_ALERT_READ_WINDOW_S after it was raised. The steps are read from
    the account's location as the watcher would take it now, and are empty
    while there is none.
    """
    # One answer for every refusal, so another account's alert is never confirmed.
    not_found = HTTPException(status_code=404, detail="No such alert")
    if not anomaly_alert_config.active() or len(alert_id) > _ALERT_ID_LENGTH:
        raise not_found
    user, _ = account
    user_id = str(user.id)
    now = datetime.now(UTC)
    alert = await anomaly_alert_subscriptions.sent_alert(user_id, alert_id)
    if alert is None or now > alert.created_at + timedelta(seconds=anomaly_alert_config.read_window_s()):
        raise not_found
    path = [PathPoint(**point) for point in json.loads(alert.path_json)]
    location = await anomaly_alert_subscriptions.usable_location(user_id, now=now)
    seen = (
        Sighting(steps=[], first_visible=None, best=None)
        if location is None
        else sighting(
            path,
            location.lat,
            location.lon,
            min_elevation_deg=anomaly_alert_config.min_elevation_deg(),
            max_range_m=location.max_range_m,
        )
    )
    return AnomalyAlertPrediction.model_validate(
        {
            "alert_id": alert_id,
            "object_id": alert.object_id,
            "created_at": alert.created_at.timestamp(),
            "path": path,
            "steps": seen.steps,
            "first_visible": seen.first_visible,
            "best": seen.best,
        }
    )
