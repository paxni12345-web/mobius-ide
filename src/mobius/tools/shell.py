"""Shell execution tool inside the isolated sandbox (spec 04, 19)."""

from __future__ import annotations

import math
import time
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field

from mobius.store import billing as billing_store
from mobius.tools.base import ToolContext, ToolOutput, truncate
from mobius.types import ToolSpec


class ShellExecArgs(BaseModel):
    command: str = Field(min_length=1)
    timeout_s: int = Field(default=120, ge=1, le=600)


class ShellExecTool:
    spec = ToolSpec(
        name="shell_exec",
        description="Run a bash command inside /workspace with timeout (1-600s).",
        input_schema={},
    )
    idempotent = False
    Args = ShellExecArgs

    async def run(self, ctx: ToolContext, args: ShellExecArgs) -> ToolOutput:
        start = time.monotonic()
        res = await ctx.sandbox.exec(["bash", "-lc", args.command], timeout_s=args.timeout_s)
        elapsed_s = time.monotonic() - start

        # Spec 19: record sandbox runtime cost in ledger.
        if ctx.user_id is not None and ctx.settings.sandbox_minute_credit_cost > 0:
            minutes = max(1, int(math.ceil(elapsed_s / 60.0)))
            cost = minutes * ctx.settings.sandbox_minute_credit_cost
            await billing_store.record_usage_charge(
                ctx.pool,
                ctx.user_id,
                cost,
                "sandbox_time",
                f"shell:{ctx.task_id}:{uuid4()}",
            )

        parts = [f"exit_code={res.exit_code}"]
        if res.timed_out:
            parts.append("timed_out=true")
        if res.stdout:
            parts.append(f"stdout:\n{res.stdout}")
        if res.stderr:
            parts.append(f"stderr:\n{res.stderr}")
        return ToolOutput(
            content=truncate("\n".join(parts)),
            is_error=res.exit_code != 0 or res.timed_out,
        )


def shell_tools() -> list[Any]:
    return [ShellExecTool()]
