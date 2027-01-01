"""asyncpg pool creation, JSONB codec setup, migrations, and RLS transactions."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse
from uuid import UUID

import asyncpg

from mobius.errors import ConfigError

type PoolOrConn = asyncpg.Pool | asyncpg.Connection
_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
RLS_TABLES: tuple[str, ...] = (
    "tasks",
    "events",
    "tool_calls",
    "artifacts",
    "memories",
    "sessions",
    "ledger",
    "balances",
    "reservations",
)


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
    webhook_role: str = "mobius_webhook",
    webhook_password: str,
) -> None:
    """Create/update non-owner NOBYPASSRLS API role, worker role, and webhook-only role."""
    api = _quote_ident(api_role)
    worker = _quote_ident(worker_role)
    webhook = _quote_ident(webhook_role)
    api_pw = _quote_literal(api_password)
    worker_pw = _quote_literal(worker_password)
    webhook_pw = _quote_literal(webhook_password)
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
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{webhook}') THEN
                CREATE ROLE {webhook} LOGIN PASSWORD {webhook_pw}
                  NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
              ELSE
                ALTER ROLE {webhook} WITH LOGIN PASSWORD {webhook_pw}
                  NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
              END IF;
            END
            $$;
            """  # noqa: S608
        )
        # Ensure webhook holds zero direct table or sequence privileges.
        await conn.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {webhook}")
        await conn.execute(f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {webhook}")
        await conn.execute(f"GRANT USAGE ON SCHEMA public TO {api}, {worker}, {webhook}")
        await conn.execute(
            f"""
            GRANT SELECT, INSERT, UPDATE, DELETE ON
              tasks, events, tool_calls, artifacts, memories, ledger, balances, reservations
            TO {api}, {worker}
            """
        )
        await conn.execute(f"REVOKE SELECT, UPDATE, DELETE ON sessions FROM {api}")
        await conn.execute(f"GRANT INSERT ON sessions TO {api}")
        await conn.execute(f"GRANT SELECT, INSERT, DELETE ON sessions TO {worker}")
        await conn.execute(f"GRANT SELECT ON users TO {api}")
        await conn.execute(f"GRANT SELECT, INSERT, UPDATE ON users TO {worker}")
        await conn.execute(f"GRANT SELECT, INSERT ON audit_log TO {api}, {worker}")
        await conn.execute(f"GRANT SELECT ON system_flags TO {api}")
        await conn.execute(f"GRANT SELECT, INSERT, UPDATE ON system_flags TO {worker}")
        await conn.execute(
            f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {api}, {worker}"
        )
        await conn.execute(
            """
            REVOKE ALL ON FUNCTION
              auth_lookup_session(text),
              auth_upsert_google_user(uuid, text, text),
              auth_delete_session(text),
              webhook_apply_credit(uuid, bigint, text, text),
              account_anonymize_user(uuid, text)
            FROM PUBLIC
            """
        )
        await conn.execute(
            f"""
            REVOKE ALL ON FUNCTION
              webhook_apply_credit(uuid, bigint, text, text)
            FROM {api}
            """
        )
        await conn.execute(
            f"""
            REVOKE ALL ON FUNCTION
              auth_lookup_session(text),
              auth_upsert_google_user(uuid, text, text),
              auth_delete_session(text),
              webhook_apply_credit(uuid, bigint, text, text),
              account_anonymize_user(uuid, text)
            FROM {worker}
            """
        )
        await conn.execute(
            f"""
            REVOKE ALL ON FUNCTION
              auth_lookup_session(text),
              auth_upsert_google_user(uuid, text, text),
              auth_delete_session(text),
              account_anonymize_user(uuid, text)
            FROM {webhook}
            """
        )
        await conn.execute(
            f"""
            GRANT EXECUTE ON FUNCTION
              mobius_current_user_id(),
              auth_lookup_session(text),
              auth_upsert_google_user(uuid, text, text),
              auth_delete_session(text),
              account_anonymize_user(uuid, text)
            TO {api}
            """
        )
        await conn.execute(f"GRANT EXECUTE ON FUNCTION mobius_current_user_id() TO {worker}")
        await conn.execute(
            f"""
            GRANT EXECUTE ON FUNCTION
              webhook_apply_credit(uuid, bigint, text, text)
            TO {webhook}
            """
        )


async def verify_api_role_rls(pool: asyncpg.Pool, *, role_label: str = "API") -> None:
    """Fail closed if the connected role is superuser, BYPASSRLS, member of one, or table owner."""
    async with pool.acquire() as conn:
        role_row = await conn.fetchrow(
            """
            SELECT current_user AS rolname, r.rolsuper, r.rolbypassrls
            FROM pg_roles r
            WHERE r.rolname = current_user
            """
        )
        if role_row is None:
            raise ConfigError(f"{role_label} database role lookup failed")
        rolname = str(role_row["rolname"])
        if bool(role_row["rolsuper"]):
            raise ConfigError(
                f"{role_label} database role {rolname!r} is SUPERUSER and bypasses RLS"
            )
        if bool(role_row["rolbypassrls"]):
            raise ConfigError(
                f"{role_label} database role {rolname!r} has BYPASSRLS and bypasses RLS"
            )

        member_row = await conn.fetchrow(
            """
            SELECT rolname
            FROM pg_roles
            WHERE (rolsuper OR rolbypassrls)
              AND rolname <> current_user
              AND pg_has_role(current_user, oid, 'MEMBER')
            LIMIT 1
            """
        )
        if member_row is not None:
            raise ConfigError(
                f"{role_label} database role {rolname!r} is a member of privileged role "
                f"{str(member_row['rolname'])!r} and could escalate to bypass RLS"
            )

        owner_row = await conn.fetchrow(
            """
            SELECT tablename
            FROM pg_tables
            WHERE schemaname = 'public'
              AND tablename = ANY($1::text[])
              AND tableowner = current_user
            LIMIT 1
            """,
            list(RLS_TABLES),
        )
        if owner_row is not None:
            raise ConfigError(
                f"{role_label} database role {rolname!r} owns tenant table "
                f"{str(owner_row['tablename'])!r}; use a non-owner role"
            )


def _parse_role_credentials(url: str, env_name: str) -> tuple[str, str]:
    parsed = urlparse(url)
    user = unquote(parsed.username or "").strip()
    password = unquote(parsed.password or "")
    if not user or not password:
        raise ConfigError(f"{env_name} must include both username and password")
    _quote_ident(user)
    return user, password


async def bootstrap_database_from_env() -> None:
    """Apply migrations and provision least-privilege API, worker, and webhook roles from env."""
    admin_url = os.environ.get("MOBIUS_DATABASE_URL", "").strip()
    api_url = os.environ.get("MOBIUS_API_DATABASE_URL", "").strip()
    worker_url = os.environ.get("MOBIUS_WORKER_DATABASE_URL", "").strip()
    webhook_url = os.environ.get("MOBIUS_WEBHOOK_DATABASE_URL", "").strip()
    if not admin_url:
        raise ConfigError("MOBIUS_DATABASE_URL is required")
    api_role, api_password = _parse_role_credentials(api_url, "MOBIUS_API_DATABASE_URL")
    worker_role, worker_password = _parse_role_credentials(worker_url, "MOBIUS_WORKER_DATABASE_URL")
    webhook_role, webhook_password = _parse_role_credentials(
        webhook_url, "MOBIUS_WEBHOOK_DATABASE_URL"
    )

    migrations_dir = find_repo_dir("migrations")
    if migrations_dir is None:
        raise ConfigError("migrations directory not found")

    pool = await create_pool(admin_url, min_size=1, max_size=2)
    try:
        applied = await migrate(pool, migrations_dir)
        await setup_roles(
            pool,
            api_role=api_role,
            api_password=api_password,
            worker_role=worker_role,
            worker_password=worker_password,
            webhook_role=webhook_role,
            webhook_password=webhook_password,
        )
        print(
            f"Database bootstrapped: migrations_applied={len(applied)} "
            f"roles=({api_role},{worker_role},{webhook_role})"
        )
    finally:
        await pool.close()


def row_to_dict(row: asyncpg.Record) -> dict[str, Any]:
    """Convert an asyncpg Record to a plain dict."""
    return dict(row)


if __name__ == "__main__":
    asyncio.run(bootstrap_database_from_env())
