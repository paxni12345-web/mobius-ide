"""Per-user rate limits, concurrency caps, and daily spend guards (spec 21)."""

from __future__ import annotations

import time
from collections import deque
from uuid import UUID

import asyncpg

from mobius.errors import RateLimited
from mobius.store import tasks as tasks_store


class RateLimiter:
    """Sliding-window per-user rate limiter (30 requests/minute default)."""

    def __init__(self, limit_per_minute: int = 30) -> None:
        self._limit = max(1, limit_per_minute)
        self._buckets: dict[UUID, deque[float]] = {}

    def check(self, user_id: UUID) -> None:
        now = time.monotonic()
        cutoff = now - 60.0
        bucket = self._buckets.setdefault(user_id, deque())
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= self._limit:
            raise RateLimited(f"Rate limit exceeded ({self._limit}/min)")
        bucket.append(now)


async def check_concurrent_tasks(
    conn: asyncpg.Connection,
    user_id: UUID,
    max_concurrent: int,
) -> None:
    """Reject new task creation if user already has max_concurrent active main tasks."""
    count = await tasks_store.count_active_for_user(conn, user_id)
    if count >= max_concurrent:
        raise RateLimited(f"Maximum concurrent tasks ({max_concurrent}) reached")
