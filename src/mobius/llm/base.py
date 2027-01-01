"""LLMProvider protocol, role merging, and shared HTTP error classification."""

from __future__ import annotations

from typing import Protocol

from mobius.errors import ContextTooLarge, LLMError
from mobius.types import Block, LLMResponse, Message, ToolResultBlock, ToolSpec


class LLMProvider(Protocol):
    name: str
    model: str

    async def complete(
        self,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
        max_tokens: int,
    ) -> LLMResponse: ...


def merge_roles(messages: list[Message]) -> list[Message]:
    """Merge consecutive messages with the same role; put tool_result before text in user msgs."""
    if not messages:
        return []
    merged: list[Message] = []
    for msg in messages:
        if merged and merged[-1].role == msg.role:
            combined: list[Block] = [*merged[-1].content, *msg.content]
            if msg.role == "user":
                combined = _order_user_blocks(combined)
            merged[-1] = Message(role=msg.role, content=combined)
        else:
            content = (
                _order_user_blocks(list(msg.content)) if msg.role == "user" else list(msg.content)
            )
            merged.append(Message(role=msg.role, content=content))
    return merged


def _order_user_blocks(blocks: list[Block]) -> list[Block]:
    tool_results: list[Block] = []
    others: list[Block] = []
    for block in blocks:
        if isinstance(block, ToolResultBlock):
            tool_results.append(block)
        else:
            others.append(block)
    return [*tool_results, *others]


def parse_retry_after(header_val: str | None) -> float | None:
    """Parse numeric Retry-After header seconds if present."""
    if not header_val:
        return None
    try:
        secs = float(header_val.strip())
    except ValueError:
        return None
    return max(0.0, secs)


_CONTEXT_MARKERS = (
    "context length",
    "context_length",
    "prompt is too long",
    "too many tokens",
    "maximum context",
    "max_tokens",
    "exceeds the model",
    "token limit",
)


def raise_for_llm_status(status_code: int, body_text: str, retry_after: str | None = None) -> None:
    """Map HTTP error responses to LLMError / ContextTooLarge."""
    ra = parse_retry_after(retry_after)
    if status_code == 429 or status_code == 529 or 500 <= status_code <= 599:
        raise LLMError(
            f"Provider HTTP {status_code}: {body_text[:400]}",
            retryable=True,
            status_code=status_code,
            retry_after=ra,
        )
    if status_code == 400:
        lower = body_text.lower()
        if any(marker in lower for marker in _CONTEXT_MARKERS):
            raise ContextTooLarge(f"Context too large (HTTP 400): {body_text[:400]}")
    if 400 <= status_code <= 499:
        raise LLMError(
            f"Provider HTTP {status_code}: {body_text[:400]}",
            retryable=False,
            status_code=status_code,
        )
