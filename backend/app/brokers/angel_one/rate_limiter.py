from __future__ import annotations

import asyncio
import time


class AsyncTokenBucketLimiter:
    """Thread/async-safe token bucket limiter for broker API rate constraints."""

    def __init__(self, rate_per_second: float, capacity: int | None = None) -> None:
        self.rate = max(rate_per_second, 0.1)
        self.capacity = float(capacity or max(1, int(rate_per_second)))
        self.tokens = self.capacity
        self.updated_at = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                elapsed = now - self.updated_at
                self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
                self.updated_at = now
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return
                wait_seconds = (1.0 - self.tokens) / self.rate
            await asyncio.sleep(wait_seconds)
