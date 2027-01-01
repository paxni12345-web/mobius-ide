"""asyncpg pool creation, JSONB codec setup, migrations, and RLS transactions."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

import asyncpg

type PoolOrConn = asyncpg.Pool | asyncpg.Connection
_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


async def _init_connection(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec(
        "jsonb",
        encoder=lambda v: json.dumps(v, ensure_ascii=False, default=str),
        decoder=json.loads,
        schema="pg_catalog",
    )


async def create_pool(url: str, *, min_size: int = 1, max_size: int = 10) -> asyncpg.Pool:
    """Create an asyncpg pool configured with a JSONB codec."""
    pool: asyncpg.Pool = await asyncpg.create_pool(
        url,
        min_size=min_size,
        max_size=max_size,
        init=_init_connection,
    )
    return pool


async def create_connection(url: str) -> asyncpg.Connection:
    """Open a standalone asyncpg connection (used by LISTEN/NOTIFY)."""
    conn: asyncpg.Connection = await asyncpg.connect(url)
    await _init_connection(conn)
    return conn


def find_repo_dir(rel_path: str) -> Path | None:
    """Locate a repository directory across cwd, editable checkout, and Docker /app."""
    candidates = (
        Path.cwd() / rel_path,
        Path(__file__).resolve().parents[3] / rel_path,
        Path("/app") / rel_path,
    )
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return None


def _list_sql_files(migrations_dir: Path) -> list[tuple[str, str]]:
    return [(f.name, f.read_text(encoding="utf-8")) for f in sorted(migrations_dir.glob("*.sql"))]


async def migrate(pool: asyncpg.Pool, migrations_dir: Path) -> list[str]:
    """Run each unapplied .sql file in sorted order inside its own transaction."""
    applied: list[str] = []
    sql_files = await asyncio.to_thread(_list_sql_files, migrations_dir)
    async with pool.acquire() as conn:
        await conn.execute("SELECT pg_advisory_lock(842901371)")
        try:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                  name text PRIMARY KEY,
                  applied_at timestamptz NOT NULL DEFAULT now()
                )
                """
            )
            rows = await conn.fetch("SELECT name FROM schema_migrations")
            done = {str(r["name"]) for r in rows}
            for name, sql in sql_files:
                if name in done:
                    continue
                async with conn.transaction():
                    await conn.execute(sql)
                    await conn.execute(
                        "INSERT INTO schema_migrations (name) VALUES ($1)",
                        name,
                    )
                applied.append(name)
        finally:
            await conn.execute("SELECT pg_advisory_unlock(842901371)")
    return applied


@asynccontextmanager
async def user_tx(pool: PoolOrConn, user_id: UUID) -> AsyncIterator[asyncpg.Connection]:
    """Acquire a transaction scoped to app.user_id so PostgreSQL RLS is enforced."""
    if isinstance(pool, asyncpg.Pool):
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "SELECT set_config('app.user_id', $1, true)",
                str(user_id),
            )
            yield conn
    else:
        async with pool.transaction():
            await pool.execute(
                "SELECT set_config('app.user_id', $1, true)",
                str(user_id),
            )
            yield pool


@asynccontextmanager
async def maybe_tx(pool: PoolOrConn) -> AsyncIterator[asyncpg.Connection]:
    """Run inside a transaction on either a Pool or an existing Connection."""
    if isinstance(pool, asyncpg.Pool):
        async with pool.acquire() as conn, conn.transaction():
            yield conn
    else:
        async with pool.transaction():
            yield pool


@asynccontextmanager
async def acquire_conn(pool: PoolOrConn) -> AsyncIterator[asyncpg.Connection]:
    """Yield an asyncpg connection from either a Pool or an existing Connection."""
    if isinstance(pool, asyncpg.Pool):
        async with pool.acquire() as conn:
            yield conn
    else:
        yield pool


def _quote_ident(ident: str) -> str:
    if not _IDENT_RE.match(ident):
        raise ValueError(f"Unsafe SQL identifier: {ident}")
    return ident


def _quote_literal(value: str) -> str:
    escaped = value.replace("'", "''")
    return f"'{escaped}'"


async def setup_roles(
    pool: asyncpg.Pool,
    *,
    api_role: str = "mobius_api",
    api_password: str,
    worker_role: str = "mobius_worker",
    worker_password: str,
) -> None:
    """Create/update non-owner NOBYPASSRLS API role and separate worker role."""
    api = _quote_ident(api_role)
    worker = _quote_ident(worker_role)
    api_pw = _quote_literal(api_password)
    worker_pw = _quote_literal(worker_password)
    async with pool.acquire() as conn:
        await conn.execute(
            f"""
            DO $$
            BEGIN
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{api}') THEN
                CREATE ROLE {api} LOGIN PASSWORD {api_pw}
                  NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
              ELSE
                ALTER ROLE {api} WITH LOGIN PASSWORD {api_pw}
                  NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
              END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{worker}') THEN
                CREATE ROLE {worker} LOGIN PASSWORD {worker_pw}
                  NOSUPERUSER NOCREATEDB NOCREATEROLE BYPASSRLS;
              ELSE
                ALTER ROLE {worker} WITH LOGIN PASSWORD {worker_pw}
                  NOSUPERUSER NOCREATEDB NOCREATEROLE BYPASSRLS;
              END IF;
            END
            $$;
            """  # noqa: S608
        )
        await conn.execute(f"GRANT USAGE ON SCHEMA public TO {api}, {worker}")
        await conn.execute(
            f"""
            GRANT SELECT, INSERT, UPDATE, DELETE ON
              tasks, events, tool_calls, artifacts, memories, ledger, balances, reservations
            TO {api}, {worker}
            """
        )
        await conn.execute(f"GRANT SELECT, INSERT, DELETE ON sessions TO {api}, {worker}")
        await conn.execute(f"GRANT SELECT ON users TO {api}")
        await conn.execute(f"GRANT SELECT, INSERT, UPDATE ON users TO {worker}")
        await conn.execute(f"GRANT SELECT, INSERT ON audit_log TO {api}, {worker}")
        await conn.execute(f"GRANT SELECT ON system_flags TO {api}")
        await conn.execute(f"GRANT SELECT, INSERT, UPDATE ON system_flags TO {worker}")
        await conn.execute(
            f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {api}, {worker}"
        )
        await conn.execute(
            f"""
            GRANT EXECUTE ON FUNCTION
              mobius_current_user_id(),
              auth_lookup_session(text),
              auth_upsert_google_user(uuid, text, text),
              auth_delete_session(text),
              webhook_apply_credit(uuid, bigint, text, text),
              account_anonymize_user(uuid)
            TO {api}, {worker}
            """
        )


def row_to_dict(row: asyncpg.Record) -> dict[str, Any]:
    """Convert an asyncpg Record to a plain dict."""
    return dict(row)
