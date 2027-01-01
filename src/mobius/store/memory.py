"""Long-term user memory store backed by PostgreSQL pg_trgm."""

from __future__ import annotations

from uuid import UUID, uuid4

import asyncpg

from mobius.errors import NotFound, ToolInputError
from mobius.store.db import PoolOrConn, acquire_conn
from mobius.types import Memory

MAX_MEMORY_CHARS = 2000


def _record_to_memory(row: asyncpg.Record) -> Memory:
    return Memory(
        id=row["id"],
        user_id=row["user_id"],
        text=str(row["text"]),
        source_task_id=row["source_task_id"],
        created_at=row["created_at"],
    )


async def save(
    pool: PoolOrConn,
    user_id: UUID,
    text: str,
    source_task_id: UUID | None = None,
) -> Memory:
    """Persist a memory entry (<= 2000 chars) scoped to user_id."""
    clean = text.strip()
    if not clean or len(clean) > MAX_MEMORY_CHARS:
        raise ToolInputError(f"Memory text must be 1..{MAX_MEMORY_CHARS} characters")
    mem_id = uuid4()
    async with acquire_conn(pool) as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO memories (id, user_id, text, source_task_id)
            VALUES ($1, $2, $3, $4)
            RETURNING id, user_id, text, source_task_id, created_at
            """,
            mem_id,
            user_id,
            clean,
            source_task_id,
        )
    assert row is not None
    return _record_to_memory(row)


async def search(
    pool: PoolOrConn,
    user_id: UUID,
    query: str,
    limit: int = 5,
) -> list[Memory]:
    """Search user memories using pg_trgm similarity with substring fallback."""
    clean = query.strip()
    if not clean:
        return []
    capped_limit = max(1, min(limit, 50))
    async with acquire_conn(pool) as conn:
        rows = await conn.fetch(
            """
            SELECT id, user_id, text, source_task_id, created_at
            FROM memories
            WHERE user_id = $1
              AND (text % $2 OR text ILIKE '%' || $2 || '%')
            ORDER BY similarity(text, $2) DESC, created_at DESC
            LIMIT $3
            """,
            user_id,
            clean,
            capped_limit,
        )
    return [_record_to_memory(r) for r in rows]


async def list_memories(pool: PoolOrConn, user_id: UUID, limit: int = 100) -> list[Memory]:
    """List memories belonging to user_id."""
    async with acquire_conn(pool) as conn:
        rows = await conn.fetch(
            """
            SELECT id, user_id, text, source_task_id, created_at
            FROM memories
            WHERE user_id = $1
            ORDER BY created_at DESC
            LIMIT $2
            """,
            user_id,
            limit,
        )
    return [_record_to_memory(r) for r in rows]


async def delete(pool: PoolOrConn, user_id: UUID, memory_id: UUID) -> None:
    """Delete a memory owned by user_id, raising NotFound otherwise."""
    async with acquire_conn(pool) as conn:
        deleted = await conn.fetchval(
            "DELETE FROM memories WHERE id = $1 AND user_id = $2 RETURNING id",
            memory_id,
            user_id,
        )
    if deleted is None:
        raise NotFound(f"Memory {memory_id} not found")
