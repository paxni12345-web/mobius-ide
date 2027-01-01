"""Shared pytest fixtures: real PostgreSQL 16, RLS roles, ScriptedProvider, fake sandbox/browser."""

from __future__ import annotations

import hashlib
import os
import posixpath
from pathlib import Path
from typing import Any
from uuid import UUID

import asyncpg
import pytest_asyncio
from pydantic import SecretStr

from mobius.config import Settings
from mobius.errors import SandboxError, ToolInputError
from mobius.sandbox.docker import WORKSPACE_ROOT, ExecResult, resolve_workspace_path
from mobius.store import db
from mobius.store import users as users_store
from mobius.types import LLMResponse, Message, TextBlock, ToolSpec, Usage, User

ADMIN_DB_URL = os.environ.get(
    "MOBIUS_TEST_DATABASE_URL",
    "postgresql://postgres:postgres@127.0.0.1:55432/mobius_test",
)
API_DB_URL = "postgresql://mobius_api:test_api_pw@127.0.0.1:55432/mobius_test"
WORKER_DB_URL = "postgresql://mobius_worker:test_worker_pw@127.0.0.1:55432/mobius_test"
WEBHOOK_DB_URL = "postgresql://mobius_webhook:test_webhook_pw@127.0.0.1:55432/mobius_test"
MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"


class ScriptedProvider:
    """Fake LLM provider returning scripted responses or raising scripted exceptions."""

    def __init__(
        self,
        script: list[LLMResponse | Exception],
        name: str = "scripted",
        model: str = "test-model",
    ) -> None:
        self.name = name
        self.model = model
        self._script = list(script)
        self.calls: list[dict[str, Any]] = []

    async def complete(
        self,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
        max_tokens: int,
    ) -> LLMResponse:
        self.calls.append(
            {
                "system": system,
                "messages": messages,
                "tools": tools,
                "max_tokens": max_tokens,
            }
        )
        if not self._script:
            return LLMResponse(
                blocks=[TextBlock(text='{"passed": true, "problems": []}')],
                stop="end",
                usage=Usage(input_tokens=10, output_tokens=5),
            )
        nxt = self._script.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


class FakeSandbox:
    """In-memory /workspace sandbox honoring resolve(), symlink checks, and atomic writes."""

    def __init__(self, task_id: UUID) -> None:
        self.task_id = task_id
        self.files: dict[str, bytes] = {}
        self.symlinks: dict[str, str] = {}
        self.commands: list[list[str]] = []
        self.exec_handler: Any = None
        self.destroyed: bool = False
        self.volume_removed: bool = False

    def resolve(self, path: str) -> str:
        return resolve_workspace_path(path)

    async def ensure(self) -> None:
        return None

    async def resolve_realpath(self, path: str) -> str:
        norm = self.resolve(path)
        current = norm
        for _ in range(8):
            matched = False
            # Resolve exact path or any symlinked ancestor directory under /workspace.
            parts = current.split("/")
            for i in range(len(parts), 1, -1):
                prefix = "/".join(parts[:i])
                if prefix in self.symlinks:
                    suffix = "/".join(parts[i:])
                    link_target = self.symlinks[prefix]
                    if link_target.startswith("/"):
                        current = posixpath.normpath(
                            f"{link_target}/{suffix}" if suffix else link_target
                        )
                    else:
                        parent = posixpath.dirname(prefix)
                        base = posixpath.normpath(posixpath.join(parent, link_target))
                        current = posixpath.normpath(f"{base}/{suffix}" if suffix else base)
                    matched = True
                    break
            if not matched:
                break
        if current != WORKSPACE_ROOT and not current.startswith(WORKSPACE_ROOT + "/"):
            raise ToolInputError(f"Symlink escapes /workspace: {path}")
        return current

    async def _check_realpath(self, path: str) -> str:
        return await self.resolve_realpath(path)

    async def read_file(self, path: str) -> bytes:
        real = await self._check_realpath(path)
        if real not in self.files:
            raise SandboxError(f"File not found: {path}")
        return self.files[real]

    async def write_file(self, path: str, data: bytes) -> None:
        real = await self._check_realpath(path)
        self.files[real] = data

    async def exec(
        self,
        argv: list[str],
        timeout_s: int = 120,
        stdin: bytes | None = None,
    ) -> ExecResult:
        self.commands.append(list(argv))
        if self.exec_handler is not None:
            res: ExecResult = await self.exec_handler(argv, timeout_s, stdin)
            return res
        if argv and argv[0] == "bash" and len(argv) >= 3:
            cmd = argv[2]
            if "exit 1" in cmd or "false" == cmd.strip():
                return ExecResult(exit_code=1, stdout="", stderr="failed", timed_out=False)
            if "sleep" in cmd and timeout_s <= 2:
                return ExecResult(exit_code=124, stdout="", stderr="", timed_out=True)
            return ExecResult(exit_code=0, stdout="ok\n", stderr="", timed_out=False)
        if argv and argv[0] == "realpath" and len(argv) >= 4:
            target = argv[3]
            real = await self._check_realpath(target)
            return ExecResult(exit_code=0, stdout=real + "\n", stderr="", timed_out=False)
        return ExecResult(exit_code=0, stdout="[]\n", stderr="", timed_out=False)

    async def destroy(self, remove_volume: bool = False) -> None:
        self.destroyed = True
        if remove_volume:
            self.volume_removed = True
        return None


class FakeBrowser:
    """In-memory browser stub for testing approval flows, URL change checks, and takeover."""

    def __init__(self, task_id: UUID) -> None:
        self.task_id = task_id
        self.url = "https://shop.example.com/checkout"
        self.elements: list[dict[str, Any]] = [
            {
                "ref": "s1_e1",
                "role": "button",
                "name": "ชำระเงิน",
                "value": "",
                "href": "",
            },
            {
                "ref": "s1_e2",
                "role": "link",
                "name": "ดูรายละเอียด",
                "value": "",
                "href": "https://shop.example.com/info",
            },
        ]
        self.calls: list[dict[str, Any]] = []
        self.destroyed: bool = False

    async def ensure(self) -> None:
        return None

    async def call(
        self,
        action: str,
        args: dict[str, Any] | None = None,
        *,
        allow_write: bool = False,
    ) -> dict[str, Any]:
        self.calls.append({"action": action, "args": args or {}, "allow_write": allow_write})
        if action == "open" and args:
            self.url = str(args.get("url", self.url))
        return {
            "url": self.url,
            "title": "Test Page",
            "text": "Sample page",
            "viewport": {"width": 1280, "height": 800},
            "elements": list(self.elements),
            "blocked": [],
        }

    async def screenshot(self) -> bytes:
        return b"\xff\xd8\xff\xe0FAKEJPEG"

    async def destroy(self) -> None:
        self.destroyed = True
        return None


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "database_url": ADMIN_DB_URL,
        "api_database_url": API_DB_URL,
        "worker_database_url": WORKER_DB_URL,
        "webhook_database_url": WEBHOOK_DB_URL,
        "primary_provider": "anthropic",
        "anthropic_api_key": SecretStr("sk-ant-test-secret-123456"),
        "anthropic_model": "claude-sonnet-4-test",
        "sandbox_token": SecretStr("test-sandbox-token"),
        "data_dir": tmp_path / "data",
        "public_url": "http://testserver",
        "cookie_secure": False,
        "session_secret": SecretStr("test-session-secret"),
        "stripe_secret_key": SecretStr("sk_test_1234567890"),
        "stripe_webhook_secret": SecretStr("whsec_testsecret123456"),
        "credit_packs": {"price_starter": 10000},
        "model_prices": {"test-model": {"input_per_1k": 10, "output_per_1k": 20}},
        "max_concurrent_tasks_per_user": 10,
        "rate_limit_per_minute": 30,
        "daily_credit_cap": 0,
        "web_search_credit_cost": 5,
        "sandbox_minute_credit_cost": 1,
        "browser_trusted_domains": [],
    }
    defaults.update(overrides)
    return Settings(**defaults)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest_asyncio.fixture
async def pg_pools() -> Any:
    """Provide migrated Postgres 16 admin, api (NOBYPASSRLS), and worker pools."""
    admin_pool = await db.create_pool(ADMIN_DB_URL, min_size=1, max_size=15)
    await db.migrate(admin_pool, MIGRATIONS_DIR)
    await db.setup_roles(
        admin_pool,
        api_role="mobius_api",
        api_password="test_api_pw",
        worker_role="mobius_worker",
        worker_password="test_worker_pw",
        webhook_role="mobius_webhook",
        webhook_password="test_webhook_pw",
    )
    api_pool = await db.create_pool(API_DB_URL, min_size=1, max_size=10)
    worker_pool = await db.create_pool(WORKER_DB_URL, min_size=1, max_size=15)

    # Clean mutable tables before each test (preserve append-only audit_log if needed via TRUNCATE).
    async with admin_pool.acquire() as conn:
        await conn.execute(
            """
            TRUNCATE TABLE
              reservations, tool_calls, events, artifacts, memories,
              tasks, sessions, balances, ledger, system_flags, users
            CASCADE
            """
        )

    yield admin_pool, api_pool, worker_pool

    await api_pool.close()
    await worker_pool.close()
    await admin_pool.close()


async def create_user_with_session(
    api_pool: asyncpg.Pool,
    admin_pool: asyncpg.Pool,
    sub: str,
    email: str,
    *,
    credits: int = 100000,
    role: str = "user",
) -> tuple[User, str]:
    user = await users_store.upsert_google_user(api_pool, sub, email)
    async with admin_pool.acquire() as conn:
        if role != "user":
            await conn.execute("UPDATE users SET role = $2 WHERE id = $1", user.id, role)
            user = user.model_copy(update={"role": role})
        await conn.execute(
            """
            INSERT INTO balances (user_id, credits) VALUES ($1, $2)
            ON CONFLICT (user_id) DO UPDATE SET credits = EXCLUDED.credits
            """,
            user.id,
            credits,
        )
    token = await users_store.create_session(api_pool, user.id)
    return user, token
