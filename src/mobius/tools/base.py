"""Tool base protocol, ToolContext, ToolOutput, and truncation helper."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

import asyncpg
import httpx
from pydantic import BaseModel

from mobius.browser.client import BrowserClient
from mobius.config import Settings
from mobius.sandbox.docker import Sandbox
from mobius.types import ToolSpec


@dataclass
class ToolContext:
    task_id: UUID
    sandbox: Sandbox
    pool: asyncpg.Pool
    http: httpx.AsyncClient
    settings: Settings
    browser: BrowserClient | None = None
    user_id: UUID | None = None
    owner: str | None = None
    allowed_tools: set[str] | None = None
    allow_write_browser: bool = False


@dataclass
class ToolOutput:
    content: str
    is_error: bool = False


class Tool(Protocol):
    spec: ToolSpec
    idempotent: bool
    Args: type[BaseModel]

    async def run(self, ctx: ToolContext, args: Any) -> ToolOutput: ...


def truncate(text: str, limit: int = 30000) -> str:
    """Truncate text keeping 2/3 head and 1/3 tail, noting omitted character count."""
    if len(text) <= limit:
        return text
    head_len = (limit * 2) // 3
    tail_len = limit - head_len
    omitted = len(text) - head_len - tail_len
    marker = f"\n\n... [{omitted} chars truncated] ...\n\n"
    return text[:head_len] + marker + (text[-tail_len:] if tail_len > 0 else "")
