"""Tool registry enforcing name rules, schema generation, and role allowlists."""

from __future__ import annotations

import fnmatch
import re
from typing import Any

from pydantic import ValidationError

from mobius.errors import MobiusError
from mobius.tools.base import Tool, ToolContext, ToolOutput
from mobius.types import ToolSpec

_TOOL_NAME_RE = re.compile(r"^[a-z0-9_]+$")


def is_tool_allowed(name: str, allowed_patterns: set[str] | None) -> bool:
    """Check whether a tool name matches an allowlist (supports glob patterns like web_*)."""
    if allowed_patterns is None:
        return True
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in allowed_patterns)


class Registry:
    """Holds executable tools and enforces allowlists and input validation."""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        name = tool.spec.name
        if not _TOOL_NAME_RE.match(name):
            raise ValueError(f"Invalid tool name {name!r}: must match [a-z0-9_]+")
        if name in self._tools:
            raise ValueError(f"Duplicate tool registration: {name}")
        self._tools[name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def specs(self, allowed: set[str] | None = None) -> list[ToolSpec]:
        """Return ToolSpecs sorted alphabetically by name (stable for prompt caching)."""
        out: list[ToolSpec] = []
        for name in sorted(self._tools):
            if not is_tool_allowed(name, allowed):
                continue
            tool = self._tools[name]
            out.append(
                ToolSpec(
                    name=name,
                    description=tool.spec.description,
                    input_schema=tool.Args.model_json_schema(),
                )
            )
        return out

    async def execute(self, name: str, raw: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        """Validate args, enforce role allowlist, run tool, never raise domain errors."""
        if not is_tool_allowed(name, ctx.allowed_tools):
            return ToolOutput(
                content=f"Tool '{name}' is not allowed for this agent role",
                is_error=True,
            )
        tool = self._tools.get(name)
        if tool is None:
            return ToolOutput(content=f"Unknown tool: {name}", is_error=True)
        try:
            parsed = tool.Args.model_validate(raw)
        except ValidationError as exc:
            return ToolOutput(content=f"Invalid arguments for {name}: {exc}", is_error=True)
        try:
            return await tool.run(ctx, parsed)
        except MobiusError as exc:
            return ToolOutput(content=f"{type(exc).__name__}: {exc}", is_error=True)
        except Exception as exc:
            return ToolOutput(content=f"Unexpected tool error: {exc}", is_error=True)
