"""One request budget for adsb-service, shared by everything in this process.

The service allows 2 requests a second per address, burst 10, and answers 429
beyond that.  The claim-candidate poller and the per-user aircraft lookups ask
from the same address, so they draw on one token bucket, and a 429 to either
closes a gate that refuses both until its Retry-After has passed.  The client
(clients/adsb_service.py) holds the shared instance, so no caller paces against
another.  The poller queues for its token; the aircraft lookups hold back a
reserve of tokens for it and never queue.
"""

import asyncio
import math
import time
from collections.abc import Awaitable, Callable

from config.constants import (
    ADSB_BUDGET_BURST,
    ADSB_BUDGET_MAX_WAIT_S,
    ADSB_BUDGET_PENALTY_MAX_S,
    ADSB_BUDGET_RATE_PER_S,
)


class RateLimited(Exception):
    """The service answered 429."""

    def __init__(self, retry_after_s: float):
        super().__init__(f"adsb-service rate limit, retry after {retry_after_s:.0f}s")
        self.retry_after_s = retry_after_s


class AdsbBudget:
    """A token bucket plus a penalty gate, for one asyncio loop."""

    def __init__(
        self,
        rate_per_s: float = ADSB_BUDGET_RATE_PER_S,
        burst: int = ADSB_BUDGET_BURST,
        max_wait_s: float = ADSB_BUDGET_MAX_WAIT_S,
        penalty_max_s: float = ADSB_BUDGET_PENALTY_MAX_S,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self._rate = rate_per_s
        self._burst = burst
        self._max_wait_s = max_wait_s
        self._penalty_max_s = penalty_max_s
        self._clock = clock
        self._sleep = sleep
        # Below zero means slots further ahead are already promised to waiters.
        self._tokens = float(burst)
        self._stamp = clock()
        self._penalty_until = 0.0

    def _check_gate(self, now: float) -> None:
        if now < self._penalty_until:
            raise RateLimited(self._penalty_until - now)

    async def acquire(self, reserve: int = 0) -> None:
        """Take a slot, waiting for it when it is at most max_wait_s away.

        With ``reserve`` above 0 the caller never waits and never takes one of
        the last ``reserve`` tokens: it is served only while taking one still
        leaves ``reserve`` in the bucket, and is refused at once otherwise, so
        the callers that queue keep the pace they would have had alone.

        Raises RateLimited, touching nothing, while a penalty holds, when the
        next slot is further away than max_wait_s, or when a reserve is not met.
        """
        now = self._clock()
        self._check_gate(now)
        # Everything up to the sleep runs without an await, so on one event loop
        # each caller takes its own successive slot: they queue in order and
        # never share a token, with no lock.
        self._tokens = min(self._burst, self._tokens + (now - self._stamp) * self._rate)
        self._stamp = now
        if reserve > 0:
            if self._tokens < 1 + reserve:
                raise RateLimited((1 + reserve - self._tokens) / self._rate)
            self._tokens -= 1
            return
        if self._tokens >= 1:
            self._tokens -= 1
            return
        wait = (1 - self._tokens) / self._rate
        if wait > self._max_wait_s:
            raise RateLimited(wait)
        self._tokens -= 1
        try:
            await self._sleep(wait)
        except asyncio.CancelledError:
            self._tokens = min(self._burst, self._tokens + 1)
            raise
        # A 429 may have come in while this caller waited.
        self._check_gate(self._clock())

    def admits(self, reserve: int = 0) -> bool:
        """Whether ``acquire(reserve=reserve)`` would take a slot at once, changing nothing.

        False while a penalty holds or when fewer than ``1 + reserve`` tokens are
        there; the refill since the last call is counted but not stored.  A
        caller with no reserve may still be served by waiting for a slot that is
        at most max_wait_s away, which this does not count.
        """
        now = self._clock()
        if now < self._penalty_until:
            return False
        return min(self._burst, self._tokens + (now - self._stamp) * self._rate) >= 1 + reserve

    def penalize(self, retry_after_s: float) -> None:
        """Refuse every caller for retry_after_s, capped; the later deadline wins."""
        wait = min(max(retry_after_s, 0.0), self._penalty_max_s) if math.isfinite(retry_after_s) else 0.0
        self._penalty_until = max(self._penalty_until, self._clock() + wait)

    def reset(self) -> None:
        self._tokens = float(self._burst)
        self._stamp = self._clock()
        self._penalty_until = 0.0


shared = AdsbBudget()
