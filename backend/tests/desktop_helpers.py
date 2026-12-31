"""Act as a computer asking to be linked and as the owner answering it, over
the real routes.

`link` goes all the way, and the calls it is made of are here for a test that
stops part-way. `client` is a TestClient on the application's own database.
"""

from tests.claim_mail_helpers import HOST_APP
from tests.owner_helpers import as_user, real_sessions

MACHINE = "a" * 64
OTHER_MACHINE = "b" * 64

_ACCEPTED = {"version": "2026-07-01", "accepted_at": "2026-12-29T09:12:00Z"}
CONFIG = {
    "rx_lat": 51.42,
    "rx_lon": -0.91,
    "rx_alt_ft": 120.0,
    "tx_lat": 51.37,
    "tx_lon": -0.88,
    "tx_alt_ft": 900.0,
    "tx_callsign": "Crystal Palace",
    "fc_hz": 570_000_000.0,
    "fs_hz": 2_000_000.0,
    "beam_width_deg": None,
    "beam_azimuth_deg": None,
    "max_range_km": 50.0,
    "cpi_s": 0.5,
    "delay_tolerance_us": 6.67,
    "doppler_tolerance_hz": 5.0,
}


def open_linking(monkeypatch) -> None:
    """Switch linking on, with a page to send people to, and answer requests by
    their session alone."""
    monkeypatch.setenv("DESKTOP_LINKING_ENABLED", "1")
    monkeypatch.setenv("HOST_APP", HOST_APP)
    real_sessions(monkeypatch)


def start(client, machine=MACHINE, **over):
    """The answer to a computer asking for a code."""
    body = {"machine_id": machine, "device_type": "desktop-macos-arm64", "app_version": "0.2.0", **over}
    return client.post("/v1/nodes/link", json=body)


def poll(client, device_code: str) -> dict:
    response = client.post("/v1/nodes/link/poll", json={"device_code": device_code})
    assert response.status_code == 200, response.text
    return response.json()


def answer(client, token, user_code: str, choice="new", node_id=None):
    """The answer to the owner behind session `token` linking the computer."""
    as_user(client, token)
    return client.post(f"/api/link/{user_code}/approve", json={"choice": choice, "node_id": node_id})


def register(client, device_code: str, machine=MACHINE, **over):
    """The answer to a computer registering with an approved code."""
    body = {
        "device_code": device_code,
        "machine_id": machine,
        "board_model": "desktop-macos-arm64",
        "agreements": {"licence": _ACCEPTED, "publication": {**_ACCEPTED, "choice": "public"}},
        "config": CONFIG,
        **over,
    }
    return client.post("/v1/nodes/link/register", json=body)


def approved(client, token, machine=MACHINE, choice="new", node_id=None) -> str:
    """The device code of a request the owner behind session `token` approved."""
    codes = start(client, machine)
    assert codes.status_code == 200, codes.text
    said = answer(client, token, codes.json()["user_code"], choice, node_id)
    assert said.status_code == 200, said.text
    return codes.json()["device_code"]


def link(client, token, machine=MACHINE, choice="new", node_id=None, **over) -> tuple[str, str]:
    """Link a computer to the account behind session `token`: its node id and bearer."""
    registered = register(client, approved(client, token, machine, choice, node_id), machine, **over)
    assert registered.status_code == 200, registered.text
    return registered.json()["node_id"], registered.json()["token"]


def beat(client, bearer: str, machine: str | None = MACHINE):
    """The answer to a heartbeat with this bearer, from this computer or, for
    None, from one that does not say which it is."""
    headers = {"Authorization": f"Bearer {bearer}"}
    if machine is not None:
        headers["Retina-Machine-Id"] = machine
    body = {"state": "streaming", "uptime_s": 1, "boot_id": "k3n8v2qp71ab", "config_version": 1}
    return client.post("/v1/nodes/heartbeat", json=body, headers=headers)
