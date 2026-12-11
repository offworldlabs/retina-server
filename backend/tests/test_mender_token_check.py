"""The scheduled check that asks Mender whether it still accepts MENDER_PAT."""

import asyncio
import base64
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from services import mender
from services.tasks import mender_token_check as check

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def _jwt(claims: dict) -> str:
    def part(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'RS256', 'typ': 'JWT'})}.{part(claims)}.c2lnbmF0dXJl"


FAR_OFF = _jwt({"exp": (NOW + timedelta(days=365)).timestamp()})


@pytest.fixture(autouse=True)
def _api_mode_with_a_token(monkeypatch):
    """The check's own preconditions, whatever the shell exported."""
    monkeypatch.delenv("MENDER_SOURCE", raising=False)
    monkeypatch.delenv("MENDER_TOKEN_CHECK_INTERVAL_S", raising=False)
    monkeypatch.delenv("MENDER_SERVER", raising=False)
    monkeypatch.delenv("MENDER_TIMEOUT_S", raising=False)
    monkeypatch.setenv("MENDER_PAT", FAR_OFF)


def _mender_answers(monkeypatch, status_code: int, seen: list | None = None) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(status_code, json=[] if status_code == 200 else {"error": "unauthorized"})

    monkeypatch.setattr(mender, "_transport", httpx.MockTransport(handler))


def _mender_is_down(monkeypatch) -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("no route")

    monkeypatch.setattr(mender, "_transport", httpx.MockTransport(handler))


# ── token_status ─────────────────────────────────────────────────────────────


async def test_token_status_asks_the_endpoint_registration_reads_for_one_device(monkeypatch):
    seen: list[httpx.Request] = []
    _mender_answers(monkeypatch, 401, seen)

    assert await mender.token_status() == 401

    (request,) = seen
    assert request.url.host == "hosted.mender.io"
    assert request.url.path == "/api/management/v2/devauth/devices"
    assert request.url.params["per_page"] == "1"
    assert request.headers["Authorization"] == f"Bearer {FAR_OFF}"


async def test_token_status_raises_when_there_is_no_answer(monkeypatch):
    _mender_is_down(monkeypatch)

    with pytest.raises(mender.MenderUnreachable):
        await mender.token_status()


# ── run_check ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("status_code", [401, 403])
async def test_a_refused_token_alerts_critical(monkeypatch, alerts, status_code):
    _mender_answers(monkeypatch, status_code)

    active = await check.run_check(set(), now=NOW)

    assert active == {check.REJECTED}
    ((alert_type, message, meta),) = alerts
    assert alert_type == check.REJECTED
    assert f"status {status_code}" in message
    assert meta == {"severity": "critical"}


async def test_a_refused_token_is_re_sent_every_cycle_it_holds(monkeypatch, alerts):
    """send_alert's cooldown decides how often it actually goes, as for the health monitor."""
    _mender_answers(monkeypatch, 401)

    await check.run_check({check.REJECTED}, now=NOW)

    assert [a[0] for a in alerts] == [check.REJECTED]


async def test_an_accepted_token_sends_nothing(monkeypatch, alerts):
    _mender_answers(monkeypatch, 200)

    assert await check.run_check(set(), now=NOW) == set()
    assert alerts == []


async def test_an_accepted_token_resolves_a_rejection(monkeypatch, alerts):
    _mender_answers(monkeypatch, 200)

    assert await check.run_check({check.REJECTED}, now=NOW) == set()
    assert alerts == [(f"resolved:{check.REJECTED}", f"Resolved: {check.REJECTED}", {"severity": "info"})]


@pytest.mark.parametrize("outage", ["down", "500"])
async def test_no_verdict_neither_raises_nor_resolves(monkeypatch, alerts, outage):
    """Mender down or erroring says nothing about the token: a rejection on file
    stays on file without being re-sent, and none is invented."""
    if outage == "down":
        _mender_is_down(monkeypatch)
    else:
        _mender_answers(monkeypatch, 500)

    assert await check.run_check({check.REJECTED}, now=NOW) == {check.REJECTED}
    assert await check.run_check(set(), now=NOW) == set()
    assert alerts == []


async def test_a_token_near_its_expiry_warns(monkeypatch, alerts):
    monkeypatch.setenv("MENDER_PAT", _jwt({"exp": (NOW + timedelta(days=3)).timestamp()}))
    _mender_answers(monkeypatch, 200)

    assert await check.run_check(set(), now=NOW) == {check.EXPIRING}
    ((alert_type, message, meta),) = alerts
    assert alert_type == check.EXPIRING
    assert "2026-12-13 12:00 UTC" in message
    assert "in 3 day(s)" in message
    assert meta == {"severity": "warning"}


async def test_an_expired_token_says_so_alongside_the_rejection(monkeypatch, alerts):
    monkeypatch.setenv("MENDER_PAT", _jwt({"exp": (NOW - timedelta(days=1)).timestamp()}))
    _mender_answers(monkeypatch, 401)

    assert await check.run_check(set(), now=NOW) == {check.EXPIRING, check.REJECTED}
    messages = {alert_type: message for alert_type, message, _ in alerts}
    assert messages[check.EXPIRING].startswith("MENDER_PAT expired at 2026-12-09 12:00 UTC")


async def test_a_replaced_token_resolves_the_expiry_warning(monkeypatch, alerts):
    _mender_answers(monkeypatch, 200)

    assert await check.run_check({check.EXPIRING}, now=NOW) == set()
    assert [a[0] for a in alerts] == [f"resolved:{check.EXPIRING}"]


@pytest.mark.parametrize(
    "token",
    [
        "not-a-jwt",
        "a.b.c",
        _jwt({"sub": "no exp"}),
        _jwt({"exp": "soon"}),
        _jwt({"exp": 1e30}),
    ],
)
def test_an_unreadable_expiry_is_none(token):
    assert check.token_expiry(token) is None


def test_the_expiry_is_read_from_the_claim():
    assert check.token_expiry(FAR_OFF) == NOW + timedelta(days=365)


# ── when it runs ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("source", "pat", "expected"),
    [
        (None, FAR_OFF, True),
        ("api", FAR_OFF, True),
        ("shadow", FAR_OFF, True),
        ("mirror", FAR_OFF, False),
        ("api", "", False),
    ],
)
def test_it_applies_only_where_registration_uses_the_token(monkeypatch, source, pat, expected):
    if source is not None:
        monkeypatch.setenv("MENDER_SOURCE", source)
    monkeypatch.setenv("MENDER_PAT", pat)

    assert check.applies() is expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 900.0),
        ("", 900.0),
        ("60", 60.0),
        ("0", 0.0),
        ("fifteen minutes", 900.0),
        ("nan", 900.0),
        ("inf", 900.0),
    ],
)
def test_interval(monkeypatch, raw, expected):
    if raw is not None:
        monkeypatch.setenv("MENDER_TOKEN_CHECK_INTERVAL_S", raw)

    assert check.interval_s() == expected


@pytest.mark.parametrize("env", [{"MENDER_SOURCE": "mirror"}, {"MENDER_TOKEN_CHECK_INTERVAL_S": "0"}])
async def test_the_task_returns_at_once_when_it_does_not_apply(monkeypatch, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    await asyncio.wait_for(check.mender_token_check_task(), timeout=1)


async def test_the_task_checks_after_its_first_delay(monkeypatch, alerts):
    monkeypatch.setattr(check, "FIRST_CHECK_DELAY_S", 0.0)
    monkeypatch.setenv("MENDER_TOKEN_CHECK_INTERVAL_S", "3600")
    _mender_answers(monkeypatch, 401)

    task = asyncio.create_task(check.mender_token_check_task())
    try:
        for _ in range(100):
            if alerts:
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()

    assert [a[0] for a in alerts] == [check.REJECTED]
