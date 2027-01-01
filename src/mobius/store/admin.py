"""Admin operations: append-only audit log, kill switch flags, and user suspension."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import asyncpg

from mobius.errors import NotFound
from mobius.store import tasks as tasks_store
from mobius.store.db import PoolOrConn, acquire_conn
from mobius.types import TaskStatus


async def append_audit(pool: PoolOrConn, actor: str, action: str, target: str) -> None:
    """Append an immutable entry to audit_log."""
    async with acquire_conn(pool) as conn:
        await conn.execute(
            "INSERT INTO audit_log (actor, action, target) VALUES ($1, $2, $3)",
            actor,
            action,
            target,
        )


async def list_audit(pool: PoolOrConn, limit: int = 200) -> list[dict[str, Any]]:
    """Return latest audit_log entries."""
    async with acquire_conn(pool) as conn:
        rows = await conn.fetch(
            "SELECT id, actor, action, target, ts FROM audit_log ORDER BY id DESC LIMIT $1",
            limit,
        )
    return [dict(r) for r in rows]


async def set_flag(pool: PoolOrConn, key: str, value: str, actor: str) -> None:
    """Set a system flag (e.g. kill_switch) and record an audit entry."""
    async with acquire_conn(pool) as conn:
        await conn.execute(
            """
            INSERT INTO system_flags (key, value, updated_at)
            VALUES ($1, $2, now())
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
            """,
            key,
            value,
        )
        await conn.execute(
            "INSERT INTO audit_log (actor, action, target) VALUES ($1, $2, $3)",
            actor,
            f"set_flag:{key}",
            value,
        )


async def get_flag(pool: PoolOrConn, key: str) -> str | None:
    """Read a system flag value."""
    async with acquire_conn(pool) as conn:
        val = await conn.fetchval("SELECT value FROM system_flags WHERE key = $1", key)
    return str(val) if val is not None else None


async def suspend_user(pool: asyncpg.Pool, admin_actor: str, target_user_id: UUID) -> None:
    """Disable user, delete all active sessions, cancel non-terminal tasks, and log audit."""
    async with pool.acquire() as conn, conn.transaction():
        updated = await conn.fetchval(
            "UPDATE users SET disabled = true WHERE id = $1 RETURNING id",
            target_user_id,
        )
        if updated is None:
            raise NotFound(f"User {target_user_id} not found")
        await conn.execute("DELETE FROM sessions WHERE user_id = $1", target_user_id)
        task_rows = await conn.fetch(
            """
            SELECT id FROM tasks
            WHERE user_id = $1
              AND status NOT IN ('DONE', 'FAILED', 'CANCELLED')
            """,
            target_user_id,
        )
        for tr in task_rows:
            await tasks_store.set_status(
                conn,
                tr["id"],
                TaskStatus.CANCELLED,
                "user_suspended",
            )
        await conn.execute(
            "INSERT INTO audit_log (actor, action, target) VALUES ($1, 'suspend_user', $2)",
            admin_actor,
            str(target_user_id),
        )
