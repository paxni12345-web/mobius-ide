"""Multi-agent spawning and single-delivery terminal rollup (spec 14)."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import asyncpg

from mobius.agent.roles import ROLES
from mobius.errors import ToolInputError
from mobius.store import events as events_store
from mobius.store import tasks as tasks_store
from mobius.types import Task, TaskStatus


async def spawn(
    pool: asyncpg.Pool,
    parent: Task,
    call_id: str,
    agents: list[dict[str, Any]],
    *,
    owner: str | None = None,
) -> list[Task]:
    """Create child tasks and set parent WAITING_CHILDREN atomically and idempotently."""
    if parent.parent_id is not None:
        raise ToolInputError("Child agents cannot spawn nested agents")
    if parent.user_id is None:
        raise ToolInputError("Parent task missing user_id")
    if not (1 <= len(agents) <= 5):
        raise ToolInputError("spawn_agents requires 1 to 5 child agents")

    async with pool.acquire() as conn, conn.transaction():
        # Lock parent first.
        row = await conn.fetchrow(
            "SELECT status FROM tasks WHERE id = $1 FOR UPDATE",
            parent.id,
        )
        if row is None:
            raise ToolInputError(f"Parent task {parent.id} not found")

        existing = await tasks_store.list_children(conn, parent.id, call_id=call_id)
        if existing:
            return existing

        root_id = parent.root_id or parent.id
        created: list[Task] = []
        for spec in agents:
            role = str(spec.get("role", ""))
            if role not in ROLES:
                raise ToolInputError(f"Unknown child role: {role}")
            goal = str(spec.get("goal", "")).strip()
            context = str(spec.get("context", "")).strip()
            full_goal = f"{goal}\n\nบริบทเพิ่มเติม:\n{context}" if context else goal
            child = await tasks_store.create(
                conn,
                parent.user_id,
                full_goal,
                parent_id=parent.id,
                parent_call_id=call_id,
                role=role,
                root_id=root_id,
            )
            created.append(child)

        await tasks_store.set_status(
            conn,
            parent.id,
            TaskStatus.WAITING_CHILDREN,
            f"waiting_children:{call_id}",
            owner=owner,
        )
        return created


async def _extract_child_summary(conn: asyncpg.Connection, child_id: UUID) -> str:
    ev_rows = await conn.fetch(
        """
        SELECT type, payload FROM events
        WHERE task_id = $1 AND type IN ('model_response', 'status_changed')
        ORDER BY seq DESC
        LIMIT 20
        """,
        child_id,
    )
    for row in ev_rows:
        if str(row["type"]) == "model_response":
            payload = row["payload"] if isinstance(row["payload"], dict) else {}
            for block in payload.get("blocks", []):
                if (
                    isinstance(block, dict)
                    and block.get("type") == "tool_use"
                    and block.get("name") == "finish"
                ):
                    inp = block.get("input") or {}
                    if isinstance(inp, dict) and inp.get("summary"):
                        return str(inp["summary"])
    for row in ev_rows:
        if str(row["type"]) == "status_changed":
            payload = row["payload"] if isinstance(row["payload"], dict) else {}
            return str(payload.get("reason") or payload.get("status") or "")
    return ""


async def on_child_terminal(pool: asyncpg.Pool, child: Task) -> bool:
    """When all siblings for parent_call_id finish, deliver JSON tool_result to parent once."""
    if child.parent_id is None or not child.parent_call_id:
        return False

    parent_id = child.parent_id
    call_id = child.parent_call_id

    async with pool.acquire() as conn, conn.transaction():
        # Always lock parent first (spec 14).
        parent_row = await conn.fetchrow(
            "SELECT status FROM tasks WHERE id = $1 FOR UPDATE",
            parent_id,
        )
        if parent_row is None:
            return False
        parent_status = TaskStatus(str(parent_row["status"]))
        if parent_status != TaskStatus.WAITING_CHILDREN:
            return False

        # Guard against duplicate delivery on worker replay/crash.
        already_delivered = await conn.fetchval(
            """
            SELECT 1 FROM events
            WHERE task_id = $1
              AND type = 'tool_result'
              AND payload->>'tool_use_id' = $2
            LIMIT 1
            """,
            parent_id,
            call_id,
        )
        if already_delivered is not None:
            return False

        siblings = await tasks_store.list_children(conn, parent_id, call_id=call_id)
        if not siblings or any(s.status not in tasks_store.TERMINAL_STATUSES for s in siblings):
            return False

        summary_list: list[dict[str, Any]] = []
        for s in siblings:
            art_rows = await conn.fetch(
                "SELECT id, name, mime, size FROM artifacts "
                "WHERE task_id = $1 ORDER BY created_at ASC",
                s.id,
            )
            summary_list.append(
                {
                    "role": s.role,
                    "status": s.status.value,
                    "summary": await _extract_child_summary(conn, s.id),
                    "artifacts": [
                        {
                            "id": str(a["id"]),
                            "name": str(a["name"]),
                            "mime": str(a["mime"]),
                            "size": int(a["size"]),
                        }
                        for a in art_rows
                    ],
                }
            )

        await events_store.append(
            conn,
            parent_id,
            "tool_result",
            {
                "tool_use_id": call_id,
                "content": json.dumps(summary_list, ensure_ascii=False),
                "is_error": False,
            },
        )
        await tasks_store.set_status(
            conn,
            parent_id,
            TaskStatus.QUEUED,
            f"children_done:{call_id}",
        )
        return True
