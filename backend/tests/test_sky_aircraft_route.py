"""POST /api/auth/me/sky/aircraft: who may ask, what is refused, answered and never written down."""

import pytest

from routes import sky_aircraft as route
from services import sky_aircraft
from tests.owner_helpers import as_user, real_sessions, sign_in

URL = "/api/auth/me/sky/aircraft"
POS = {"lat": 1.2345, "lon": -140.6789}
PLANE = {"hex": "abc123", "callsign": "TEST1", "azimuth_deg": 45.5, "elevation_deg": 12.25, "range_m": 5000.0}
SKY = sky_aircraft.SkyAnswer(True, True, 7.5, 150.0, [PLANE])
OFF = {"available": False, "stale": False, "age_s": None, "range_km": 100.0, "aircraft": []}


@pytest.fixture
def sky(client, monkeypatch):
    """Ada signed in, the flag on, the rate cap 6, an engine that records what it is asked."""
    real_sessions(monkeypatch)
    calls = []

    async def near(lat, lon):
        calls.append((lat, lon))
        return SKY

    monkeypatch.setattr(sky_aircraft, "enabled", lambda: True)
    monkeypatch.setattr(sky_aircraft, "off_answer", lambda: sky_aircraft.SkyAnswer(False, False, None, 100.0, []))
    monkeypatch.setattr(sky_aircraft, "aircraft_near", near)
    monkeypatch.setenv(route.RATE_ENV, "6")
    route.limiter.reset()
    as_user(client, sign_in(client, "ada@example.com"))
    return client, calls


def test_no_session_is_401_before_the_flag_the_body_or_the_engine(sky, monkeypatch):
    client, calls = sky
    as_user(client, None)
    for flag in (False, True):
        monkeypatch.setattr(sky_aircraft, "enabled", lambda flag=flag: flag)
        r = client.post(URL, json={"lat": "not a number"})
        assert (r.status_code, r.json()) == (401, {"detail": "Not authenticated"})
    assert calls == []


def test_flag_off_answers_unavailable_without_the_engine_or_the_rate(sky, monkeypatch):
    client, calls = sky
    monkeypatch.setattr(sky_aircraft, "enabled", lambda: False)
    assert [client.post(URL, content=b"not json").json() for _ in range(8)] == [OFF] * 8
    assert calls == []


def test_flag_on_answers_the_engine_with_plain_floats(sky):
    client, calls = sky
    r = client.post(URL, json=POS)
    assert r.json() == {"available": True, "stale": True, "age_s": 7.5, "range_km": 150.0, "aircraft": [PLANE]}
    assert client.post(URL, json={"lat": 1, "lon": -140}).status_code == 200
    assert calls == [(1.2345, -140.6789), (1.0, -140.0)]
    assert all(type(v) is float for call in calls for v in call)


def test_bad_bodies_are_422_naming_the_field_never_the_value(sky):
    client, calls = sky
    bad = [
        ({"lat": True, "lon": -140.6789}, ["body", "lat"]),
        ({"lat": 1.2345, "lon": "-140.6789"}, ["body", "lon"]),
        ({"lat": 91.4321, "lon": -140.6789}, ["body", "lat"]),
        ({"lat": 1.2345, "lon": -140.6789, "zzz": 3}, ["body"]),
        ([1.2345, -140.6789], ["body"]),
    ]
    for body, loc in bad:
        r = client.post(URL, json=body)
        assert r.status_code == 422
        assert [e["loc"] for e in r.json()["detail"]] == [loc]
        assert not any(s in r.text for s in ("1.2345", "140.6789", "91.4321", "zzz", "input"))
    r = client.post(URL, json={"lat": 91.4321, "lon": 5})
    assert r.json()["detail"] == [{"loc": ["body", "lat"], "msg": "lat must be a number between -90 and 90"}]
    assert calls == []


def test_the_seventh_request_in_a_minute_is_429_for_that_account_only(sky):
    client, _ = sky
    assert [client.post(URL, json=POS).status_code for _ in range(6)] == [200] * 6
    r = client.post(URL, json=POS)
    assert (r.status_code, r.json()) == (429, {"detail": "Too many sky requests"})
    assert int(r.headers["Retry-After"]) >= 1
    as_user(client, sign_in(client, "bob@example.com"))
    assert client.post(URL, json=POS).status_code == 200


def test_no_log_record_holds_a_coordinate_even_when_the_engine_fails(sky, monkeypatch, caplog):
    client, _ = sky
    caplog.set_level("DEBUG")

    async def failing(lat, lon):
        raise RuntimeError(f"upstream refused {lat} {lon} at /v2/point/{lat}/{lon}/90")

    first = [client.post(URL, json=POS), client.post(URL, json={"lat": "x"})]
    monkeypatch.setattr(sky_aircraft, "aircraft_near", failing)
    rest = [client.post(URL, json=POS) for _ in range(5)]
    assert [r.status_code for r in first + rest] == [200, 422, 200, 200, 200, 200, 429]
    assert rest[0].json() == OFF
    seen = caplog.text + str([r.args for r in caplog.records])
    assert "RuntimeError" in seen
    assert not any(c in seen for c in ("1.2345", "140.6789"))
