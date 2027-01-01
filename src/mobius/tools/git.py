"""Git tools running inside /workspace (messages always passed as argv, spec 04)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from mobius.tools.base import ToolContext, ToolOutput, truncate
from mobius.types import ToolSpec


class GitStatusArgs(BaseModel):
    pass


class GitStatusTool:
    spec = ToolSpec(
        name="git_status",
        description="Run git status --porcelain=v1 -b in /workspace.",
        input_schema={},
    )
    idempotent = True
    Args = GitStatusArgs

    async def run(self, ctx: ToolContext, _args: GitStatusArgs) -> ToolOutput:
        res = await ctx.sandbox.exec(["git", "status", "--porcelain=v1", "-b"], timeout_s=30)
        return ToolOutput(
            content=truncate(res.stdout or res.stderr),
            is_error=res.exit_code != 0,
        )


class GitDiffArgs(BaseModel):
    staged: bool = False


class GitDiffTool:
    spec = ToolSpec(
        name="git_diff",
        description="Run git diff (or git diff --staged) in /workspace.",
        input_schema={},
    )
    idempotent = True
    Args = GitDiffArgs

    async def run(self, ctx: ToolContext, args: GitDiffArgs) -> ToolOutput:
        argv = ["git", "diff", "--staged"] if args.staged else ["git", "diff"]
        res = await ctx.sandbox.exec(argv, timeout_s=30)
        return ToolOutput(
            content=truncate(res.stdout or res.stderr or "(no diff)"),
            is_error=res.exit_code != 0,
        )


class GitCommitArgs(BaseModel):
    message: str = Field(min_length=1, max_length=2000)


class GitCommitTool:
    spec = ToolSpec(
        name="git_commit",
        description=(
            "Stage all changes and create a git commit with message passed safely via argv."
        ),
        input_schema={},
    )
    idempotent = False
    Args = GitCommitArgs

    async def run(self, ctx: ToolContext, args: GitCommitArgs) -> ToolOutput:
        add_res = await ctx.sandbox.exec(["git", "add", "-A"], timeout_s=30)
        if add_res.exit_code != 0:
            return ToolOutput(content=truncate(add_res.stderr or add_res.stdout), is_error=True)
        commit_res = await ctx.sandbox.exec(["git", "commit", "-m", args.message], timeout_s=30)
        out = (commit_res.stdout + "\n" + commit_res.stderr).strip()
        return ToolOutput(content=truncate(out), is_error=commit_res.exit_code != 0)


def git_tools() -> list[Any]:
    return [GitStatusTool(), GitDiffTool(), GitCommitTool()]
