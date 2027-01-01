"""Browser tools returning snapshots, saving screenshots, and emitting screen_updated (spec 12)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from mobius.errors import SandboxError
from mobius.store import events as events_store
from mobius.tools.base import ToolContext, ToolOutput
from mobius.tools.web import wrap_untrusted
from mobius.types import ToolSpec


def _save_screen_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


async def _run_browser_action(
    ctx: ToolContext,
    action: str,
    args: dict[str, Any],
) -> ToolOutput:
    if ctx.browser is None:
        return ToolOutput(content="Browser client is not available", is_error=True)

    snapshot = await ctx.browser.call(action, args, allow_write=ctx.allow_write_browser)
    if "error" in snapshot:
        return ToolOutput(content=str(snapshot["error"]), is_error=True)

    url = str(snapshot.get("url", ""))
    try:
        jpeg = await ctx.browser.screenshot()
        screen_path = ctx.settings.data_dir / str(ctx.task_id) / "screen.jpg"
        await asyncio.to_thread(_save_screen_bytes, screen_path, jpeg)
    except SandboxError:
        pass

    async with ctx.pool.acquire() as conn, conn.transaction():
        await events_store.append(
            conn,
            ctx.task_id,
            "screen_updated",
            {"url": url},
            owner=ctx.owner,
        )

    payload = json.dumps(snapshot, ensure_ascii=False)
    return ToolOutput(content=wrap_untrusted(url or "browser", payload))


class BrowserOpenArgs(BaseModel):
    url: str = Field(min_length=1)


class BrowserOpenTool:
    spec = ToolSpec(
        name="browser_open",
        description="Open an http/https URL in the isolated browser and return a page snapshot.",
        input_schema={},
    )
    idempotent = True
    Args = BrowserOpenArgs

    async def run(self, ctx: ToolContext, args: BrowserOpenArgs) -> ToolOutput:
        if urlparse(args.url).scheme.lower() not in {"http", "https"}:
            return ToolOutput(content="Only http/https URLs are allowed", is_error=True)
        return await _run_browser_action(ctx, "open", {"url": args.url})


class BrowserSnapshotArgs(BaseModel):
    pass


class BrowserSnapshotTool:
    spec = ToolSpec(
        name="browser_snapshot",
        description="Capture current page snapshot and visible element refs.",
        input_schema={},
    )
    idempotent = True
    Args = BrowserSnapshotArgs

    async def run(self, ctx: ToolContext, _args: BrowserSnapshotArgs) -> ToolOutput:
        return await _run_browser_action(ctx, "snapshot", {})


class BrowserClickArgs(BaseModel):
    ref: str = Field(min_length=1)


class BrowserClickTool:
    spec = ToolSpec(
        name="browser_click",
        description="Click a visible element by ref from the latest snapshot.",
        input_schema={},
    )
    idempotent = False
    Args = BrowserClickArgs

    async def run(self, ctx: ToolContext, args: BrowserClickArgs) -> ToolOutput:
        return await _run_browser_action(ctx, "click", {"ref": args.ref})


class BrowserTypeArgs(BaseModel):
    ref: str = Field(min_length=1)
    text: str
    submit: bool = False


class BrowserTypeTool:
    spec = ToolSpec(
        name="browser_type",
        description=(
            "Type text into a visible input by ref (agent must never enter passwords/cards)."
        ),
        input_schema={},
    )
    idempotent = False
    Args = BrowserTypeArgs

    async def run(self, ctx: ToolContext, args: BrowserTypeArgs) -> ToolOutput:
        return await _run_browser_action(
            ctx,
            "type",
            {"ref": args.ref, "text": args.text, "submit": args.submit},
        )


class BrowserScrollArgs(BaseModel):
    direction: Literal["up", "down"]


class BrowserScrollTool:
    spec = ToolSpec(
        name="browser_scroll",
        description="Scroll the page up or down.",
        input_schema={},
    )
    idempotent = False
    Args = BrowserScrollArgs

    async def run(self, ctx: ToolContext, args: BrowserScrollArgs) -> ToolOutput:
        return await _run_browser_action(ctx, "scroll", {"direction": args.direction})


class BrowserBackArgs(BaseModel):
    pass


class BrowserBackTool:
    spec = ToolSpec(
        name="browser_back",
        description="Navigate back in browser history.",
        input_schema={},
    )
    idempotent = False
    Args = BrowserBackArgs

    async def run(self, ctx: ToolContext, _args: BrowserBackArgs) -> ToolOutput:
        return await _run_browser_action(ctx, "back", {})


def browser_tools() -> list[Any]:
    return [
        BrowserOpenTool(),
        BrowserSnapshotTool(),
        BrowserClickTool(),
        BrowserTypeTool(),
        BrowserScrollTool(),
        BrowserBackTool(),
    ]
