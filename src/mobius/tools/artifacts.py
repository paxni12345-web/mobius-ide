"""Artifact generation and delivery tools (spec 13)."""

from __future__ import annotations

import base64
import json
from typing import Any, Literal

from pydantic import BaseModel, Field

from mobius.store import artifacts as artifacts_store
from mobius.store import events as events_store
from mobius.tools.base import ToolContext, ToolOutput
from mobius.types import ToolSpec


async def _record_artifact(
    ctx: ToolContext,
    name: str,
    data: bytes,
    mime: str | None = None,
) -> ToolOutput:
    artifact = await artifacts_store.save(
        ctx.pool,
        ctx.settings.data_dir,
        ctx.task_id,
        name,
        data,
        mime=mime,
        blob_store=artifacts_store.build_blob_store(ctx.settings, client=ctx.http),
    )
    async with ctx.pool.acquire() as conn, conn.transaction():
        await events_store.append(
            conn,
            ctx.task_id,
            "artifact_created",
            {
                "id": str(artifact.id),
                "name": artifact.name,
                "mime": artifact.mime,
                "size": artifact.size,
            },
            owner=ctx.owner,
        )
    return ToolOutput(
        content=json.dumps(
            {
                "artifact_id": str(artifact.id),
                "name": artifact.name,
                "mime": artifact.mime,
                "size": artifact.size,
            },
            ensure_ascii=False,
        )
    )


async def _run_render(ctx: ToolContext, script: str, payload: dict[str, Any]) -> tuple[bytes, str]:
    raw_in = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    res = await ctx.sandbox.exec(["python3", script], timeout_s=120, stdin=raw_in)
    if res.exit_code != 0 or res.timed_out:
        raise RuntimeError(f"Renderer {script} failed: {res.stderr.strip() or res.stdout.strip()}")
    decoded = json.loads(res.stdout)
    return base64.b64decode(decoded["data_b64"]), str(decoded["mime"])


class MakeDocumentArgs(BaseModel):
    name: str = Field(min_length=1)
    markdown: str
    format: Literal["docx", "pdf"]


class MakeDocumentTool:
    spec = ToolSpec(
        name="make_document",
        description="Render markdown into a DOCX or PDF artifact with Thai font support.",
        input_schema={},
    )
    idempotent = False
    Args = MakeDocumentArgs

    async def run(self, ctx: ToolContext, args: MakeDocumentArgs) -> ToolOutput:
        data, mime = await _run_render(
            ctx,
            "/opt/render/document.py",
            {"markdown": args.markdown, "format": args.format},
        )
        fname = (
            args.name
            if args.name.lower().endswith(f".{args.format}")
            else f"{args.name}.{args.format}"
        )
        return await _record_artifact(ctx, fname, data, mime=mime)


class SlideSpec(BaseModel):
    title: str
    bullets: list[str] = Field(default_factory=list)
    notes: str = ""
    image_path: str | None = None


class MakeSlidesArgs(BaseModel):
    name: str = Field(min_length=1)
    slides: list[SlideSpec] = Field(min_length=1, max_length=40)


class MakeSlidesTool:
    spec = ToolSpec(
        name="make_slides",
        description="Render 1-40 slides into a PPTX artifact with Thai font support.",
        input_schema={},
    )
    idempotent = False
    Args = MakeSlidesArgs

    async def run(self, ctx: ToolContext, args: MakeSlidesArgs) -> ToolOutput:
        data, mime = await _run_render(
            ctx,
            "/opt/render/slides.py",
            {"slides": [s.model_dump() for s in args.slides]},
        )
        fname = args.name if args.name.lower().endswith(".pptx") else f"{args.name}.pptx"
        return await _record_artifact(ctx, fname, data, mime=mime)


class SheetSpec(BaseModel):
    name: str = Field(min_length=1)
    rows: list[list[Any]] = Field(default_factory=list)
    header_bold: bool = True


class MakeSheetArgs(BaseModel):
    name: str = Field(min_length=1)
    sheets: list[SheetSpec] = Field(min_length=1, max_length=20)


class MakeSheetTool:
    spec = ToolSpec(
        name="make_sheet",
        description=(
            "Render sheets into an XLSX artifact. Strings starting with '=' are stored as literal "
            'text unless wrapped as {"formula": "=..."}.'
        ),
        input_schema={},
    )
    idempotent = False
    Args = MakeSheetArgs

    async def run(self, ctx: ToolContext, args: MakeSheetArgs) -> ToolOutput:
        data, mime = await _run_render(
            ctx,
            "/opt/render/sheet.py",
            {"sheets": [s.model_dump() for s in args.sheets]},
        )
        fname = args.name if args.name.lower().endswith(".xlsx") else f"{args.name}.xlsx"
        return await _record_artifact(ctx, fname, data, mime=mime)


class DeliverArgs(BaseModel):
    path: str = Field(min_length=1)
    name: str = Field(min_length=1)


class DeliverTool:
    spec = ToolSpec(
        name="deliver",
        description="Deliver an existing file under /workspace as a downloadable task artifact.",
        input_schema={},
    )
    idempotent = False
    Args = DeliverArgs

    async def run(self, ctx: ToolContext, args: DeliverArgs) -> ToolOutput:
        data = await ctx.sandbox.read_file(args.path)
        return await _record_artifact(ctx, args.name, data)


def artifact_tools() -> list[Any]:
    return [MakeDocumentTool(), MakeSlidesTool(), MakeSheetTool(), DeliverTool()]
