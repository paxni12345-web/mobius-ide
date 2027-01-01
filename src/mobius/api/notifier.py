"""PostgreSQL LISTEN/NOTIFY fan-out with automatic reconnect (spec 08)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from uuid import UUID

import asyncpg

from mobius.store import db

logger = logging.getLogger(__name__)


class Notifier:
    """Maintains a dedicated LISTEN events connection and wakes per-task asyncio.Events."""

    def __init__(self, database_url: str) -> None:
        self._database_url = database_url
        self._subscribers: dict[str, set[asyncio.Event]] = {}
        self._conn: asyncpg.Connection | None = None
        self._runner: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._connected = asyncio.Event()

    async def start(self) -> None:
        self._stop.clear()
        self._runner = asyncio.create_task(self._loop())
        try:
            await asyncio.wait_for(self._connected.wait(), timeout=5.0)
        except TimeoutError:
            logger.warning("Notifier initial connect still retrying in background")

    async def stop(self) -> None:
        self._stop.set()
        if self._conn is not None and not self._conn.is_closed():
            with contextlib.suppress(Exception):
                await self._conn.close()
        if self._runner is not None:
            self._runner.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._runner
        self._wake_all()

    def subscribe(self, task_id: UUID) -> asyncio.Event:
        ev = asyncio.Event()
        self._subscribers.setdefault(str(task_id), set()).add(ev)
        return ev

    def unsubscribe(self, task_id: UUID, ev: asyncio.Event) -> None:
        key = str(task_id)
        subs = self._subscribers.get(key)
        if not subs:
            return
        subs.discard(ev)
        if not subs:
            del self._subscribers[key]

    def _on_notify(
        self,
        _conn: asyncpg.Connection,
        _pid: int,
        _channel: str,
        payload: str,
    ) -> None:
        subs = self._subscribers.get(payload)
        if subs:
            for ev in list(subs):
                ev.set()

    def _wake_all(self) -> None:
        for subs in list(self._subscribers.values()):
            for ev in list(subs):
                ev.set()

    async def force_disconnect(self) -> None:
        """Close the underlying LISTEN connection (used by reconnect tests)."""
        if self._conn is not None and not self._conn.is_closed():
            await self._conn.close()

    async def _loop(self) -> None:
        delay = 0.2
        while not self._stop.is_set():
            conn: asyncpg.Connection | None = None
            try:
                conn = await db.create_connection(self._database_url)
                self._conn = conn
                await conn.add_listener("events", self._on_notify)
                self._connected.set()
                # Wake subscribers on (re)connect so missed notifications are read from DB.
                self._wake_all()
                delay = 0.2
                while not self._stop.is_set() and not conn.is_closed():
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._stop.wait(), timeout=0.5)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Notifier LISTEN connection error: %s", exc)
            finally:
                self._connected.clear()
                if conn is not None and not conn.is_closed():
                    with contextlib.suppress(Exception):
                        await conn.close()
                self._conn = None
                self._wake_all()
            if not self._stop.is_set():
                await asyncio.sleep(delay)
                delay = min(delay * 2.0, 5.0)
