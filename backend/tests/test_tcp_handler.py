"""Tests for the TCP handler and RETINA node protocol.

Covers: HELLO/CONFIG handshake, node registration in state, disconnection
cleanup, malformed messages, _enqueue_detection, _apply_synthetic_adsb.
"""

import asyncio
import json
import time

import pytest

from core import state
from services.node_config import position_status
from services.tcp_handler import (
    _apply_synthetic_adsb,
    _enqueue_detection,
    handle_tcp_client,
    is_synthetic_node,
)

# ── Helpers ───────────────────────────────────────────────────────────────────


def _msg(d: dict) -> bytes:
    """Encode a dict as a newline-terminated JSON message."""
    return json.dumps(d).encode("utf-8") + b"\n"


def _make_hello(node_id: str = "test-node-1", is_synthetic: bool = False) -> bytes:
    return _msg(
        {
            "type": "HELLO",
            "node_id": node_id,
            "version": "1.0",
            "is_synthetic": is_synthetic,
        }
    )


def _make_config(node_id: str = "test-node-1", is_synthetic: bool = False, config: dict | None = None) -> bytes:
    return _msg(
        {
            "type": "CONFIG",
            "node_id": node_id,
            "config_hash": "abc123",
            "is_synthetic": is_synthetic,
            "config": config
            or {
                "node_id": node_id,
                "rx_lat": 33.9,
                "rx_lon": -84.6,
                "rx_alt_ft": 950,
                "tx_lat": 33.76,
                "tx_lon": -84.33,
                "tx_alt_ft": 1600,
                "frequency_mhz": 195,
                "beam_width_deg": 41,
                "max_range_km": 50,
            },
            "capabilities": {"adsb_report": True},
        }
    )


class MockStreamReader:
    """Simulates asyncio.StreamReader with queued data chunks."""

    def __init__(self, chunks: list[bytes]):
        self._chunks = list(chunks)
        self._idx = 0

    async def read(self, n: int) -> bytes:
        if self._idx >= len(self._chunks):
            return b""
        data = self._chunks[self._idx]
        self._idx += 1
        return data


class MockStreamWriter:
    """Simulates asyncio.StreamWriter, capturing written data."""

    def __init__(self):
        self.written: list[bytes] = []
        self._closed = False

    def get_extra_info(self, key, default=None):
        if key == "peername":
            return ("127.0.0.1", 12345)
        return default

    def write(self, data: bytes):
        self.written.append(data)

    async def drain(self):
        pass

    def close(self):
        self._closed = True

    def get_messages(self) -> list[dict]:
        """Parse all written messages as JSON."""
        msgs = []
        for chunk in self.written:
            for line in chunk.split(b"\n"):
                line = line.strip()
                if line:
                    msgs.append(json.loads(line))
        return msgs


# ── Tests ─────────────────────────────────────────────────────────────────────


class TestIsSyntheticNode:
    def test_synthetic_prefix(self):
        assert is_synthetic_node("synth-atl-001") is True

    def test_e2e_prefix(self):
        assert is_synthetic_node("e2e-bulk-a-abc123") is True

    def test_test_prefix(self):
        assert is_synthetic_node("test-node-001") is True

    def test_realnode_prefix(self):
        assert is_synthetic_node("realnode-mommpy5s") is True

    def test_non_synthetic(self):
        assert is_synthetic_node("default-node") is False

    def test_a_hardware_node_id(self):
        assert is_synthetic_node("example-node-a") is False

    def test_empty(self):
        assert is_synthetic_node("") is False


class TestHandshake:
    def test_hello_config_registers_node(self):
        """HELLO + CONFIG → node appears in state.connected_nodes."""
        reader = MockStreamReader(
            [
                _make_hello("test-node-1"),
                _make_config("test-node-1"),
                b"",  # EOF
            ]
        )
        writer = MockStreamWriter()

        asyncio.run(handle_tcp_client(reader, writer))

        assert "test-node-1" in state.connected_nodes
        node = state.connected_nodes["test-node-1"]
        assert node["config_hash"] == "abc123"
        assert node["status"] == "disconnected"  # set in finally block after EOF

    def test_the_stored_config_is_canonical(self):
        """_validate_node_config accepts the legacy flat spelling, so a node
        sending it is placed and must read as placed everywhere downstream —
        the archive included, which is a permanent record. The handler stores
        the canonical form: folded and coerced, with the declared altitude left
        alone for geometry to resolve at its own boundary."""
        reader = MockStreamReader(
            [
                _make_hello("test-node-1"),
                _make_config(
                    "test-node-1",
                    config={"node_id": "test-node-1", "lat": "33.9", "lon": "-84.6", "tx_lat": 0.0, "tx_lon": 0.0},
                ),
                b"",
            ]
        )
        writer = MockStreamWriter()

        asyncio.run(handle_tcp_client(reader, writer))

        config = state.connected_nodes["test-node-1"]["config"]
        assert (config["rx_lat"], config["rx_lon"]) == (33.9, -84.6)
        assert "lat" not in config and "lon" not in config
        assert config["tx_lat"] is None and config["tx_lon"] is None
        assert config["rx_alt_ft"] is None and config["tx_alt_ft"] is None
        assert position_status(config) == "missing_tx"

    def test_a_desktop_id_is_refused(self):
        """A desktop speaks only the v1 API, with its own token."""
        for first in (_make_hello("dsk1a2b3c4d"), _make_config("dsk1a2b3c4d")):
            writer = MockStreamWriter()

            asyncio.run(handle_tcp_client(MockStreamReader([first]), writer))

            assert [m["type"] for m in writer.get_messages()] == ["AUTH_FAIL"]
            assert "dsk1a2b3c4d" not in state.connected_nodes

    def test_config_ack_sent(self):
        """Server replies with CONFIG_ACK after receiving CONFIG."""
        reader = MockStreamReader(
            [
                _make_hello("test-node-2"),
                _make_config("test-node-2"),
                b"",
            ]
        )
        writer = MockStreamWriter()

        asyncio.run(handle_tcp_client(reader, writer))

        msgs = writer.get_messages()
        ack = [m for m in msgs if m.get("type") == "CONFIG_ACK"]
        assert len(ack) == 1
        assert ack[0]["config_hash"] == "abc123"

    def test_disconnection_marks_status(self):
        """After disconnect, node status is set to 'disconnected'."""
        reader = MockStreamReader(
            [
                _make_hello("test-node-1"),
                _make_config("test-node-1"),
                b"",  # EOF triggers disconnect
            ]
        )
        writer = MockStreamWriter()

        asyncio.run(handle_tcp_client(reader, writer))

        assert state.connected_nodes["test-node-1"]["status"] == "disconnected"

    def test_malformed_json_skipped(self):
        """Malformed JSON lines are skipped without crashing."""
        reader = MockStreamReader(
            [
                _make_hello("test-node-1"),
                b"not valid json\n",
                _make_config("test-node-1"),
                b"",
            ]
        )
        writer = MockStreamWriter()

        asyncio.run(handle_tcp_client(reader, writer))

        # Node still registered despite malformed line
        assert "test-node-1" in state.connected_nodes

    def test_synthetic_node_flag(self):
        """Synthetic nodes are correctly flagged."""
        reader = MockStreamReader(
            [
                _make_hello("synth-test-1", is_synthetic=True),
                _make_config("synth-test-1", is_synthetic=True),
                b"",
            ]
        )
        writer = MockStreamWriter()

        asyncio.run(handle_tcp_client(reader, writer))


class TestConfigReplacementEvictsCachedPipeline:
    """86cb7jd84: the CONFIG handshake also fires on every reconnect, so a node
    that reconnects with different antenna geometry must not leave its
    already-built PassiveRadarPipeline pinned to whatever geometry it was
    first built with.
    """

    @pytest.fixture(autouse=True)
    def _cleanup_state(self):
        yield
        state.node_pipelines.pop("test-geom-tcp", None)

    def _make_config_with_geometry(
        self, node_id: str, *, beam_azimuth_deg: float, beam_width_deg: float, max_range_km: float, config_hash: str
    ) -> bytes:
        return _msg(
            {
                "type": "CONFIG",
                "node_id": node_id,
                "config_hash": config_hash,
                "is_synthetic": False,
                "config": {
                    "node_id": node_id,
                    "rx_lat": 33.9,
                    "rx_lon": -84.6,
                    "rx_alt_ft": 950,
                    "tx_lat": 33.76,
                    "tx_lon": -84.33,
                    "tx_alt_ft": 1600,
                    "beam_azimuth_deg": beam_azimuth_deg,
                    "beam_width_deg": beam_width_deg,
                    "max_range_km": max_range_km,
                },
                "capabilities": {"adsb_report": True},
            }
        )

    def test_a_reconnect_config_rebuilds_the_pipeline_with_the_new_geometry(self):
        from pipeline.passive_radar import DEFAULT_NODE_CONFIG, PassiveRadarPipeline
        from services.frame_processor import get_or_create_node_pipeline

        node_id = "test-geom-tcp"
        reader = MockStreamReader(
            [
                _make_hello(node_id),
                self._make_config_with_geometry(
                    node_id, beam_azimuth_deg=90.0, beam_width_deg=60.0, max_range_km=80.0, config_hash="geo-a"
                ),
                b"",
            ]
        )
        asyncio.run(handle_tcp_client(reader, MockStreamWriter()))

        default = PassiveRadarPipeline(DEFAULT_NODE_CONFIG)
        # Stand in for "a frame already arrived for this node": the factory
        # builds and caches a pipeline from whatever config is active now.
        old_pipeline = get_or_create_node_pipeline(node_id, default)
        assert old_pipeline.config["beam_azimuth_deg"] == pytest.approx(90.0)

        # Reconnect with different antenna geometry — a real node re-sends
        # CONFIG on every reconnect, not only on its first connection.
        reader2 = MockStreamReader(
            [
                _make_hello(node_id),
                self._make_config_with_geometry(
                    node_id, beam_azimuth_deg=270.0, beam_width_deg=15.0, max_range_km=120.0, config_hash="geo-b"
                ),
                b"",
            ]
        )
        asyncio.run(handle_tcp_client(reader2, MockStreamWriter()))

        # The next frame's pipeline must be built from the new config, not the
        # one cached above — no process restart, no disconnect TTL wait.
        new_pipeline = get_or_create_node_pipeline(node_id, default)
        assert new_pipeline.config["beam_azimuth_deg"] == pytest.approx(270.0)
        assert new_pipeline.config["beam_width_deg"] == pytest.approx(15.0)
        assert new_pipeline.config["max_range_km"] == pytest.approx(120.0)


class TestEnqueueDetection:
    @pytest.fixture(autouse=True)
    def _drain_queue(self):
        """Drain any leftover frames from the queue before/after tests."""
        while not state.frame_queue.empty():
            try:
                state.frame_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        yield
        while not state.frame_queue.empty():
            try:
                state.frame_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    def test_enqueue_valid_detection(self):
        msg = {
            "type": "DETECTION",
            "data": {
                "timestamp": int(time.time() * 1000),
                "delay": [50.0],
                "doppler": [10.0],
                "snr": [20.0],
            },
        }
        # Reset rate limiter for this node
        from services.tcp_handler import _per_node_last_enqueue

        _per_node_last_enqueue.pop("test-enq", None)

        _enqueue_detection(msg, "test-enq")
        assert not state.frame_queue.empty()

    def test_enqueue_no_timestamp_skipped(self):
        msg = {"type": "DETECTION", "data": {"delay": [1.0]}}
        _enqueue_detection(msg, "test-skip")
        assert state.frame_queue.empty()


class TestApplySyntheticAdsb:
    @pytest.fixture(autouse=True)
    def _cleanup_adsb(self):
        yield
        for key in list(state.adsb_aircraft.keys()):
            if key.startswith("test"):
                del state.adsb_aircraft[key]

    def test_stores_adsb_positions(self):
        msg = {
            "data": {
                "timestamp": 1000,
                "adsb": [
                    {"hex": "test001", "lat": 33.9, "lon": -84.6, "alt_baro": 35000, "gs": 250, "track": 90},
                    {"hex": "test002", "lat": 34.0, "lon": -84.5, "alt_baro": 30000, "gs": 200, "track": 180},
                ],
            },
        }
        _apply_synthetic_adsb(msg, "synth-test")
        assert "test001" in state.adsb_aircraft
        assert "test002" in state.adsb_aircraft
        assert state.adsb_aircraft["test001"]["lat"] == 33.9

    def test_skips_invalid_entries(self):
        msg = {
            "data": {
                "timestamp": 1000,
                "adsb": [
                    {"hex": "", "lat": 33.9, "lon": -84.6},  # empty hex
                    {"hex": "testbad", "lat": 0, "lon": 0},  # zero coords
                    "not a dict",  # wrong type
                ],
            },
        }
        _apply_synthetic_adsb(msg, "synth-test")
        assert "testbad" not in state.adsb_aircraft

    def test_no_adsb_field_is_noop(self):
        msg = {"data": {"timestamp": 1000}}
        _apply_synthetic_adsb(msg, "synth-test")
        # No crash, nothing added
