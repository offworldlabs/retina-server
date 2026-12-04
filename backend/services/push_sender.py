"""Owner notifications through Expo's push API, and what became of them.

deliver() fans each PushNote out to its account's live devices, at most 100
messages a request, keeps a ticket for every message Expo accepts, and says of
each note whether one was taken, and if not whether to try again
(core/push.py, Delivery).
check_receipts() asks Expo, once a ticket is old enough, whether the message
reached Apple or Google. DeviceNotRegistered, in a ticket or a receipt, is the
one answer that deletes a token: Expo means by it that the device is gone, and
every other error is about the message or our credentials, not the device.

A request is tried again, with exponential backoff and Retry-After honoured
when it asks for longer, only when it surely never reached Expo or Expo asked
for it again: a connect error or timeout, a pool timeout, a rate limit (429) or
a server error (5xx). Anything after the request may have reached Expo (a read
or write timeout, a connection dropped mid-request, an answer that cannot be
read) ends it at once, as its messages may be on their way to the phones, and
a second request could notify twice. Any other answer is final for that
request. Neither function raises for a failed request: the caller is a
background loop, and a missed push is not worth stopping it for. Nor does
deliver() raise once Expo has taken a message, which its caller would read as
nothing sent.

Nothing happens while PUSH_NOTIFICATIONS_ENABLED is off: no read, no client,
no request. The access token goes in the Authorization header and nowhere else,
a push token reaches the log only in its short form, and no request or response
body is logged.
"""

import asyncio
import logging
import random
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import String, delete, insert, literal, select
from sqlalchemy.exc import SQLAlchemyError

from core.push import Delivery, PushTicket, PushToken
from core.timestamps import UTCDateTime
from core.users import UserSession, async_session_maker
from services import push_config
from services.push_config import PushNote

logger = logging.getLogger(__name__)

# Expo's limits: messages in one send, ids in one receipts request.
_MESSAGES_PER_REQUEST = 100
_IDS_PER_REQUEST = 1000

# Four attempts, waiting about 1, 2 and 4 seconds between them: Expo asks for
# exponential backoff, and a push that is a minute late is still worth having.
_MAX_ATTEMPTS = 4
_BACKOFF_BASE_S = 1.0
# Past this a Retry-After is not waited out in full: the backoff loop runs
# inside the watcher's cycle.
_MAX_RETRY_AFTER_S = 30.0
_TIMEOUT_S = 10.0

# Expo clears a receipt 24 hours after the send, so a ticket older than that
# can never be answered.
_RECEIPT_LIFETIME = timedelta(hours=24)

_DEVICE_NOT_REGISTERED = "DeviceNotRegistered"

# Of a note's messages, the best outcome is the note's: one that may have
# reached a phone keeps the note from being sent again.
_PRECEDENCE = (Delivery.FINAL, Delivery.RETRY, Delivery.UNKNOWN, Delivery.ACCEPTED)
# Failures that leave the request surely unsent.
_UNSENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
_RATE_EXCEEDED = "MessageRateExceeded"

# Overridden by tests with an httpx.MockTransport. None means httpx's default.
_transport: httpx.AsyncBaseTransport | None = None
# Looked up at each call, so a test can record the waits instead of sitting them out.
_sleep = asyncio.sleep


async def deliver(notes: Sequence[PushNote], *, now: datetime | None = None) -> list[Delivery]:
    """Send every note to its account's live devices, and say what became of
    each, in the order given: ACCEPTED once Expo has taken any one of its
    messages, UNKNOWN when one may have been taken, RETRY when none was and
    none surely reached Expo, for a reason that may clear, FINAL otherwise.

    A device is live while the session that registered it has not expired,
    whether or not the expired row has been pruned yet. A note whose account
    has none is FINAL, as is every note while push notifications are off.
    """
    outcomes = [Delivery.FINAL] * len(notes)
    if not push_config.enabled() or not notes:
        return outcomes
    now = datetime.now(UTC) if now is None else now
    outbox = await _messages(notes, now)
    if not outbox:
        return outcomes
    accepted = 0
    async with httpx.AsyncClient(timeout=_TIMEOUT_S, transport=_transport) as client:
        for start in range(0, len(outbox), _MESSAGES_PER_REQUEST):
            batch = outbox[start : start + _MESSAGES_PER_REQUEST]
            answer = await _post(client, push_config.push_url(), [message for _, _, message in batch], "send")
            if isinstance(answer, Delivery):
                taken = [answer] * len(batch)
            else:
                tickets = _ticket_list(answer)
                if tickets is None:
                    logger.warning("Expo answered a send of %d messages without tickets", len(batch))
                    tickets = []
                elif len(tickets) != len(batch):
                    logger.warning("Expo answered %d messages with %d tickets", len(batch), len(tickets))
                taken = await _settle_tickets([(token, ticket) for (_, token, _), ticket in zip(batch, tickets)], now)
                accepted += taken.count(Delivery.ACCEPTED)
                # A message without a ticket may have gone out.
                taken += [Delivery.UNKNOWN] * (len(batch) - len(taken))
            for (index, _, _), outcome in zip(batch, taken):
                outcomes[index] = max(outcomes[index], outcome, key=_PRECEDENCE.index)
    logger.info("Sent %d push messages, %d accepted", len(outbox), accepted)
    return outcomes


async def check_receipts(*, now: datetime | None = None) -> None:
    """Read the receipts of tickets old enough to have one, and forget each
    ticket answered. A ticket Expo has no receipt for yet stays, until it is
    too old to get one.
    """
    if not push_config.enabled():
        return
    now = datetime.now(UTC) if now is None else now
    due_by = now - timedelta(seconds=push_config.receipt_delay_s())
    async with async_session_maker() as db:
        async with db.begin():
            await db.execute(delete(PushTicket).where(PushTicket.created_at <= now - _RECEIPT_LIFETIME))
            due = await db.execute(
                select(PushTicket.id, PushTicket.token)
                .where(PushTicket.created_at <= due_by)
                .order_by(PushTicket.created_at, PushTicket.id)
            )
            token_of = {ticket_id: token for ticket_id, token in due}
    if not token_of:
        return
    ids = list(token_of)
    async with httpx.AsyncClient(timeout=_TIMEOUT_S, transport=_transport) as client:
        for start in range(0, len(ids), _IDS_PER_REQUEST):
            batch = ids[start : start + _IDS_PER_REQUEST]
            response = await _post(client, push_config.receipts_url(), {"ids": batch}, "receipts")
            if isinstance(response, Delivery):
                continue
            receipts = _receipt_map(response)
            if receipts is None:
                logger.warning("Expo answered %d receipt ids without receipts", len(batch))
                continue
            answered = [ticket_id for ticket_id in batch if ticket_id in receipts]
            gone: set[str] = set()
            for ticket_id in answered:
                receipt = receipts[ticket_id]
                if not isinstance(receipt, dict) or receipt.get("status") != "error":
                    continue
                error = _error_name(receipt)
                if error == _DEVICE_NOT_REGISTERED:
                    gone.add(token_of[ticket_id])
                else:
                    logger.warning("Push to %s failed at Apple or Google: %s", _short(token_of[ticket_id]), error)
            async with async_session_maker() as db:
                async with db.begin():
                    # The token's other tickets go with it, by the cascade.
                    if gone:
                        await db.execute(delete(PushToken).where(PushToken.token.in_(gone)))
                    if answered:
                        await db.execute(delete(PushTicket).where(PushTicket.id.in_(answered)))
            _log_gone(gone)


async def _messages(notes: Sequence[PushNote], now: datetime) -> list[tuple[int, str, dict[str, Any]]]:
    """One message per note and live device, notes in order and each account's
    devices sorted, each with its note's index and the token it goes to."""
    async with async_session_maker() as db:
        rows = await db.execute(
            select(PushToken.user_id, PushToken.token)
            .join(UserSession, UserSession.id == PushToken.session_id)
            .where(PushToken.user_id.in_({note.user_id for note in notes}), UserSession.expires_at > now)
            .order_by(PushToken.token)
        )
        devices: dict[str, list[str]] = {}
        for user_id, token in rows:
            devices.setdefault(user_id, []).append(token)
    return [
        (
            index,
            token,
            {
                "to": token,
                "title": note.title,
                "body": note.body,
                "data": note.data,
                "sound": "default",
                "channelId": note.channel_id,
                "priority": "high",
                # Expo's ttl: "the number of seconds for which the message may be kept around for
                # redelivery if it hasn't been delivered yet"; left out, each provider keeps it 4 weeks
                # (https://docs.expo.dev/push-notifications/sending-notifications/).
                **({} if note.ttl is None else {"ttl": note.ttl}),
            },
        )
        for index, note in enumerate(notes)
        for token in devices.get(note.user_id, [])
    ]


async def _settle_tickets(pairs: list[tuple[str, Any]], now: datetime) -> list[Delivery]:
    """Keep a ticket for each accepted message and delete each token Expo no
    longer knows. Returns, per message, ACCEPTED for an ok ticket, RETRY for
    MessageRateExceeded, which Expo asks to have again later, FINAL for any
    other error, and UNKNOWN for a ticket that cannot be read."""
    taken: list[Delivery] = []
    keep: list[tuple[str, str]] = []
    gone: set[str] = set()
    for token, ticket in pairs:
        status = ticket.get("status") if isinstance(ticket, dict) else None
        if status == "ok":
            taken.append(Delivery.ACCEPTED)
            ticket_id = ticket.get("id")
            if isinstance(ticket_id, str) and ticket_id:
                keep.append((ticket_id, token))
            else:
                logger.warning("Expo accepted a push to %s without a receipt id", _short(token))
        elif status == "error":
            error = _error_name(ticket)
            taken.append(Delivery.RETRY if error == _RATE_EXCEEDED else Delivery.FINAL)
            if error == _DEVICE_NOT_REGISTERED:
                gone.add(token)
            else:
                logger.warning("Expo refused a push to %s: %s", _short(token), error)
        else:
            taken.append(Delivery.UNKNOWN)
            logger.warning("Expo answered a push to %s with an unreadable ticket", _short(token))
    if keep or gone:
        try:
            async with async_session_maker() as db:
                async with db.begin():
                    if gone:
                        await db.execute(delete(PushToken).where(PushToken.token.in_(gone)))
                    for ticket_id, token in keep:
                        await db.execute(_insert_ticket(ticket_id, token, now))
        except SQLAlchemyError as exc:
            # What Expo took is taken whatever this write does. Only the kind
            # of failure is logged: the statements' parameters are push tokens.
            logger.warning("Could not record %d push tickets (%s)", len(keep), type(exc).__name__)
            return taken
    _log_gone(gone)
    return taken


def _insert_ticket(ticket_id: str, token: str, now: datetime):
    """A ticket row, written only while its token exists and its id is new.

    One statement, so a token deleted since the send (its session ended, or an
    earlier ticket said DeviceNotRegistered) costs that ticket alone instead of
    failing the whole batch on the foreign key.
    """
    token_exists = select(PushToken.token).where(PushToken.token == token).exists()
    id_taken = select(PushTicket.id).where(PushTicket.id == ticket_id).exists()
    row = select(literal(ticket_id, String()), literal(token, String()), literal(now, UTCDateTime())).where(
        token_exists, ~id_taken
    )
    return insert(PushTicket).from_select(["id", "token", "created_at"], row)


async def _post(client: httpx.AsyncClient, url: str, payload: object, what: str) -> httpx.Response | Delivery:
    """POST `payload` as JSON, retrying what surely did not reach Expo or what
    Expo asked to have again. The 2xx response or, once the request has failed
    for good, what that leaves its messages: RETRY when every try failed so,
    UNKNOWN when one may have reached Expo and its answer was lost or cannot
    be read, FINAL when Expo refused it."""
    headers = {"accept": "application/json", "content-type": "application/json"}
    access_token = push_config.access_token()
    if access_token:
        headers["authorization"] = f"Bearer {access_token}"
    failure = ""
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        retry_after = None
        try:
            response = await client.post(url, json=payload, headers=headers)
        except _UNSENT as exc:
            failure = type(exc).__name__
        except httpx.RequestError as exc:
            # Sent, or partly sent, and no answer to read: Expo may have acted
            # on it, so sending again could notify twice.
            logger.warning(
                "Expo %s request may have gone through, with no answer (%s); dropped", what, type(exc).__name__
            )
            return Delivery.UNKNOWN
        else:
            if response.is_success:
                return response
            failure = f"HTTP {response.status_code} {_error_code(response)}"
            if response.status_code != 429 and response.status_code < 500:
                logger.warning("Expo refused the %s request: %s; dropped", what, failure)
                return Delivery.FINAL
            retry_after = response.headers.get("retry-after")
        if attempt < _MAX_ATTEMPTS:
            await _sleep(_retry_delay_s(attempt, retry_after))
    logger.warning("Expo %s request failed %d times, last with %s; dropped", what, _MAX_ATTEMPTS, failure)
    return Delivery.RETRY


def _retry_delay_s(attempt: int, retry_after: str | None) -> float:
    """Seconds to wait after failed attempt `attempt` (1-indexed): a jittered
    exponential backoff, or Expo's Retry-After in seconds when that is longer,
    up to _MAX_RETRY_AFTER_S."""
    window = _BACKOFF_BASE_S * 2 ** (attempt - 1)
    delay = random.uniform(window / 2, window)
    try:
        asked = float(retry_after or "")
    except ValueError:
        return delay
    return max(delay, min(asked, _MAX_RETRY_AFTER_S)) if asked > 0 else delay


def _error_code(response: httpx.Response) -> str:
    """Expo's code for a refused request (`errors[0].code`), or "-" without one."""
    try:
        return str(response.json()["errors"][0]["code"])
    except (ValueError, LookupError, TypeError):
        return "-"


def _error_name(item: dict) -> str:
    """The `details.error` of a ticket or receipt. Never its `message`, which
    quotes the whole push token."""
    details = item.get("details")
    error = details.get("error") if isinstance(details, dict) else None
    return error if isinstance(error, str) else "unknown"


def _ticket_list(response: httpx.Response) -> list | None:
    """A send's tickets, in the order of its messages, or None when unreadable."""
    try:
        data = response.json()["data"]
    except (ValueError, LookupError, TypeError):
        return None
    # Expo answers a lone message with a lone ticket.
    if isinstance(data, dict):
        return [data]
    return data if isinstance(data, list) else None


def _receipt_map(response: httpx.Response) -> dict | None:
    """Receipts by ticket id, or None when unreadable. Ids without a receipt are absent."""
    try:
        data = response.json()["data"]
    except (ValueError, LookupError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _log_gone(tokens: set[str]) -> None:
    for token in sorted(tokens):
        logger.info("Push token %s is no longer registered: deleted", _short(token))


def _short(token: str) -> str:
    """A push token as the log shows it: Expo's prefix and the first 6 characters
    of the value, e.g. `ExponentPushToken[abcdef…`."""
    prefix, bracket, inner = token.partition("[")
    if not bracket:
        return f"{token[:6]}…"
    return f"{prefix}[{inner.removesuffix(']')[:6]}…"
