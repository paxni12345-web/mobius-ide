"""Context window estimation, message building, and safe compaction (spec 06)."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from mobius.agent.prompts import SUMMARY_PROMPT
from mobius.agent.state import AgentState
from mobius.llm.base import merge_roles
from mobius.types import (
    LLMResponse,
    Message,
    TextBlock,
    ToolResultBlock,
    ToolSpec,
    ToolUseBlock,
    Usage,
)

CompleteFn = Callable[[str, list[Message], list[ToolSpec], int], Awaitable[LLMResponse]]


def rough_tokens(obj: Any) -> int:
    """Conservative UTF-8 byte length // 2 estimate (works reliably for Thai & CJK)."""
    if hasattr(obj, "model_dump"):
        payload: Any = obj.model_dump(mode="json")
    elif isinstance(obj, list):
        payload = [x.model_dump(mode="json") if hasattr(x, "model_dump") else x for x in obj]
    else:
        payload = obj
    raw = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    return len(raw) // 2


def estimate_tokens(
    state: AgentState,
    system: str,
    messages: list[Message],
    tools: list[ToolSpec],
) -> int:
    """Anchor on real provider usage after latest compact + rough delta for new items."""
    if state.last_model_usage is not None and state.last_response_seq > state.last_compact_seq:
        base = state.last_model_usage.input_tokens + state.last_model_usage.output_tokens
        newer_msgs = [msg for seq, msg in state.items if seq > state.last_response_seq]
        delta = rough_tokens(newer_msgs) if newer_msgs else 0
        return base + delta
    return rough_tokens({"system": system, "messages": messages, "tools": tools})


def build(state: AgentState) -> list[Message]:
    """Construct merged LLM messages: [goal + summary + plan] + items after summary_upto."""
    header_parts = [f"เป้าหมาย (Goal):\n{state.goal}"]
    if state.summary:
        header_parts.append(f"สรุปประวัติก่อนหน้า (Summary):\n{state.summary}")
    if state.plan:
        plan_lines = [
            f"- [{step.get('status', 'todo')}] {step.get('title', '')}" for step in state.plan
        ]
        header_parts.append("แผนงานปัจจุบัน (Plan):\n" + "\n".join(plan_lines))
    preamble = Message(role="user", content=[TextBlock(text="\n\n".join(header_parts))])
    tail = [msg for seq, msg in state.items if seq > state.summary_upto]
    return merge_roles([preamble, *tail])


def _render_plain_history(items: list[tuple[int, Message]]) -> str:
    lines: list[str] = []
    for seq, msg in items:
        lines.append(f"[seq {seq}] {msg.role.upper()}:")
        for block in msg.content:
            if isinstance(block, TextBlock):
                lines.append(block.text)
            elif isinstance(block, ToolUseBlock):
                lines.append(
                    f"  TOOL_USE {block.name}({json.dumps(block.input, ensure_ascii=False)})"
                )
            elif isinstance(block, ToolResultBlock):
                prefix = "TOOL_ERROR" if block.is_error else "TOOL_RESULT"
                lines.append(f"  {prefix} [{block.tool_use_id}]: {block.content[:2000]}")
    return "\n".join(lines)


async def compact(
    complete_fn: CompleteFn,
    state: AgentState,
    *,
    keep_responses: int = 8,
    max_summary_tokens: int = 2000,
) -> tuple[int, str, Usage] | None:
    """Compact older history while cutting strictly before an assistant message.

    Returns (upto_seq, summary_text, usage) or None if there is nothing eligible to compact.
    """
    candidates = [
        (idx, seq, msg)
        for idx, (seq, msg) in enumerate(state.items)
        if seq > state.summary_upto and msg.role == "assistant"
    ]
    if len(candidates) <= keep_responses:
        return None

    cut_idx, _cut_assistant_seq, _ = candidates[-keep_responses]
    to_summarize = [(seq, msg) for seq, msg in state.items[:cut_idx] if seq > state.summary_upto]
    if not to_summarize:
        return None

    upto_seq = to_summarize[-1][0]
    history_text = _render_plain_history(to_summarize)
    prompt_parts = [f"เป้าหมาย: {state.goal}"]
    if state.summary:
        prompt_parts.append(f"สรุปเดิม:\n{state.summary}")
    prompt_parts.append(f"เหตุการณ์ที่ต้องสรุปรวม:\n{history_text}")
    messages = [Message(role="user", content=[TextBlock(text="\n\n".join(prompt_parts))])]
    resp = await complete_fn(SUMMARY_PROMPT, messages, [], max_summary_tokens)
    summary_text = "\n".join(b.text for b in resp.blocks if isinstance(b, TextBlock)).strip()
    if not summary_text:
        return None
    return (upto_seq, summary_text, resp.usage)
