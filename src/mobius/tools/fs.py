"""Filesystem tools confined strictly to /workspace (spec 04)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from mobius.tools.base import ToolContext, ToolOutput, truncate
from mobius.types import ToolSpec


class FsListArgs(BaseModel):
    path: str = "."
    depth: int = Field(default=2, ge=1, le=5)


class FsListTool:
    spec = ToolSpec(
        name="fs_list",
        description="List files under /workspace skipping .git and node_modules.",
        input_schema={},
    )
    idempotent = True
    Args = FsListArgs

    async def run(self, ctx: ToolContext, args: FsListArgs) -> ToolOutput:
        target = await ctx.sandbox.resolve_realpath(args.path)
        py = (
            "import os, pathlib, sys\n"
            "ws_real = os.path.realpath('/workspace')\n"
            "def inside(p):\n"
            "  rp = os.path.realpath(str(p))\n"
            "  return rp == ws_real or rp.startswith(ws_real + '/')\n"
            "root_real = os.path.realpath(sys.argv[1])\n"
            "if root_real != ws_real and not root_real.startswith(ws_real + '/'):\n"
            "  print('path escapes /workspace', file=sys.stderr); sys.exit(3)\n"
            "root = pathlib.Path(root_real)\n"
            "max_depth = int(sys.argv[2])\n"
            "skip = {'.git', 'node_modules'}\n"
            "if not root.exists():\n"
            "  print('path not found', file=sys.stderr); sys.exit(2)\n"
            "out = []\n"
            "for dirpath, dirnames, filenames in os.walk(root, followlinks=False):\n"
            "  dirnames[:] = sorted(\n"
            "    d for d in dirnames\n"
            "    if d not in skip\n"
            "    and not os.path.islink(os.path.join(dirpath, d))\n"
            "    and inside(os.path.join(dirpath, d))\n"
            "  )\n"
            "  rel = pathlib.Path(dirpath).relative_to(root)\n"
            "  level = 0 if str(rel) == '.' else len(rel.parts)\n"
            "  if level >= max_depth:\n"
            "    dirnames[:] = []\n"
            "  for d in dirnames:\n"
            "    out.append(str((rel / d) if str(rel) != '.' else d) + '/')\n"
            "  for f in sorted(filenames):\n"
            "    fp = os.path.join(dirpath, f)\n"
            "    if not inside(fp):\n"
            "      continue\n"
            "    out.append(str((rel / f) if str(rel) != '.' else f))\n"
            "print('\\n'.join(out))\n"
        )
        res = await ctx.sandbox.exec(["python3", "-c", py, target, str(args.depth)], timeout_s=30)
        if res.exit_code != 0:
            return ToolOutput(content=res.stderr.strip() or "fs_list failed", is_error=True)
        return ToolOutput(content=truncate(res.stdout.strip() or "(empty)"))


class FsReadArgs(BaseModel):
    path: str
    offset: int = Field(default=1, ge=1)
    limit: int = Field(default=500, ge=1, le=5000)


class FsReadTool:
    spec = ToolSpec(
        name="fs_read",
        description="Read a text file under /workspace with line numbers (rejects binary files).",
        input_schema={},
    )
    idempotent = True
    Args = FsReadArgs

    async def run(self, ctx: ToolContext, args: FsReadArgs) -> ToolOutput:
        data = await ctx.sandbox.read_file(args.path)
        if b"\x00" in data[:8192]:
            return ToolOutput(content=f"Cannot read binary file: {args.path}", is_error=True)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return ToolOutput(
                content=f"Cannot decode non-UTF-8 binary file: {args.path}", is_error=True
            )
        lines = text.splitlines()
        start = args.offset - 1
        end = start + args.limit
        numbered = [f"{i + 1}: {line}" for i, line in enumerate(lines[start:end], start=start)]
        return ToolOutput(content=truncate("\n".join(numbered)))


class FsSearchArgs(BaseModel):
    pattern: str = Field(min_length=1)
    path: str = "."


class FsSearchTool:
    spec = ToolSpec(
        name="fs_search",
        description="Search text under /workspace using grep -rnE (up to 200 lines).",
        input_schema={},
    )
    idempotent = True
    Args = FsSearchArgs

    async def run(self, ctx: ToolContext, args: FsSearchArgs) -> ToolOutput:
        target = await ctx.sandbox.resolve_realpath(args.path)
        res = await ctx.sandbox.exec(
            [
                "grep",
                "-rnE",
                "--exclude-dir=.git",
                "--exclude-dir=node_modules",
                "-e",
                args.pattern,
                "--",
                target,
            ],
            timeout_s=30,
        )
        if res.exit_code == 1:
            return ToolOutput(content="(no matches)")
        if res.exit_code != 0:
            return ToolOutput(content=res.stderr.strip() or "grep failed", is_error=True)
        lines = res.stdout.splitlines()[:200]
        return ToolOutput(content=truncate("\n".join(lines)))


class FsWriteArgs(BaseModel):
    path: str
    content: str


class FsWriteTool:
    spec = ToolSpec(
        name="fs_write",
        description="Atomically write a UTF-8 file under /workspace (creates parent dirs).",
        input_schema={},
    )
    idempotent = True
    Args = FsWriteArgs

    async def run(self, ctx: ToolContext, args: FsWriteArgs) -> ToolOutput:
        encoded = args.content.encode("utf-8")
        await ctx.sandbox.write_file(args.path, encoded)
        return ToolOutput(content=f"Wrote {len(encoded)} bytes to {args.path}")


class FsEditArgs(BaseModel):
    path: str
    old: str = Field(min_length=1)
    new: str


class FsEditTool:
    spec = ToolSpec(
        name="fs_edit",
        description=(
            "Replace an exact substring that appears exactly once in a file under /workspace."
        ),
        input_schema={},
    )
    idempotent = False
    Args = FsEditArgs

    async def run(self, ctx: ToolContext, args: FsEditArgs) -> ToolOutput:
        data = await ctx.sandbox.read_file(args.path)
        text = data.decode("utf-8")
        count = text.count(args.old)
        if count != 1:
            return ToolOutput(
                content=f"fs_edit requires exactly 1 match for 'old', found {count} in {args.path}",
                is_error=True,
            )
        updated = text.replace(args.old, args.new, 1)
        await ctx.sandbox.write_file(args.path, updated.encode("utf-8"))
        return ToolOutput(content=f"Edited {args.path}")


def fs_tools() -> list[Any]:
    return [FsListTool(), FsReadTool(), FsSearchTool(), FsWriteTool(), FsEditTool()]
