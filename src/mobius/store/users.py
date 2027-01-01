"""User accounts, SHA-256 hashed sessions, export, and account deletion."""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast
from uuid import UUID, uuid4

import asyncpg

from mobius.errors import Forbidden
from mobius.store import artifacts as artifacts_store
from mobius.store.artifacts import BlobStore
from mobius.store.db import PoolOrConn, acquire_conn, user_tx
from mobius.types import User

SESSION_TTL_DAYS = 7


def hash_session_token(raw_token: str) -> str:
    """Return SHA-256 hex digest of a session cookie token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _record_to_user(row: asyncpg.Record) -> User:
    role_val = str(row["role"])
    role: Literal["user", "admin"] = cast(
        Literal["user", "admin"], role_val if role_val in {"user", "admin"} else "user"
    )
    return User(
        id=row["id"],
        google_sub=str(row["google_sub"]),
        email=str(row["email"]),
        role=role,
        disabled=bool(row["disabled"]),
        created_at=row["created_at"],
    )


async def upsert_google_user(pool: PoolOrConn, google_sub: str, email: str) -> User:
    """Find or create a user by Google OIDC subject and initialize balance row."""
    new_id = uuid4()
    async with acquire_conn(pool) as conn:
        row = await conn.fetchrow(
            "SELECT * FROM auth_upsert_google_user($1, $2, $3)",
            new_id,
            google_sub,
            email,
        )
    assert row is not None
    return _record_to_user(row)


async def create_session(pool: PoolOrConn, user_id: UUID) -> str:
    """Create a 7-day session storing only SHA-256(token) in the DB."""
    raw_token = secrets.token_urlsafe(32)
    token_hash = hash_session_token(raw_token)
    expires_at = datetime.now(UTC) + timedelta(days=SESSION_TTL_DAYS)
    async with user_tx(pool, user_id) as conn:
        await conn.execute(
            """
            INSERT INTO sessions (token_hash, user_id, expires_at)
            VALUES ($1, $2, $3)
            """,
            token_hash,
            user_id,
            expires_at,
        )
    return raw_token


async def get_session_user(pool: PoolOrConn, raw_token: str) -> User | None:
    """Look up an active, non-disabled user for a session cookie token."""
    token_hash = hash_session_token(raw_token)
    async with acquire_conn(pool) as conn:
        row = await conn.fetchrow("SELECT * FROM auth_lookup_session($1)", token_hash)
    if row is None or bool(row["disabled"]):
        return None
    return _record_to_user(row)


async def delete_session(pool: PoolOrConn, raw_token: str) -> None:
    """Invalidate a session by raw token."""
    token_hash = hash_session_token(raw_token)
    async with acquire_conn(pool) as conn:
        await conn.execute("SELECT auth_delete_session($1)", token_hash)


async def export_user_data(conn: asyncpg.Connection, user: User) -> dict[str, Any]:
    """Export all user-owned data while running under user_tx RLS."""
    tasks = await conn.fetch(
        """
        SELECT id, goal, status, last_seq, parent_id, role, created_at
        FROM tasks WHERE user_id = $1 ORDER BY created_at ASC
        """,
        user.id,
    )
    events = await conn.fetch(
        """
        SELECT e.task_id, e.seq, e.type, e.payload, e.ts
        FROM events e
        JOIN tasks t ON t.id = e.task_id
        WHERE t.user_id = $1
        ORDER BY e.task_id, e.seq ASC
        """,
        user.id,
    )
    memories = await conn.fetch(
        """
        SELECT id, text, source_task_id, created_at
        FROM memories WHERE user_id = $1 ORDER BY created_at ASC
        """,
        user.id,
    )
    artifacts = await conn.fetch(
        """
        SELECT a.id, a.task_id, a.name, a.mime, a.size, a.sha256, a.created_at
        FROM artifacts a
        JOIN tasks t ON t.id = a.task_id
        WHERE t.user_id = $1
        ORDER BY a.created_at ASC
        """,
        user.id,
    )
    ledger = await conn.fetch(
        """
        SELECT id, delta, kind, ref, ts
        FROM ledger WHERE user_id = $1 ORDER BY ts ASC
        """,
        user.id,
    )
    balance = await conn.fetchval(
        "SELECT credits FROM balances WHERE user_id = $1",
        user.id,
    )
    return {
        "user": {
            "id": str(user.id),
            "email": user.email,
            "role": user.role,
            "created_at": user.created_at.isoformat(),
        },
        "balance_credits": int(balance or 0),
        "tasks": [dict(r) for r in tasks],
        "events": [dict(r) for r in events],
        "memories": [dict(r) for r in memories],
        "artifacts": [dict(r) for r in artifacts],
        "ledger": [dict(r) for r in ledger],
    }


def _unlink_files(paths: list[Path]) -> None:
    for path in paths:
        path.unlink(missing_ok=True)


def _remove_empty_dir(path: Path) -> None:
    try:
        path.rmdir()
    except OSError:
        pass


async def delete_account(
    pool: PoolOrConn,
    data_dir: Path,
    user_id: UUID,
    *,
    session_token_hash: str,
    blob_store: BlobStore | None = None,
    destroy_task_resources: Callable[[UUID], Awaitable[None]] | None = None,
) -> None:
    """Verify active session, destroy task volumes/containers, anonymize DB, and purge blobs."""
    token_hash = session_token_hash.strip()
    if not token_hash:
        raise Forbidden("Active session required for account deletion")

    task_ids: list[UUID] = []
    artifact_keys: list[str] = []
    async with user_tx(pool, user_id) as conn:
        session_row = await conn.fetchrow("SELECT * FROM auth_lookup_session($1)", token_hash)
        if session_row is None or bool(session_row["disabled"]) or session_row["id"] != user_id:
            raise Forbidden("Active session does not match user")

        task_rows = await conn.fetch(
            "SELECT id FROM tasks WHERE user_id = $1",
            user_id,
        )
        task_ids = [r["id"] for r in task_rows]
        art_rows = await conn.fetch(
            """
            SELECT a.id FROM artifacts a
            JOIN tasks t ON t.id = a.task_id
            WHERE t.user_id = $1
            """,
            user_id,
        )
        for r in art_rows:
            artifact_keys.append(artifacts_store.artifact_key(r["id"]))

    if destroy_task_resources is not None:
        for tid in task_ids:
            await destroy_task_resources(tid)

    async with user_tx(pool, user_id) as conn:
        await conn.execute("SELECT account_anonymize_user($1, $2)", user_id, token_hash)

    store: BlobStore = (
        blob_store if blob_store is not None else artifacts_store.LocalBlobStore(data_dir)
    )
    for key in artifact_keys:
        await store.delete(key)
    for tid in task_ids:
        await store.delete(artifacts_store.screen_key(tid))
        legacy_screen = data_dir / str(tid) / "screen.jpg"
        legacy_screen.unlink(missing_ok=True)
        _remove_empty_dir(data_dir / "screens" / str(tid))
        _remove_empty_dir(data_dir / str(tid))
