"""Event log storage (append-only, strictly ordered per task)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import asyncpg

from mobius.errors import LeaseLost, NotFound, ToolInputError
from mobius.store.db import PoolOrConn, acquire_conn
from mobius.types import EVENT_TYPES, Event


def _record_to_event(row: asyncpg.Record) -> Event:
    payload = row["payload"]
    return Event(
        task_id=row["task_id"],
        seq=int(row["seq"]),
        type=str(row["type"]),
        payload=payload if isinstance(payload, dict) else {},
        ts=row["ts"],
    )


async def append(
    conn: asyncpg.Connection,
    task_id: UUID,
    event_type: str,
    payload: dict[str, Any],
    owner: str | None = None,
) -> Event:
    """Append an event inside an active transaction, enforcing task lock and worker lease."""
    if event_type not in EVENT_TYPES:
        raise ToolInputError(f"Unknown event type: {event_type}")

    row = await conn.fetchrow(
        "SELECT last_seq, lease_owner, lease_until FROM tasks WHERE id = $1 FOR UPDATE",
        task_id,
    )
    if row is None:
        raise NotFound(f"Task {task_id} not found")

    if owner is not None:
        lease_owner = row["lease_owner"]
        lease_until: datetime | None = row["lease_until"]
        now = datetime.now(UTC)
        if lease_owner != owner or lease_until is None or lease_until < now:
            raise LeaseLost(f"Lease lost for task {task_id} (owner={owner})")

    next_seq = int(row["last_seq"]) + 1
    inserted = await conn.fetchrow(
        """
        INSERT INTO events (task_id, seq, type, payload)
        VALUES ($1, $2, $3, $4)
        RETURNING task_id, seq, type, payload, ts
        """,
        task_id,
        next_seq,
        event_type,
        payload,
    )
    await conn.execute(
        "UPDATE tasks SET last_seq = $2 WHERE id = $1",
        task_id,
        next_seq,
    )
    return _record_to_event(inserted)


async def list_after(
    pool: PoolOrConn,
    task_id: UUID,
    after: int = 0,
    limit: int = 500,
) -> list[Event]:
    """Return events with seq > after ordered ascending."""
    async with acquire_conn(pool) as conn:
        rows = await conn.fetch(
            """
            SELECT task_id, seq, type, payload, ts
            FROM events
            WHERE task_id = $1 AND seq > $2
            ORDER BY seq ASC
            LIMIT $3
            """,
            task_id,
            after,
            limit,
        )
    return [_record_to_event(r) for r in rows]


async def list_all(pool: PoolOrConn, task_id: UUID, page_size: int = 500) -> list[Event]:
    """Load every event page for a task in ascending seq order."""
    out: list[Event] = []
    after = 0
    while True:
        page = await list_after(pool, task_id, after=after, limit=page_size)
        if not page:
            break
        out.extend(page)
        after = page[-1].seq
        if len(page) < page_size:
            break
    return out
