"""Control tool specifications handled directly by the agent runner (specs 04, 14)."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from mobius.tools.registry import is_tool_allowed
from mobius.types import ToolSpec


class PlanStep(BaseModel):
    title: str = Field(min_length=1)
    status: Literal["todo", "doing", "done"]


class UpdatePlanArgs(BaseModel):
    steps: list[PlanStep] = Field(min_length=1, max_length=50)


class AskUserArgs(BaseModel):
    question: str = Field(min_length=1)


class FinishArgs(BaseModel):
    summary: str = Field(min_length=1)
    artifact_ids: list[UUID] = Field(default_factory=list)
    checks: list[str] = Field(default_factory=list, max_length=5)


class SpawnAgentSpec(BaseModel):
    role: Literal["researcher", "analyst", "writer", "coder"]
    goal: str = Field(min_length=1)
    context: str = ""


class SpawnAgentsArgs(BaseModel):
    agents: list[SpawnAgentSpec] = Field(min_length=1, max_length=5)


CONTROL_TOOL_NAMES: frozenset[str] = frozenset(
    {"update_plan", "ask_user", "finish", "spawn_agents"}
)


def control_specs(allowed: set[str] | None = None) -> list[ToolSpec]:
    """Return specs for runner-managed control tools filtered by optional allowlist."""
    all_specs = [
        ToolSpec(
            name="ask_user",
            description="Ask the user a clarifying question and pause until they answer.",
            input_schema=AskUserArgs.model_json_schema(),
        ),
        ToolSpec(
            name="finish",
            description=(
                "Finish the task after providing summary, artifact_ids, "
                "and up to 5 shell verification checks."
            ),
            input_schema=FinishArgs.model_json_schema(),
        ),
        ToolSpec(
            name="spawn_agents",
            description=(
                "Spawn 1-5 specialized child agents (researcher, analyst, writer, coder) "
                "and wait for their results."
            ),
            input_schema=SpawnAgentsArgs.model_json_schema(),
        ),
        ToolSpec(
            name="update_plan",
            description="Update the visible step-by-step plan.",
            input_schema=UpdatePlanArgs.model_json_schema(),
        ),
    ]
    return [s for s in all_specs if is_tool_allowed(s.name, allowed)]
