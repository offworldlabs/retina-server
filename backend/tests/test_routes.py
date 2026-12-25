"""Tests for HTTP API routes — health, detections, tower-usage stats, WebSocket auth."""

import asyncio
import time

import pytest

from core import state
from services.tasks.aircraft_flush import _flush_once
from services.tasks.analytics_refresh import _refresh_analytics_and_nodes
from tests.route_helpers import entitled_key_headers

# ── Health ────────────────────────────────────────────────────────────────────


class TestHealth:
    def test_health_returns_ok(self, client):
        r = client.get("/api/health")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok"
        # Not health: the console reads this to decide whether to show the
        # simulator surface (routes/health.py). Present and boolean is the
        # contract; its value depends on SYNTHETIC_FLEET_ENABLED. The same goes
        # for polled_radar_probation and POLLED_RADAR_PROBATION_ENABLED, for
        # polled_radar_polling and POLLED_RADAR_POLLING_ENABLED, and for
        # polled_radar_registration and POLLED_RADAR_REGISTRATION_ENABLED.
        assert isinstance(body["synthetic_fleet"], bool)
        assert isinstance(body["polled_radar_probation"], bool)
        assert isinstance(body["polled_radar_polling"], bool)
        assert isinstance(body["polled_radar_registration"], bool)
        assert set(body) == {
            "status",
            "synthetic_fleet",
            "polled_radar_probation",
            "polled_radar_polling",
            "polled_radar_registration",
        }


# ── Detections ────────────────────────────────────────────────────────────────


class TestDetections:
    def test_missing_api_key_returns_401(self, client):
        r = client.post(
            "/api/radar/detections",
            json={"node_id": "test", "timestamp": time.time()},
        )
        assert r.status_code == 401

    def test_valid_detection_accepted(self, client):
        r = client.post(
            "/api/radar/detections",
            json={"node_id": "test-http", "timestamp": time.time(), "detections": []},
            headers={"X-API-Key": "test-key-abc123"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok"
        assert "frames_queued" in body

    def test_no_timestamp_frame_skipped(self, client):
        r = client.post(
            "/api/radar/detections",
            json={"node_id": "test-http", "frames": [{"no_ts": True}]},
            headers={"X-API-Key": "test-key-abc123"},
        )
        assert r.status_code == 200
        assert r.json()["frames_queued"] == 0

    def test_bulk_endpoint_validates_shape(self, client):
        r = client.post(
            "/api/radar/detections/bulk",
            json={"nodes": "not-a-list"},
            headers={"X-API-Key": "test-key-abc123"},
        )
        assert r.status_code == 422  # Pydantic validation error

    def test_bulk_accepts_valid(self, client):
        r = client.post(
            "/api/radar/detections/bulk",
            json={"nodes": [{"node_id": "bulk-1", "frames": [{"timestamp": 1.0}]}]},
            headers={"X-API-Key": "test-key-abc123"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "ok"
        assert body["frames_queued"] >= 1


# ── Request size limit ────────────────────────────────────────────────────────


class TestRequestSizeLimit:
    def test_oversized_body_rejected(self, client):
        """Requests declaring Content-Length > MAX_REQUEST_BODY_BYTES get 413."""
        r = client.post(
            "/api/radar/detections",
            content=b"x" * 100,  # small body but big content-length header
            headers={
                "Content-Length": str(10 * 1024 * 1024),  # 10 MB
                "Content-Type": "application/json",
                "X-API-Key": "test-key-abc123",
            },
        )
        assert r.status_code == 413


# ── CORS ──────────────────────────────────────────────────────────────────────


class TestCORS:
    def test_cors_allows_configured_origin(self, client):
        r = client.options(
            "/api/health",
            headers={
                "Origin": "https://retina.fm",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert r.headers.get("access-control-allow-origin") == "https://retina.fm"

    def test_cors_rejects_unknown_origin(self, client):
        r = client.options(
            "/api/health",
            headers={
                "Origin": "https://evil.com",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert r.headers.get("access-control-allow-origin") != "https://evil.com"

    def test_cors_restricts_methods(self, client):
        r = client.options(
            "/api/health",
            headers={
                "Origin": "https://retina.fm",
                "Access-Control-Request-Method": "TRACE",
            },
        )
        allow_methods = r.headers.get("access-control-allow-methods", "")
        assert "TRACE" not in allow_methods
        assert "PATCH" not in allow_methods


# ── Receiver / aircraft JSON ─────────────────────────────────────────────────


class TestRadarData:
    def test_receiver_json(self, client):
        r = client.get("/api/radar/data/receiver.json")
        assert r.status_code == 200
        data = r.json()
        assert "lat" in data and "lon" in data

    def test_aircraft_json(self, client):
        r = client.get("/api/radar/data/aircraft.json")
        assert r.status_code == 200


# ── WebSocket auth ────────────────────────────────────────────────────────────


class TestWebSocketAuth:
    def test_ws_open_when_no_token_configured(self, client):
        """When WS_AUTH_TOKEN is empty, any client can connect."""
        # WS_AUTH_TOKEN defaults to "" — should accept
        with client.websocket_connect("/ws/aircraft"):
            # Connection succeeded — close immediately
            pass

    def test_ws_rejected_with_bad_token(self, client, monkeypatch):
        """When WS_AUTH_TOKEN is set, invalid tokens get rejected."""
        import routes.streaming as streaming_mod

        monkeypatch.setattr(streaming_mod, "_WS_AUTH_TOKEN", "secret-token-123")
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/aircraft?token=wrong") as ws:
                ws.receive_text()

    def test_ws_accepted_with_valid_token(self, client, monkeypatch):
        """When WS_AUTH_TOKEN is set, valid tokens get accepted."""
        import routes.streaming as streaming_mod

        monkeypatch.setattr(streaming_mod, "_WS_AUTH_TOKEN", "secret-token-123")
        with client.websocket_connect("/ws/aircraft?token=secret-token-123"):
            pass


# ── Tower usage statistics ───────────────────────────────────────────────────


class TestTowerStats:
    @pytest.fixture(autouse=True)
    def stats_file(self, monkeypatch, tmp_path):
        # Each test gets its own file: the shared one in the source tree was
        # removed by one xdist worker while another was still reading it.
        from routes import stats

        monkeypatch.setattr(stats, "_STATS_PATH", str(tmp_path / "tower_stats.json"))

    _HEADERS = {"X-API-Key": "test-key-abc123"}

    def test_post_selection(self, client):
        r = client.post(
            "/api/stats/tower-selection",
            json={
                "node_id": "test-node-1",
                "tower_callsign": "ABC7",
                "tower_frequency_mhz": 177.5,
                "tower_lat": -33.8,
                "tower_lon": 151.2,
                "node_lat": -33.9,
                "node_lon": 151.1,
                "source": "au",
            },
            headers=self._HEADERS,
        )
        assert r.status_code == 200
        assert r.json()["status"] == "recorded"

    def test_missing_fields_returns_400(self, client):
        r = client.post("/api/stats/tower-selection", json={"node_id": "x"}, headers=self._HEADERS)
        assert r.status_code == 400

    def test_get_summary(self, client):
        # Record two selections first
        for nid in ("test-s-1", "test-s-2"):
            client.post(
                "/api/stats/tower-selection",
                json={
                    "node_id": nid,
                    "tower_callsign": "ABC7",
                    "tower_frequency_mhz": 177.5,
                    "tower_lat": -33.8,
                    "tower_lon": 151.2,
                    "node_lat": -34.0,
                    "node_lon": 151.0,
                    "source": "au",
                },
                headers=self._HEADERS,
            )
        r = client.get("/api/stats/summary")
        assert r.status_code == 200
        s = r.json()
        assert "total_selections" in s
        assert "unique_towers" in s
        assert isinstance(s.get("tower_usage"), list)
        assert s["total_selections"] >= 2


# ── Archive API ──────────────────────────────────────────────────────────────


class TestArchiveAPI:
    def test_archive_list(self, client):
        r = client.get("/api/data/archive")
        assert r.status_code == 200
        body = r.json()
        assert "files" in body
        assert "count" in body

    def test_missing_archive_file_returns_404(self, client):
        r = client.get("/api/data/archive/nonexistent/path.json")
        assert r.status_code == 404

    def test_existing_archive_file_returns_content(self, client, tmp_path, monkeypatch):
        import json

        import services.storage as _storage

        # A synthetic node publishes under its own id, so its key on disk is
        # also the one the route answers to.
        archive_dir = tmp_path / "archive"
        node_dir = archive_dir / "2025" / "06" / "21" / "test-node-A"
        node_dir.mkdir(parents=True)
        payload = {"aircraft": [], "now": 1234567890}
        (node_dir / "detections_120000.json").write_text(json.dumps(payload))
        monkeypatch.setattr(_storage, "_LOCAL_ARCHIVE_DIR", str(archive_dir))

        r = client.get("/api/data/archive/2025/06/21/test-node-A/detections_120000.json")
        assert r.status_code == 200
        assert r.json()["now"] == 1234567890


# ── A keyed caller ───────────────────────────────────────────────────────────


def test_a_key_is_served_the_real_nodes_and_their_aircraft_alone(client):
    """Internal access (the suite's anonymous administrator) sees the synthetic
    node beside the real ones; a key does not, and the counts are its own."""
    for node_id, synthetic, status in (
        ("test-real-1", False, "active"),
        ("test-real-2", False, "disconnected"),
        ("synth-node-1", True, "active"),
    ):
        state.connected_nodes[node_id] = {"is_synthetic": synthetic, "status": status}
    # The app's own refresh, which also runs in the background under this client
    # and would replace a listing written by hand before it is read.
    _refresh_analytics_and_nodes()
    _flush_once(
        {"aircraft": [{"hex": "REAL01", "node_id": "test-real-1"}, {"hex": "SYNTH01", "node_id": "synth-node-1"}]}
    )
    key = asyncio.run(entitled_key_headers("analyst@example.com"))

    listing = client.get("/api/radar/nodes").json()
    assert (listing["connected"], listing["total"], listing["synthetic"]) == (2, 3, 1)
    real = {node_id: listing["nodes"][node_id] for node_id in ("test-real-1", "test-real-2")}
    keyed = client.get("/api/radar/nodes", headers=key).json()
    assert keyed == {"nodes": real, "connected": 1, "total": 2, "synthetic": 0}
    feed = "/api/radar/data/aircraft.json"
    assert [ac["hex"] for ac in client.get(feed).json()["aircraft"]] == ["REAL01", "SYNTH01"]
    assert [ac["hex"] for ac in client.get(feed, headers=key).json()["aircraft"]] == ["REAL01"]
