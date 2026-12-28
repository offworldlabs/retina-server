"""SondeHub client: the live radiosonde feed, MQTT 3.1.1 over a websocket.

SondeHub's wiki (sondehub-infra, pages API-(Beta) and MQTT-Websockets) asks for
the following, and this client keeps to it:

- "Do not regularly poll these APIs! ... We have a Websockets MQTT feed which is
  the recommended way of accessing 'live' data": one GET of /sondes/websocket
  names the feed's address, then one subscription to the `batch` topic carries
  every sonde's telemetry for as long as the connection is wanted.
- "Rather than having each client connect to SondeHub directly consider running
  a proxy/mirror of the data for your users": the caller (services/sky_balloons.py)
  keeps one connection for all app users and opens it only while they ask.
- A client id with a unique prefix: `retina-server-` and random hex.
- Per-message deflate on the websocket: the client offers it and the log line
  at each open names what the server agreed to. SondeHub's feed agreed to none
  on 2026-12-22, so the mirror reads the raw stream (about 435 KB/s near the
  12Z peak, measured 2026-12-11). paho-mqtt has no websocket compression, hence
  the small QoS 0 MQTT subscriber below, on `websockets`, which offers it.

The data is CC BY-SA 2.0; the caller serves the attribution. Logs carry the
step that failed and an exception's class name: never the address, a host, a
position or an exception's text.
"""

import asyncio
import logging
import os
import secrets
from collections.abc import Callable
from typing import NoReturn
from urllib.parse import urlsplit

import httpx
import orjson
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, WebSocketException
from websockets.typing import Subprotocol

from config import constants

log = logging.getLogger(__name__)

BASE_URL = "https://api.v2.sondehub.org"
URL_ENV = "SONDEHUB_URL"
# Shutdown waits this long for a closing feed, and the websocket's closing handshake fits in it.
CLOSE_DEADLINE_S = 5.0
_LOOKUP_PATH = "/sondes/websocket"
_USER_AGENT = "retina-server/1.0 (+https://github.com/offworldlabs/retina-server)"
_TOPIC = b"batch"
# 22 bytes with the hex. MQTT 3.1.1 §3.1.3.1: a server MUST accept 1 to 23 characters of [0-9a-zA-Z]
# and MAY accept more, which the dashes rely on (SondeHub accepted a 30-byte id with dashes on 2026-12-11).
_CLIENT_ID_PREFIX = "retina-server-"
_LOOPBACK = ("127.0.0.1", "::1", "localhost")
_STEP_S = constants.SONDEHUB_FETCH_DEADLINE_S
_PING_EVERY_S = constants.SONDEHUB_MQTT_KEEPALIVE_S / 2
# What an MQTT server allows a client before dropping it, applied the other way.
_SILENT_LIMIT_S = constants.SONDEHUB_MQTT_KEEPALIVE_S * 1.5

# Packet types (the high nibble of the first byte) and the fixed packets.
_CONNACK, _PUBLISH, _SUBACK, _PINGRESP = 2, 3, 9, 13
_PINGREQ = b"\xc0\x00"
_DISCONNECT = b"\xe0\x00"


class FeedUnavailable(Exception):
    """The feed failed; the message names the step (lookup, address, websocket,
    connack, suback, protocol, silent, closed) and nothing else."""


def _fail(step: str, detail: str) -> NoReturn:
    log.warning("SondeHub feed failed at %s: %s", step, detail)
    # No chained exception either: an httpx or websockets error's text carries the URL.
    raise FeedUnavailable(step) from None


# The pooled client and the lookup URL it fetches, read from SONDEHUB_URL when the client was built.
_pooled: tuple[httpx.AsyncClient, str] | None = None


def _base_url_from_env() -> str:
    """SONDEHUB_URL, less a trailing slash, when it is a usable http(s) URL with no query
    or fragment, else the default.

    A bad value is named but never quoted: a URL may carry credentials.
    """
    raw = os.environ.get(URL_ENV, "").strip()
    if not raw:
        return BASE_URL
    try:
        url = httpx.URL(raw)
    except httpx.InvalidURL:
        url = None
    # The path is appended to the value as text, so a "?" or "#" in it would move it into the query.
    if url is None or url.scheme not in ("http", "https") or not url.host or "?" in raw or "#" in raw:
        log.warning("%s is not a usable http(s) URL, using the default", URL_ENV)
        return BASE_URL
    return raw.rstrip("/")


def _new_client() -> httpx.AsyncClient:
    """The one place a client is built; a test returns one on httpx.MockTransport from here."""
    return httpx.AsyncClient(timeout=_STEP_S, follow_redirects=False)


def _client_for_use() -> tuple[httpx.AsyncClient, str]:
    global _pooled
    if _pooled is None:
        _pooled = (_new_client(), _base_url_from_env() + _LOOKUP_PATH)
    return _pooled


def _feed_address(body: bytes) -> str | None:
    """The websocket URL a lookup answered: plain text or a JSON string, `wss://` with a host,
    or `ws://` to a loopback host only (a local stand-in for the feed)."""
    text = body.decode("utf-8", errors="replace").strip()
    if text.startswith('"'):
        try:
            text = orjson.loads(text)
        except orjson.JSONDecodeError:
            return None
        if not isinstance(text, str):
            return None
    try:
        parts = urlsplit(text)
        host = parts.hostname
    except ValueError:
        return None
    if host and (parts.scheme == "wss" or (parts.scheme == "ws" and host in _LOOPBACK)):
        return text
    return None


async def _lookup() -> str:
    client, url = _client_for_use()
    try:
        async with asyncio.timeout(_STEP_S):
            response = await client.get(
                url, headers={"User-Agent": _USER_AGENT}, follow_redirects=False, timeout=_STEP_S
            )
    except (TimeoutError, httpx.HTTPError, OSError) as exc:
        # The class name alone: httpx puts the URL in the message.
        _fail("lookup", type(exc).__name__)
    if response.status_code != 200:
        _fail("lookup", f"status {response.status_code}")
    address = _feed_address(response.content[:2048])
    if address is None:
        _fail("address", "not a websocket URL")
    return address


def _remaining_length(buffer: bytearray) -> tuple[int, int] | None:
    """The remaining length of the packet at the start of `buffer` and the size of its
    fixed header, or None while the header is incomplete."""
    length = 0
    for i in range(1, 5):
        if i >= len(buffer):
            return None
        byte = buffer[i]
        length |= (byte & 0x7F) << (7 * (i - 1))
        if not byte & 0x80:
            return length, i + 1
    _fail("protocol", "remaining length over 4 bytes")


class _Feed:
    """One MQTT session on an open websocket. Websocket messages are a byte stream:
    a message may hold part of a packet or several packets."""

    def __init__(self, ws: ClientConnection) -> None:
        self._ws = ws
        self._buffer = bytearray()
        self._loop = asyncio.get_running_loop()
        self.heard_at = self._loop.time()
        self.batches = 0
        self.unreadable = 0

    def _take(self) -> tuple[int, bytes] | None:
        header = _remaining_length(self._buffer)
        if header is None:
            return None
        length, start = header
        if length > constants.SONDEHUB_MAX_MESSAGE_BYTES:
            _fail("protocol", "packet over the size limit")
        if len(self._buffer) < start + length:
            return None
        first, body = self._buffer[0], bytes(self._buffer[start : start + length])
        del self._buffer[: start + length]
        return first, body

    async def packet(self) -> tuple[int, bytes]:
        """The next whole packet: its first byte and what follows the fixed header."""
        while (packet := self._take()) is None:
            message = await self._ws.recv(decode=False)
            self.heard_at = self._loop.time()
            self._buffer += message
        return packet

    async def _expect(self, step: str, kind: int, early: list[tuple[int, bytes]] | None = None) -> bytes:
        """The body of the next packet, which must be of type `kind`. With `early`, PUBLISH packets
        before it are kept there, up to SONDEHUB_MAX_MESSAGE_BYTES of payload in all, and PINGRESP is
        skipped, all inside the one deadline."""
        held = 0
        try:
            async with asyncio.timeout(_STEP_S):
                while True:
                    first, body = await self.packet()
                    if first >> 4 == kind:
                        return body
                    if early is not None and first >> 4 == _PUBLISH:
                        held += len(body)
                        if held > constants.SONDEHUB_MAX_MESSAGE_BYTES:
                            _fail(step, "too much data before it")
                        early.append((first, body))
                    elif early is None or first >> 4 != _PINGRESP:
                        break
        except (TimeoutError, ConnectionClosed) as exc:
            _fail(step, type(exc).__name__)
        _fail(step, f"packet type {first >> 4}")

    async def handshake(self, on_batch: Callable[[list[object]], None]) -> None:
        client_id = (_CLIENT_ID_PREFIX + secrets.token_hex(4)).encode()
        keepalive = constants.SONDEHUB_MQTT_KEEPALIVE_S
        # Protocol "MQTT" level 4 (3.1.1), clean session, the keepalive, then the client id.
        variable = b"\x00\x04MQTT\x04\x02" + keepalive.to_bytes(2, "big")
        await self._ws.send(_packet(0x10, variable + len(client_id).to_bytes(2, "big") + client_id))
        connack = await self._expect("connack", _CONNACK)
        if len(connack) < 2 or connack[1] != 0:
            _fail("connack", "refused")
        # Packet id 1, topic `batch` at QoS 0. MQTT 3.1.1 §3.8.4: "The Server is permitted to start
        # sending PUBLISH packets matching the Subscription before the Server sends the SUBACK Packet."
        await self._ws.send(_packet(0x82, b"\x00\x01" + len(_TOPIC).to_bytes(2, "big") + _TOPIC + b"\x00"))
        # They are used only once the SUBACK accepts the subscription; a refusal drops them.
        early: list[tuple[int, bytes]] = []
        suback = await self._expect("suback", _SUBACK, early)
        if len(suback) < 3 or suback[2] == 0x80:
            _fail("suback", "refused")
        for first, body in early:
            self._deliver(first, body, on_batch)

    def _deliver(self, first: int, body: bytes, on_batch: Callable[[list[object]], None]) -> None:
        """Hand a PUBLISH's telemetry to `on_batch`; an unreadable payload is counted and skipped."""
        topic_end = 2 + int.from_bytes(body[:2], "big")
        payload = body[topic_end + (2 if first & 0x06 else 0) :]
        try:
            telemetry = orjson.loads(payload)
        except orjson.JSONDecodeError:
            self.unreadable += 1
            return
        if isinstance(telemetry, dict):
            batch: list[object] = [telemetry]
        elif isinstance(telemetry, list):
            batch = telemetry
        else:
            self.unreadable += 1
            return
        self.batches += 1
        on_batch(batch)

    async def run(self, on_batch: Callable[[list[object]], None], keep_going: Callable[[], bool]) -> None:
        """Read until `keep_going` says stop, asking it after every batch and at every ping."""
        next_ping = self._loop.time() + _PING_EVERY_S
        while True:
            try:
                async with asyncio.timeout_at(min(next_ping, self.heard_at + _SILENT_LIMIT_S)):
                    first, body = await self.packet()
            except TimeoutError:
                now = self._loop.time()
                if now - self.heard_at >= _SILENT_LIMIT_S:
                    _fail("silent", "nothing heard")
                if now >= next_ping:
                    if not keep_going():
                        return
                    await self._ws.send(_PINGREQ)
                    next_ping = now + _PING_EVERY_S
                continue
            if first >> 4 == _PUBLISH:
                self._deliver(first, body, on_batch)
                if not keep_going():
                    return
            # PINGRESP and anything else: nothing to do.


def _packet(first: int, body: bytes) -> bytes:
    """A packet: its first byte, the remaining length as a varint, the rest."""
    length, header = len(body), bytearray([first])
    while True:
        byte, length = length & 0x7F, length >> 7
        header.append(byte | (0x80 if length else 0))
        if not length:
            return bytes(header) + body


async def follow(on_batch: Callable[[list[object]], None], keep_going: Callable[[], bool]) -> None:
    """One connection's whole life: look the feed up, connect, subscribe to `batch`, and pass
    each batch's telemetry dicts to `on_batch` until `keep_going()` returns False. Batches sent
    before the SUBACK are passed on once it accepts the subscription.

    `keep_going` is asked after every batch past the SUBACK and at least every 30 s. Returns
    normally once it says stop, after a best-effort DISCONNECT. Any failure
    raises FeedUnavailable; a cancellation closes the websocket and propagates.
    """
    address = await _lookup()
    try:
        ws = await connect(
            address,
            subprotocols=[Subprotocol("mqtt")],
            compression="deflate",
            user_agent_header=_USER_AGENT,
            open_timeout=_STEP_S,
            # MQTT's own keepalive watches the connection.
            ping_interval=None,
            close_timeout=CLOSE_DEADLINE_S,
            max_size=constants.SONDEHUB_MAX_MESSAGE_BYTES,
        )
    except (TimeoutError, OSError, WebSocketException) as exc:
        _fail("websocket", type(exc).__name__)
    # The extensions' own names only, so the first live run shows whether deflate is on.
    extensions = ", ".join(extension.name for extension in ws.protocol.extensions)
    log.info("SondeHub feed open, websocket extensions: %s", extensions or "none")
    feed = _Feed(ws)
    opened_at = feed.heard_at
    try:
        try:
            await feed.handshake(on_batch)
            await feed.run(on_batch, keep_going)
        except ConnectionClosed as exc:
            _fail("closed", type(exc).__name__)
        try:
            async with asyncio.timeout(CLOSE_DEADLINE_S):  # a stuck socket must not hold up the close
                await ws.send(_DISCONNECT)
        except (ConnectionClosed, TimeoutError):
            pass
    finally:
        await ws.close()
        log.info(
            "SondeHub feed closed after %d s, %d batches, %d unreadable",
            asyncio.get_running_loop().time() - opened_at,
            feed.batches,
            feed.unreadable,
        )


async def aclose() -> None:
    """Close the pooled client; the next lookup builds a new one and reads SONDEHUB_URL again."""
    global _pooled
    pooled, _pooled = _pooled, None
    if pooled is not None:
        await pooled[0].aclose()
