"""Immutable domain types and event schema for Möbius.ide."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class FrozenModel(BaseModel):
    """Base frozen Pydantic model."""

    model_config = ConfigDict(frozen=True)


class TaskStatus(StrEnum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    WAITING_USER = "WAITING_USER"
    PAUSED = "PAUSED"
    DONE = "DONE"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    WAITING_CHILDREN = "WAITING_CHILDREN"


class TextBlock(FrozenModel):
    type: Literal["text"] = "text"
    text: str


class ToolUseBlock(FrozenModel):
    type: Literal["tool_use"] = "tool_use"
    id: str
    name: str
    input: dict[str, Any] = Field(default_factory=dict)


class ToolResultBlock(FrozenModel):
    type: Literal["tool_result"] = "tool_result"
    tool_use_id: str
    content: str
    is_error: bool = False


Block = Annotated[TextBlock | ToolUseBlock | ToolResultBlock, Field(discriminator="type")]
AssistantBlock = Annotated[TextBlock | ToolUseBlock, Field(discriminator="type")]

StopReason = Literal["end", "tool_use", "max_tokens"]


class Message(FrozenModel):
    role: Literal["user", "assistant"]
    content: list[Block]


class Usage(FrozenModel):
    input_tokens: int
    output_tokens: int


class LLMResponse(FrozenModel):
    blocks: list[TextBlock | ToolUseBlock]
    stop: StopReason
    usage: Usage


class ToolSpec(FrozenModel):
    name: str
    description: str
    input_schema: dict[str, Any]


class Task(FrozenModel):
    id: UUID
    goal: str
    status: TaskStatus
    last_seq: int
    created_at: datetime
    user_id: UUID | None = None
    parent_id: UUID | None = None
    parent_call_id: str | None = None
    role: str = "main"
    root_id: UUID | None = None
    token_budget: int | None = None
    tokens_used: int = 0
    takeover: bool = False
    lease_owner: str | None = None
    lease_until: datetime | None = None


class Event(FrozenModel):
    task_id: UUID
    seq: int
    type: str
    payload: dict[str, Any]
    ts: datetime


class Artifact(FrozenModel):
    id: UUID
    task_id: UUID
    name: str
    mime: str
    size: int
    sha256: str
    created_at: datetime


class User(FrozenModel):
    id: UUID
    google_sub: str
    email: str
    role: Literal["user", "admin"] = "user"
    disabled: bool = False
    created_at: datetime


class Memory(FrozenModel):
    id: UUID
    user_id: UUID
    text: str
    source_task_id: UUID | None = None
    created_at: datetime


class LedgerEntry(FrozenModel):
    id: int
    user_id: UUID
    delta: int
    kind: str
    ref: str
    ts: datetime


EVENT_TYPES: frozenset[str] = frozenset(
    {
        "user_message",
        "system_note",
        "model_response",
        "tool_result",
        "plan_updated",
        "approval_requested",
        "approval_decided",
        "verification",
        "context_compacted",
        "status_changed",
        "screen_updated",
        "artifact_created",
    }
)
