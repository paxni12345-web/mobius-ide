"""Idempotent tool call tracking for crash-safe worker replay."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

import asyncpg

from mobius.errors import LeaseLost, NotFound
from mobius.store import events as events_store

ToolCallState = Literal["new", "started", "finished"]


async def _assert_lease(conn: asyncpg.Connection, task_id: Any, owner: str) -> None:
    row = await conn.fetchrow(
        "SELECT lease_owner, lease_until FROM tasks WHERE id = $1 FOR UPDATE",
        task_id,
    )
    if row is None:
        raise NotFound(f"Task {task_id} not found")
    lease_until: datetime | None = row["lease_until"]
    if row["lease_owner"] != owner or lease_until is None or lease_until < datetime.now(UTC):
        raise LeaseLost(f"Lease lost for task {task_id}")


async def begin(
    pool: asyncpg.Pool,
    task_id: Any,
    call_id: str,
    name: str,
    owner: str,
) -> tuple[ToolCallState, dict[str, Any] | None]:
    """Check lease and atomically record tool call start; return existing state if seen."""
    async with pool.acquire() as conn, conn.transaction():
        await _assert_lease(conn, task_id, owner)
        inserted = await conn.fetchrow(
            """
            INSERT INTO tool_calls (task_id, call_id, name, status)
            VALUES ($1, $2, $3, 'STARTED')
            ON CONFLICT (task_id, call_id) DO NOTHING
            RETURNING call_id
            """,
            task_id,
            call_id,
            name,
        )
        if inserted is not None:
            return ("new", None)

        existing = await conn.fetchrow(
            "SELECT status, result FROM tool_calls WHERE task_id = $1 AND call_id = $2",
            task_id,
            call_id,
        )
        assert existing is not None
        if str(existing["status"]) == "FINISHED":
            res = existing["result"]
            return ("finished", res if isinstance(res, dict) else {})
        return ("started", None)


async def complete(
    pool: asyncpg.Pool,
    task_id: Any,
    call_id: str,
    result: dict[str, Any],
    owner: str,
) -> None:
    """Atomically mark tool call FINISHED and append tool_result event."""
    async with pool.acquire() as conn, conn.transaction():
        await _assert_lease(conn, task_id, owner)
        await conn.execute(
            """
            UPDATE tool_calls
            SET status = 'FINISHED', result = $3
            WHERE task_id = $1 AND call_id = $2
            """,
            task_id,
            call_id,
            result,
        )
        await events_store.append(
            conn,
            task_id,
            "tool_result",
            result,
            owner=owner,
        )
