"""Multi-agent spawn, single rollup, role allowlist, pause 409, and cancel tree (specs 14, 16)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from mobius.agent import children
from mobius.agent.roles import allowed_tools_for_role
from mobius.errors import Conflict
from mobius.store import events as events_store
from mobius.store import tasks as tasks_store
from mobius.tools import build_default_registry
from mobius.tools.base import ToolContext
from mobius.types import TaskStatus
from tests.conftest import FakeSandbox, create_user_with_session, make_settings


async def test_spawn_3_children_rollup_delivered_once(pg_pools: Any) -> None:
    admin_pool, api_pool, worker_pool = pg_pools
    user, _ = await create_user_with_session(api_pool, admin_pool, "u1", "u1@test.local")
    parent = await tasks_store.create(admin_pool, user.id, "big research")
    claimed = await tasks_store.claim(worker_pool, "w-parent", 60)
    assert claimed is not None

    specs = [
        {"role": "researcher", "goal": "find stats", "context": ""},
        {"role": "analyst", "goal": "analyze", "context": ""},
        {"role": "writer", "goal": "draft", "context": ""},
    ]
    spawned = await children.spawn(worker_pool, claimed, "sp1", specs, owner="w-parent")
    assert len(spawned) == 3

    # Idempotent replay with same call_id creates NO duplicates.
    spawned_again = await children.spawn(worker_pool, claimed, "sp1", specs, owner="w-parent")
    assert [c.id for c in spawned_again] == [c.id for c in spawned]

    # Parent in WAITING_CHILDREN rejects pause (409 Conflict).
    with pytest.raises(Conflict):
        await tasks_store.pause(admin_pool, parent.id, user_id=user.id)

    # Complete children and call on_child_terminal multiple times (simulate crash replay).
    for c in spawned:
        async with worker_pool.acquire() as conn, conn.transaction():
            await tasks_store.set_status(conn, c.id, TaskStatus.RUNNING, "start")
            await tasks_store.set_status(conn, c.id, TaskStatus.DONE, f"done-{c.role}")
        refreshed = await tasks_store.get(worker_pool, c.id)
        await children.on_child_terminal(worker_pool, refreshed)

    # Replay terminal callback on last child -> MUST NOT deliver duplicate tool_result.
    last_refreshed = await tasks_store.get(worker_pool, spawned[-1].id)
    assert await children.on_child_terminal(worker_pool, last_refreshed) is False

    parent_after = await tasks_store.get(admin_pool, parent.id)
    assert parent_after.status == TaskStatus.QUEUED
    evs = await events_store.list_all(admin_pool, parent.id)
    rollups = [e for e in evs if e.type == "tool_result" and e.payload["tool_use_id"] == "sp1"]
    assert len(rollups) == 1
    parsed = json.loads(rollups[0].payload["content"])
    assert len(parsed) == 3


async def test_role_allowlist_enforced_at_execute(pg_pools: Any, tmp_path: Path) -> None:
    admin_pool, _, _ = pg_pools
    settings = make_settings(tmp_path)
    registry = build_default_registry()
    sb = FakeSandbox(
        parent_id := (
            await create_user_with_session(pg_pools[1], admin_pool, "u1", "u1@test.local")
        )[0].id
    )
    async with httpx.AsyncClient() as http:
        ctx = ToolContext(
            task_id=parent_id,
            sandbox=sb,  # type: ignore[arg-type]
            pool=admin_pool,
            http=http,
            settings=settings,
            allowed_tools=allowed_tools_for_role("researcher"),
        )
        # researcher MUST NOT be allowed to call shell_exec even if model emits it.
        res = await registry.execute("shell_exec", {"command": "echo nope"}, ctx)
        assert res.is_error is True
        assert "not allowed" in res.content


async def test_cancel_parent_cancels_all_children(pg_pools: Any) -> None:
    admin_pool, api_pool, worker_pool = pg_pools
    user, _ = await create_user_with_session(api_pool, admin_pool, "u1", "u1@test.local")
    parent = await tasks_store.create(admin_pool, user.id, "parent cancel")
    claimed = await tasks_store.claim(worker_pool, "w1", 60)
    assert claimed is not None
    spawned = await children.spawn(
        worker_pool,
        claimed,
        "sp_cancel",
        [{"role": "coder", "goal": "code", "context": ""}],
        owner="w1",
    )
    await tasks_store.cancel_tree(admin_pool, parent.id, user_id=user.id)
    assert (await tasks_store.get(admin_pool, parent.id)).status == TaskStatus.CANCELLED
    assert (await tasks_store.get(admin_pool, spawned[0].id)).status == TaskStatus.CANCELLED
