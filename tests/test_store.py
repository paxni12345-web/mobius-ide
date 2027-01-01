"""PostgreSQL store tests covering spec 10 (#2, #3, #4, #11, #12) and fair claiming (spec 21)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from mobius.errors import LeaseLost
from mobius.store import events as events_store
from mobius.store import tasks as tasks_store
from mobius.types import TaskStatus
from tests.conftest import create_user_with_session


async def test_concurrent_50_appends_contiguous_seq(pg_pools: Any) -> None:
    admin_pool, api_pool, _ = pg_pools
    user, _ = await create_user_with_session(api_pool, admin_pool, "u1", "u1@test.local")
    task = await tasks_store.create(admin_pool, user.id, "append test")

    async def _do_append(idx: int) -> int:
        async with admin_pool.acquire() as conn, conn.transaction():
            ev = await events_store.append(conn, task.id, "system_note", {"text": f"n{idx}"})
            return ev.seq

    seqs = await asyncio.gather(*[_do_append(i) for i in range(50)])
    assert sorted(seqs) == list(range(2, 52))


async def test_two_workers_claim_distinct_tasks(pg_pools: Any) -> None:
    admin_pool, api_pool, worker_pool = pg_pools
    user, _ = await create_user_with_session(api_pool, admin_pool, "u1", "u1@test.local")
    t1 = await tasks_store.create(admin_pool, user.id, "job 1")
    t2 = await tasks_store.create(admin_pool, user.id, "job 2")

    c1, c2 = await asyncio.gather(
        tasks_store.claim(worker_pool, "w1", 60),
        tasks_store.claim(worker_pool, "w2", 60),
    )
    assert c1 is not None and c2 is not None
    assert {c1.id, c2.id} == {t1.id, t2.id}


async def test_stale_worker_lease_lost(pg_pools: Any) -> None:
    admin_pool, api_pool, worker_pool = pg_pools
    user, _ = await create_user_with_session(api_pool, admin_pool, "u1", "u1@test.local")
    task = await tasks_store.create(admin_pool, user.id, "lease test")
    claimed = await tasks_store.claim(worker_pool, "old-worker", 60)
    assert claimed is not None

    expired = datetime.now(UTC) - timedelta(seconds=5)
    async with admin_pool.acquire() as conn:
        await conn.execute("UPDATE tasks SET lease_until = $2 WHERE id = $1", task.id, expired)

    with pytest.raises(LeaseLost):
        async with worker_pool.acquire() as conn, conn.transaction():
            await events_store.append(
                conn, task.id, "system_note", {"text": "late"}, owner="old-worker"
            )


async def test_ask_user_answer_and_requeue(pg_pools: Any) -> None:
    admin_pool, api_pool, worker_pool = pg_pools
    user, _ = await create_user_with_session(api_pool, admin_pool, "u1", "u1@test.local")
    task = await tasks_store.create(admin_pool, user.id, "need info")
    claimed = await tasks_store.claim(worker_pool, "w1", 60)
    assert claimed is not None

    async with worker_pool.acquire() as conn, conn.transaction():
        await events_store.append(
            conn,
            task.id,
            "model_response",
            {
                "blocks": [
                    {
                        "type": "tool_use",
                        "id": "ask1",
                        "name": "ask_user",
                        "input": {"question": "สีอะไร?"},
                    }
                ],
                "stop": "tool_use",
                "usage": {"input_tokens": 5, "output_tokens": 5},
                "seconds": 0.1,
            },
            owner="w1",
        )
        await tasks_store.set_status(conn, task.id, TaskStatus.WAITING_USER, "ask_user", owner="w1")

    await tasks_store.post_message(admin_pool, task.id, "สีน้ำเงิน", user_id=user.id)
    updated = await tasks_store.get(admin_pool, task.id)
    assert updated.status == TaskStatus.QUEUED
    evs = await events_store.list_all(admin_pool, task.id)
    assert evs[-2].type == "tool_result"
    assert evs[-2].payload["tool_use_id"] == "ask1"
    assert evs[-2].payload["content"] == "สีน้ำเงิน"


async def test_message_during_finish_not_dropped(pg_pools: Any) -> None:
    admin_pool, api_pool, worker_pool = pg_pools
    user, _ = await create_user_with_session(api_pool, admin_pool, "u1", "u1@test.local")
    task = await tasks_store.create(admin_pool, user.id, "finish race")
    claimed = await tasks_store.claim(worker_pool, "w1", 60)
    assert claimed is not None

    async with worker_pool.acquire() as conn, conn.transaction():
        resp_ev = await events_store.append(
            conn,
            task.id,
            "model_response",
            {
                "blocks": [
                    {
                        "type": "tool_use",
                        "id": "fin1",
                        "name": "finish",
                        "input": {"summary": "done"},
                    }
                ],
                "stop": "tool_use",
                "usage": {"input_tokens": 5, "output_tokens": 5},
                "seconds": 0.1,
            },
            owner="w1",
        )

    await tasks_store.post_message(admin_pool, task.id, "เดี๋ยวเพิ่มอีกข้อ", user_id=user.id)
    did_finish = await tasks_store.finish_if_no_new_input(worker_pool, task.id, "w1", resp_ev.seq)
    assert did_finish is False
    after = await tasks_store.get(admin_pool, task.id)
    assert after.status == TaskStatus.RUNNING


async def test_fair_claim_scheduling_across_users(pg_pools: Any) -> None:
    admin_pool, api_pool, worker_pool = pg_pools
    user_a, _ = await create_user_with_session(api_pool, admin_pool, "ua", "a@test.local")
    user_b, _ = await create_user_with_session(api_pool, admin_pool, "ub", "b@test.local")

    t_a1 = await tasks_store.create(admin_pool, user_a.id, "a1")
    await tasks_store.create(admin_pool, user_a.id, "a2")
    t_b1 = await tasks_store.create(admin_pool, user_b.id, "b1")

    first = await tasks_store.claim(worker_pool, "w1", 60)
    assert first is not None and first.id == t_a1.id

    second = await tasks_store.claim(worker_pool, "w2", 60)
    assert second is not None and second.id == t_b1.id
