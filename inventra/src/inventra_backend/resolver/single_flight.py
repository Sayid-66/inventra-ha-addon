from __future__ import annotations

import asyncio
from typing import Awaitable, Callable, TypeVar

T = TypeVar("T")


class SingleFlight:
    """Coalesces concurrent calls for the same key within one running
    backend instance (spec §4.1). Not a distributed lock, not a
    correctness requirement — resolve is idempotent, so uncoalesced
    duplicate work (e.g. across a restart) is merely wasteful, never
    wrong."""

    def __init__(self) -> None:
        self._inflight: dict[str, asyncio.Task] = {}

    async def run(self, key: str, coro_factory: Callable[[], Awaitable[T]]) -> T:
        existing = self._inflight.get(key)
        if existing is not None:
            return await asyncio.shield(existing)

        task = asyncio.ensure_future(coro_factory())
        self._inflight[key] = task
        def cleanup(completed):
            if self._inflight.get(key) is completed:
                del self._inflight[key]
            # Retrieve failures even if every caller was cancelled.
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(cleanup)
        return await asyncio.shield(task)
