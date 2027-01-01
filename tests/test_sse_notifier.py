"""PostgreSQL LISTEN/NOTIFY latency (<1s) and reconnect tests (spec 08, 16)."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from mobius.api.notifier import Notifier
from mobius.store import events as events_store
from mobius.store import tasks as tasks_store
from tests.conftest import ADMIN_DB_URL, create_user_with_session


async def test_notifier_delivers_within_1s_and_recovers_after_disconnect(pg_pools: Any) -> None:
    admin_pool, api_pool, _ = pg_pools
    user, _ = await create_user_with_session(api_pool, admin_pool, "u1", "u1@test.local")
    task = await tasks_store.create(admin_pool, user.id, "notify test")

    notifier = Notifier(ADMIN_DB_URL)
    await notifier.start()
    try:
        ev = notifier.subscribe(task.id)
        t0 = time.monotonic()
        async with admin_pool.acquire() as conn, conn.transaction():
            await events_store.append(conn, task.id, "system_note", {"text": "ping1"})
        await asyncio.wait_for(ev.wait(), timeout=1.0)
        assert (time.monotonic() - t0) < 1.0

        # Simulate dropped LISTEN connection; missed event must still be read from DB on reconnect.
        ev.clear()
        await notifier.force_disconnect()
        await asyncio.sleep(0.1)
        async with admin_pool.acquire() as conn, conn.transaction():
            await events_store.append(conn, task.id, "system_note", {"text": "during-drop"})
        await asyncio.wait_for(ev.wait(), timeout=2.0)

        all_evs = await events_store.list_after(admin_pool, task.id, after=1)
        texts = [e.payload.get("text") for e in all_evs]
        assert texts == ["ping1", "during-drop"]
        notifier.unsubscribe(task.id, ev)
    finally:
        await notifier.stop()
