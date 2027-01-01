"""Task storage, state transitions, fair claiming, approvals, and takeover."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import asyncpg

from mobius.errors import Conflict, LeaseLost, NotFound
from mobius.store import events as events_store
from mobius.store.db import PoolOrConn, acquire_conn, maybe_tx
from mobius.types import Task, TaskStatus

ALLOWED_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.QUEUED: frozenset({TaskStatus.RUNNING, TaskStatus.PAUSED, TaskStatus.CANCELLED}),
    TaskStatus.RUNNING: frozenset(
        {
            TaskStatus.WAITING_USER,
            TaskStatus.WAITING_CHILDREN,
            TaskStatus.PAUSED,
            TaskStatus.DONE,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.WAITING_USER: frozenset({TaskStatus.QUEUED, TaskStatus.CANCELLED}),
    TaskStatus.WAITING_CHILDREN: frozenset({TaskStatus.QUEUED, TaskStatus.CANCELLED}),
    TaskStatus.PAUSED: frozenset({TaskStatus.QUEUED, TaskStatus.CANCELLED}),
    TaskStatus.DONE: frozenset({TaskStatus.QUEUED}),
    TaskStatus.FAILED: frozenset({TaskStatus.QUEUED}),
    TaskStatus.CANCELLED: frozenset(),
}

TERMINAL_STATUSES: frozenset[TaskStatus] = frozenset(
    {TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED}
)


def _record_to_task(row: asyncpg.Record) -> Task:
    return Task(
        id=row["id"],
        goal=str(row["goal"]),
        status=TaskStatus(str(row["status"])),
        last_seq=int(row["last_seq"]),
        created_at=row["created_at"],
        user_id=row["user_id"],
        parent_id=row["parent_id"],
        parent_call_id=row["parent_call_id"],
        role=str(row["role"]),
        root_id=row["root_id"],
        token_budget=int(row["token_budget"]) if row["token_budget"] is not None else None,
        tokens_used=int(row["tokens_used"]),
        takeover=bool(row["takeover"]),
        lease_owner=row["lease_owner"],
        lease_until=row["lease_until"],
    )


_TASK_COLS = """
  id, goal, status, last_seq, created_at, user_id, parent_id, parent_call_id,
  role, root_id, token_budget, tokens_used, takeover, lease_owner, lease_until
"""


async def create(
    pool: PoolOrConn,
    user_id: UUID,
    goal: str,
    *,
    token_budget: int = 2000000,
    parent_id: UUID | None = None,
    parent_call_id: str | None = None,
    role: str = "main",
    root_id: UUID | None = None,
) -> Task:
    """Create a task (QUEUED) and its initial user_message event atomically."""
    task_id = uuid4()
    resolved_root = root_id or task_id
    async with maybe_tx(pool) as conn:
        await conn.execute(
            """
            INSERT INTO tasks (
              id, goal, status, last_seq, user_id, parent_id, parent_call_id,
              role, root_id, token_budget, tokens_used, takeover
            )
            VALUES ($1, $2, 'QUEUED', 0, $3, $4, $5, $6, $7, $8, 0, false)
            """,
            task_id,
            goal,
            user_id,
            parent_id,
            parent_call_id,
            role,
            resolved_root,
            token_budget if parent_id is None else None,
        )
        await events_store.append(conn, task_id, "user_message", {"text": goal})
        row = await conn.fetchrow(
            f"SELECT {_TASK_COLS} FROM tasks WHERE id = $1",  # noqa: S608
            task_id,
        )
    assert row is not None
    return _record_to_task(row)


async def get(pool: PoolOrConn, task_id: UUID, *, user_id: UUID | None = None) -> Task:
    """Fetch a task by ID, optionally enforcing ownership."""
    async with acquire_conn(pool) as conn:
        if user_id is not None:
            row = await conn.fetchrow(
                f"SELECT {_TASK_COLS} FROM tasks WHERE id = $1 AND user_id = $2",  # noqa: S608
                task_id,
                user_id,
            )
        else:
            row = await conn.fetchrow(
                f"SELECT {_TASK_COLS} FROM tasks WHERE id = $1",  # noqa: S608
                task_id,
            )
    if row is None:
        raise NotFound(f"Task {task_id} not found")
    return _record_to_task(row)


async def list_main(pool: PoolOrConn, user_id: UUID, limit: int = 50) -> list[Task]:
    """List recent top-level tasks belonging to a user."""
    async with acquire_conn(pool) as conn:
        rows = await conn.fetch(
            f"""
            SELECT {_TASK_COLS}
            FROM tasks
            WHERE user_id = $1 AND parent_id IS NULL
            ORDER BY created_at DESC
            LIMIT $2
            """,  # noqa: S608
            user_id,
            limit,
        )
    return [_record_to_task(r) for r in rows]


async def list_children(
    pool: PoolOrConn,
    parent_id: UUID,
    *,
    user_id: UUID | None = None,
    call_id: str | None = None,
) -> list[Task]:
    """List child tasks for a parent (optionally filtered by user and call_id)."""
    clauses = ["parent_id = $1"]
    params: list[Any] = [parent_id]
    if user_id is not None:
        params.append(user_id)
        clauses.append(f"user_id = ${len(params)}")
    if call_id is not None:
        params.append(call_id)
        clauses.append(f"parent_call_id = ${len(params)}")
    where = " AND ".join(clauses)
    async with acquire_conn(pool) as conn:
        rows = await conn.fetch(
            f"SELECT {_TASK_COLS} FROM tasks WHERE {where} ORDER BY created_at ASC",  # noqa: S608
            *params,
        )
    return [_record_to_task(r) for r in rows]


async def count_active_for_user(pool: PoolOrConn, user_id: UUID) -> int:
    """Count top-level active (non-terminal) tasks for concurrency limiting."""
    async with acquire_conn(pool) as conn:
        count = await conn.fetchval(
            """
            SELECT count(*)
            FROM tasks
            WHERE user_id = $1
              AND parent_id IS NULL
              AND status IN ('QUEUED', 'RUNNING', 'WAITING_USER', 'WAITING_CHILDREN', 'PAUSED')
            """,
            user_id,
        )
    return int(count or 0)


async def claim(pool: asyncpg.Pool, owner: str, lease_s: int) -> Task | None:
    """Claim one claimable task with fair per-user ordering and SKIP LOCKED."""
    now = datetime.now(UTC)
    lease_until = now + timedelta(seconds=lease_s)
    async with pool.acquire() as conn, conn.transaction():
        kill_switch = await conn.fetchval(
            "SELECT value FROM system_flags WHERE key = 'kill_switch'"
        )
        if kill_switch == "true":
            return None

        row = await conn.fetchrow(
            f"""
            WITH candidate AS (
              SELECT t.id
              FROM tasks t
              JOIN users u ON u.id = t.user_id
              WHERE u.disabled = false
                AND u.deleted_at IS NULL
                AND t.takeover = false
                AND (
                  t.status = 'QUEUED'
                  OR (t.status = 'RUNNING' AND (t.lease_until IS NULL OR t.lease_until < $1))
                )
              ORDER BY (
                SELECT count(*)
                FROM tasks rt
                WHERE rt.user_id = t.user_id
                  AND rt.status = 'RUNNING'
                  AND rt.lease_until >= $1
              ) ASC,
              t.created_at ASC
              FOR UPDATE OF t SKIP LOCKED
              LIMIT 1
            )
            UPDATE tasks t
            SET status = 'RUNNING',
                lease_owner = $2,
                lease_until = $3
            FROM candidate c
            WHERE t.id = c.id
            RETURNING {",".join("t." + col.strip() for col in _TASK_COLS.split(","))}
            """,  # noqa: S608
            now,
            owner,
            lease_until,
        )
        if row is None:
            return None
        return _record_to_task(row)


async def renew(pool: asyncpg.Pool, task_id: UUID, owner: str, lease_s: int) -> bool:
    """Extend worker lease if caller still owns the RUNNING non-takeover task."""
    now = datetime.now(UTC)
    lease_until = now + timedelta(seconds=lease_s)
    async with pool.acquire() as conn:
        updated = await conn.fetchval(
            """
            UPDATE tasks
            SET lease_until = $3
            WHERE id = $1
              AND lease_owner = $2
              AND status = 'RUNNING'
              AND takeover = false
              AND (lease_until IS NULL OR lease_until >= $4)
            RETURNING id
            """,
            task_id,
            owner,
            lease_until,
            now,
        )
    return updated is not None


async def set_status(
    conn: asyncpg.Connection,
    task_id: UUID,
    status: TaskStatus,
    reason: str = "",
    owner: str | None = None,
) -> None:
    """Validate transition, update status (clearing lease when leaving RUNNING), log event."""
    row = await conn.fetchrow(
        "SELECT status, lease_owner, lease_until FROM tasks WHERE id = $1 FOR UPDATE",
        task_id,
    )
    if row is None:
        raise NotFound(f"Task {task_id} not found")

    if owner is not None:
        lease_owner = row["lease_owner"]
        lease_until: datetime | None = row["lease_until"]
        if lease_owner != owner or lease_until is None or lease_until < datetime.now(UTC):
            raise LeaseLost(f"Lease lost for task {task_id} (owner={owner})")

    current = TaskStatus(str(row["status"]))
    if status != current and status not in ALLOWED_TRANSITIONS[current]:
        raise Conflict(f"Invalid transition {current} -> {status}")

    if status != TaskStatus.RUNNING:
        await conn.execute(
            "UPDATE tasks SET status = $2, lease_owner = NULL, lease_until = NULL WHERE id = $1",
            task_id,
            status.value,
        )
    else:
        await conn.execute(
            "UPDATE tasks SET status = $2 WHERE id = $1",
            task_id,
            status.value,
        )

    await events_store.append(
        conn,
        task_id,
        "status_changed",
        {"status": status.value, "reason": reason},
        owner=owner if status == TaskStatus.RUNNING else None,
    )


async def finish_if_no_new_input(
    pool: PoolOrConn,
    task_id: UUID,
    owner: str,
    after_seq: int,
) -> bool:
    """Atomically mark task DONE unless a new user_message arrived after after_seq."""
    async with maybe_tx(pool) as conn:
        row = await conn.fetchrow(
            "SELECT status, lease_owner, lease_until FROM tasks WHERE id = $1 FOR UPDATE",
            task_id,
        )
        if row is None:
            raise NotFound(f"Task {task_id} not found")
        if (
            row["lease_owner"] != owner
            or row["lease_until"] is None
            or row["lease_until"] < datetime.now(UTC)
        ):
            raise LeaseLost(f"Lease lost for task {task_id}")
        if TaskStatus(str(row["status"])) != TaskStatus.RUNNING:
            return False

        newer = await conn.fetchval(
            """
            SELECT 1 FROM events
            WHERE task_id = $1 AND seq > $2 AND type = 'user_message'
            LIMIT 1
            """,
            task_id,
            after_seq,
        )
        if newer is not None:
            return False

        await set_status(conn, task_id, TaskStatus.DONE, "finished", owner=owner)
        return True


def _find_pending_ask_and_approvals(
    all_events: list[asyncpg.Record],
) -> tuple[str | None, set[str]]:
    """Determine pending ask_user call_id and unresolved approval_requested call_ids."""
    pending_order: list[str] = []
    pending_names: dict[str, str] = {}
    resolved_tools: set[str] = set()
    requested_approvals: set[str] = set()
    decided_approvals: set[str] = set()

    for ev in all_events:
        etype = str(ev["type"])
        payload: dict[str, Any] = ev["payload"] if isinstance(ev["payload"], dict) else {}
        if etype == "model_response":
            pending_order = []
            pending_names = {}
            resolved_tools = set()
            for block in payload.get("blocks", []):
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    bid = str(block.get("id", ""))
                    pending_order.append(bid)
                    pending_names[bid] = str(block.get("name", ""))
        elif etype == "tool_result":
            resolved_tools.add(str(payload.get("tool_use_id", "")))
        elif etype == "approval_requested":
            requested_approvals.add(str(payload.get("call_id", "")))
        elif etype == "approval_decided":
            decided_approvals.add(str(payload.get("call_id", "")))

    ask_call_id: str | None = None
    for cid in pending_order:
        if cid not in resolved_tools and pending_names.get(cid) == "ask_user":
            ask_call_id = cid
            break
    unresolved_approvals = requested_approvals - decided_approvals
    return ask_call_id, unresolved_approvals


async def post_message(
    pool: PoolOrConn,
    task_id: UUID,
    text: str,
    *,
    user_id: UUID | None = None,
) -> None:
    """Append a user message and handle WAITING_USER (ask_user vs approval) and takeover."""
    async with maybe_tx(pool) as conn:
        if user_id is not None:
            row = await conn.fetchrow(
                "SELECT status, takeover FROM tasks WHERE id = $1 AND user_id = $2 FOR UPDATE",
                task_id,
                user_id,
            )
        else:
            row = await conn.fetchrow(
                "SELECT status, takeover FROM tasks WHERE id = $1 FOR UPDATE",
                task_id,
            )
        if row is None:
            raise NotFound(f"Task {task_id} not found")

        status = TaskStatus(str(row["status"]))
        takeover = bool(row["takeover"])

        if status == TaskStatus.CANCELLED:
            raise Conflict("Cannot post message to a CANCELLED task")

        if status == TaskStatus.WAITING_USER:
            ev_rows = await conn.fetch(
                "SELECT type, payload FROM events WHERE task_id = $1 ORDER BY seq ASC",
                task_id,
            )
            ask_call_id, unresolved_approvals = _find_pending_ask_and_approvals(ev_rows)
            if ask_call_id is not None:
                await events_store.append(
                    conn,
                    task_id,
                    "tool_result",
                    {"tool_use_id": ask_call_id, "content": text, "is_error": False},
                )
                if not takeover:
                    await set_status(conn, task_id, TaskStatus.QUEUED, "user_answered")
            else:
                await events_store.append(conn, task_id, "user_message", {"text": text})
                if not unresolved_approvals and not takeover:
                    await set_status(conn, task_id, TaskStatus.QUEUED, "user_message")
            return

        await events_store.append(conn, task_id, "user_message", {"text": text})
        if status in {TaskStatus.PAUSED, TaskStatus.DONE, TaskStatus.FAILED} and not takeover:
            await set_status(conn, task_id, TaskStatus.QUEUED, "user_message")


async def decide_approval(
    pool: PoolOrConn,
    task_id: UUID,
    call_id: str,
    approved: bool,
    reason: str = "",
    *,
    user_id: UUID | None = None,
) -> None:
    """Record approval decision for a pending approval_requested and re-queue if not takeover."""
    async with maybe_tx(pool) as conn:
        if user_id is not None:
            row = await conn.fetchrow(
                "SELECT status, takeover FROM tasks WHERE id = $1 AND user_id = $2 FOR UPDATE",
                task_id,
                user_id,
            )
        else:
            row = await conn.fetchrow(
                "SELECT status, takeover FROM tasks WHERE id = $1 FOR UPDATE",
                task_id,
            )
        if row is None:
            raise NotFound(f"Task {task_id} not found")
        if TaskStatus(str(row["status"])) != TaskStatus.WAITING_USER:
            raise Conflict("Task is not WAITING_USER")

        ev_rows = await conn.fetch(
            "SELECT type, payload FROM events WHERE task_id = $1 ORDER BY seq ASC",
            task_id,
        )
        _, unresolved = _find_pending_ask_and_approvals(ev_rows)
        if call_id not in unresolved:
            raise Conflict(f"No pending approval request for call_id={call_id}")

        await events_store.append(
            conn,
            task_id,
            "approval_decided",
            {"call_id": call_id, "approved": approved, "reason": reason},
        )
        if not bool(row["takeover"]):
            await set_status(
                conn,
                task_id,
                TaskStatus.QUEUED,
                "approved" if approved else "rejected",
            )


async def pause(
    pool: PoolOrConn,
    task_id: UUID,
    *,
    user_id: UUID | None = None,
    reason: str = "paused",
) -> None:
    """Pause a task (WAITING_CHILDREN raises Conflict per spec 14)."""
    async with maybe_tx(pool) as conn:
        if user_id is not None:
            row = await conn.fetchrow(
                "SELECT status FROM tasks WHERE id = $1 AND user_id = $2 FOR UPDATE",
                task_id,
                user_id,
            )
        else:
            row = await conn.fetchrow("SELECT status FROM tasks WHERE id = $1 FOR UPDATE", task_id)
        if row is None:
            raise NotFound(f"Task {task_id} not found")
        status = TaskStatus(str(row["status"]))
        if status == TaskStatus.WAITING_CHILDREN:
            raise Conflict("Cannot pause task while WAITING_CHILDREN")
        await set_status(conn, task_id, TaskStatus.PAUSED, reason)


async def resume(pool: PoolOrConn, task_id: UUID, *, user_id: UUID | None = None) -> None:
    """Resume a PAUSED task back to QUEUED (unless takeover is active)."""
    async with maybe_tx(pool) as conn:
        if user_id is not None:
            row = await conn.fetchrow(
                "SELECT status, takeover FROM tasks WHERE id = $1 AND user_id = $2 FOR UPDATE",
                task_id,
                user_id,
            )
        else:
            row = await conn.fetchrow(
                "SELECT status, takeover FROM tasks WHERE id = $1 FOR UPDATE",
                task_id,
            )
        if row is None:
            raise NotFound(f"Task {task_id} not found")
        if TaskStatus(str(row["status"])) != TaskStatus.PAUSED:
            raise Conflict("Resume is allowed only when task is PAUSED")
        if bool(row["takeover"]):
            raise Conflict("Release browser takeover before resuming")
        await set_status(conn, task_id, TaskStatus.QUEUED, "resumed")


async def cancel_tree(
    pool: PoolOrConn,
    task_id: UUID,
    *,
    user_id: UUID | None = None,
    reason: str = "cancelled",
) -> None:
    """Cancel a task and all of its non-terminal descendants."""
    async with maybe_tx(pool) as conn:
        if user_id is not None:
            row = await conn.fetchrow(
                "SELECT id, status FROM tasks WHERE id = $1 AND user_id = $2 FOR UPDATE",
                task_id,
                user_id,
            )
        else:
            row = await conn.fetchrow(
                "SELECT id, status FROM tasks WHERE id = $1 FOR UPDATE",
                task_id,
            )
        if row is None:
            raise NotFound(f"Task {task_id} not found")

        descendants = await conn.fetch(
            """
            WITH RECURSIVE tree AS (
              SELECT id, status FROM tasks WHERE id = $1
              UNION ALL
              SELECT t.id, t.status FROM tasks t JOIN tree tr ON t.parent_id = tr.id
            )
            SELECT id, status FROM tree
            """,
            task_id,
        )
        for d in descendants:
            cur = TaskStatus(str(d["status"]))
            if cur not in TERMINAL_STATUSES:
                await set_status(conn, d["id"], TaskStatus.CANCELLED, reason)


async def set_takeover(
    pool: PoolOrConn,
    task_id: UUID,
    enabled: bool,
    *,
    user_id: UUID | None = None,
) -> Task:
    """Enable or release browser takeover (start allowed only when WAITING_USER or PAUSED)."""
    async with maybe_tx(pool) as conn:
        if user_id is not None:
            row = await conn.fetchrow(
                f"SELECT {_TASK_COLS} FROM tasks WHERE id = $1 AND user_id = $2 FOR UPDATE",  # noqa: S608
                task_id,
                user_id,
            )
        else:
            row = await conn.fetchrow(
                f"SELECT {_TASK_COLS} FROM tasks WHERE id = $1 FOR UPDATE",  # noqa: S608
                task_id,
            )
        if row is None:
            raise NotFound(f"Task {task_id} not found")

        status = TaskStatus(str(row["status"]))
        if enabled and status not in {TaskStatus.WAITING_USER, TaskStatus.PAUSED}:
            raise Conflict("Takeover allowed only when task is WAITING_USER or PAUSED")

        await conn.execute(
            "UPDATE tasks SET takeover = $2 WHERE id = $1",
            task_id,
            enabled,
        )
        if not enabled:
            await events_store.append(
                conn,
                task_id,
                "system_note",
                {"text": "ผู้ใช้คุมเบราว์เซอร์เสร็จแล้ว ให้ snapshot ใหม่"},
            )
        updated = await conn.fetchrow(
            f"SELECT {_TASK_COLS} FROM tasks WHERE id = $1",  # noqa: S608
            task_id,
        )
    assert updated is not None
    return _record_to_task(updated)
