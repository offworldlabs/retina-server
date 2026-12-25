"""Delete expired emailed links every LINK_SWEEP_INTERVAL_S.

core/auth.py, sweep_expired_links, says what goes and what stays. Minting a
link clears the same address's expired ones as well, so what this adds is the
address nobody asks a link for again.

The first sweep comes as soon as the task starts, rather than after an
interval, so a server restarted more often than that still sweeps.
"""

import asyncio
import logging
import time

from config.constants import LINK_SWEEP_INTERVAL_S
from core import state
from core.auth import sweep_expired_links


async def link_sweep_task() -> None:
    while True:
        try:
            swept = await sweep_expired_links()
            if swept:
                logging.info("Deleted %d expired links and waiting address changes", swept)
            state.task_last_success["link_sweep"] = time.time()
        except Exception:
            state.bump_task_error("link_sweep")
            logging.exception("Expired-link sweep failed")
        await asyncio.sleep(LINK_SWEEP_INTERVAL_S)
