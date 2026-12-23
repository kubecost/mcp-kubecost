"""Delete expired OAuth sign-in state for as long as the server runs.

``FileTreeStore`` hides an expired entry from reads but leaves its file on disk
until ``cull()`` runs. Reads do not delete it, despite the library's docstring,
and FastMCP culls only a store it created itself. Without this, expired sign-in
files are never deleted.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from key_value.aio.stores.base import BaseCullStore

logger = logging.getLogger(__name__)

STATE_CULL_INTERVAL_SECONDS = 900.0


async def cull_periodically(store: BaseCullStore, *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
    """Cull ``store`` now and then once per interval, until cancelled."""
    while True:
        try:
            await store.cull()
        except Exception:
            logger.warning(
                "Could not delete expired sign-in state; trying again in %d seconds",
                STATE_CULL_INTERVAL_SECONDS,
                exc_info=True,
            )
        await sleep(STATE_CULL_INTERVAL_SECONDS)


def with_state_cleanup[ServerT, StateT](
    lifespan: Callable[[ServerT], AbstractAsyncContextManager[StateT]],
    store: BaseCullStore,
) -> Callable[[ServerT], AbstractAsyncContextManager[StateT]]:
    """Wrap a server lifespan so that ``store`` is culled while it is open."""

    @asynccontextmanager
    async def lifespan_with_cleanup(server: ServerT) -> AsyncGenerator[StateT]:
        async with lifespan(server) as state:
            cleanup = asyncio.create_task(cull_periodically(store), name="oauth-state-cull")
            try:
                yield state
            finally:
                cleanup.cancel()
                # wait() rather than await: the task's own cancellation is expected,
                # while a cancellation of this shutdown must still propagate.
                await asyncio.wait([cleanup])

    return lifespan_with_cleanup
