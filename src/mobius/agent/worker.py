"""Concurrent worker loop with heartbeats, leases, reaper, and SIGTERM (specs 07, 14, 22)."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
from pathlib import Path
from uuid import uuid4

import asyncpg
import httpx

from mobius.agent import children
from mobius.agent.runner import Runner
from mobius.config import Settings, load_settings
from mobius.errors import Conflict, LeaseLost
from mobius.llm.anthropic import AnthropicProvider
from mobius.llm.base import LLMProvider
from mobius.llm.openai_compat import OpenAIProvider
from mobius.llm.router import Router
from mobius.logging import configure_logging, current_task_id, redact_secrets, register_secrets
from mobius.store import budget as budget_store
from mobius.store import db
from mobius.store import tasks as tasks_store
from mobius.tools import build_default_registry
from mobius.types import Task, TaskStatus

logger = logging.getLogger(__name__)


def _build_provider(name: str, settings: Settings, http: httpx.AsyncClient) -> LLMProvider:
    if name == "anthropic":
        assert settings.anthropic_api_key is not None
        return AnthropicProvider(
            api_key=settings.anthropic_api_key.get_secret_value(),
            model=settings.anthropic_model,
            client=http,
        )
    assert settings.openai_api_key is not None
    return OpenAIProvider(
        api_key=settings.openai_api_key.get_secret_value(),
        model=settings.openai_model,
        base_url=settings.openai_base_url,
        client=http,
    )


async def _heartbeat_loop(
    pool: asyncpg.Pool,
    task_id: object,
    owner: str,
    lease_s: int,
    run_task: asyncio.Task[None],
) -> None:
    interval = max(1.0, lease_s / 3.0)
    while not run_task.done():
        await asyncio.sleep(interval)
        if run_task.done():
            break
        try:
            ok = await tasks_store.renew(pool, task_id, owner, lease_s)  # type: ignore[arg-type]
        except Exception:
            logger.exception("Heartbeat renew failed", extra={"task_id": str(task_id)})
            run_task.cancel()
            return
        if not ok:
            logger.info(
                "Lease renew returned False; cancelling task", extra={"task_id": str(task_id)}
            )
            run_task.cancel()
            return


async def _execute_claimed_task(
    pool: asyncpg.Pool,
    runner: Runner,
    task: Task,
    owner: str,
    lease_s: int,
    secret_values: tuple[str, ...],
) -> None:
    tok = current_task_id.set(str(task.id))
    run_coro = asyncio.create_task(runner.run(task))
    hb_task = asyncio.create_task(_heartbeat_loop(pool, task.id, owner, lease_s, run_coro))
    try:
        await run_coro
    except asyncio.CancelledError:
        logger.info("Task coroutine cancelled (lease lost or shutdown)")
    except (LeaseLost, Conflict):
        logger.info("Stopped task silently due to lease loss or status conflict")
    except Exception as exc:
        safe_reason = redact_secrets(f"{type(exc).__name__}: {exc}", secret_values)[:500]
        logger.error("Task failed: %s", safe_reason)
        try:
            async with pool.acquire() as conn, conn.transaction():
                await tasks_store.set_status(
                    conn, task.id, TaskStatus.FAILED, safe_reason, owner=owner
                )
            if task.parent_id is not None:
                refreshed = await tasks_store.get(pool, task.id)
                await children.on_child_terminal(pool, refreshed)
        except (LeaseLost, Conflict):
            logger.info("Lease lost while recording FAILED status")
    finally:
        hb_task.cancel()
        current_task_id.reset(tok)


async def run_worker(settings: Settings, *, owner: str | None = None) -> None:
    """Run the worker loop until SIGTERM/SIGINT."""
    secret_values = settings.secret_values()
    register_secrets(secret_values)
    worker_owner = owner or f"{socket.gethostname()}-{os.getpid()}-{uuid4().hex[:8]}"

    db_url = settings.worker_database_url or settings.database_url
    pool = await db.create_pool(
        db_url, min_size=1, max_size=max(10, settings.worker_concurrency * 3)
    )
    migrations_dir = await asyncio.to_thread(
        lambda: Path(__file__).resolve().parents[3] / "migrations"
    )
    if await asyncio.to_thread(migrations_dir.is_dir) and not settings.worker_database_url:
        await db.migrate(pool, migrations_dir)

    http = httpx.AsyncClient(timeout=300.0)
    sandbox_http = httpx.AsyncClient(timeout=660.0, verify=settings.sandbox_tls_ca or True)
    primary = _build_provider(settings.primary_provider, settings, http)
    fallback = (
        _build_provider(settings.fallback_provider, settings, http)
        if settings.fallback_provider is not None
        else None
    )
    router = Router(primary, fallback)
    registry = build_default_registry()
    runner = Runner(
        pool,
        router,
        registry,
        settings,
        worker_owner,
        http=http,
        sandbox_http=sandbox_http,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    active: set[asyncio.Task[None]] = set()
    last_reap = 0.0

    try:
        while not stop_event.is_set():
            now = loop.time()
            if now - last_reap >= 60.0:
                last_reap = now
                try:
                    await budget_store.reap_expired_reservations(pool)
                except Exception:
                    logger.exception("Expired reservation reaper error")

            active = {t for t in active if not t.done()}
            if len(active) >= settings.worker_concurrency:
                await asyncio.sleep(0.5)
                continue

            claimed = await tasks_store.claim(pool, worker_owner, settings.lease_seconds)
            if claimed is None:
                await asyncio.sleep(1.0)
                continue

            t = asyncio.create_task(
                _execute_claimed_task(
                    pool,
                    runner,
                    claimed,
                    worker_owner,
                    settings.lease_seconds,
                    secret_values,
                )
            )
            active.add(t)
    finally:
        # On SIGTERM, stop claiming new tasks and let active leases expire cleanly.
        for t in active:
            t.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
        await sandbox_http.aclose()
        await http.aclose()
        await pool.close()


async def main() -> None:
    configure_logging()
    settings = load_settings()
    await run_worker(settings)


if __name__ == "__main__":
    asyncio.run(main())
