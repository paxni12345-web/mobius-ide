"""Pure event-log folder ported directly from spec/reference/fold_ref.py (specs 06, 22)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from mobius.errors import CorruptLog
from mobius.types import (
    Block,
    Event,
    Message,
    Task,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    Usage,
)

NUDGE_NOTE = "เรียก finish หรือ ask_user หรือทำงานต่อด้วย tool"


@dataclass
class AgentState:
    goal: str
    items: list[tuple[int, Message]]
    pending: list[ToolUseBlock]
    approvals: dict[str, bool]
    requested: set[str]
    plan: list[dict[str, Any]]
    summary: str | None
    summary_upto: int
    steps: int
    total_tokens: int
    seconds: float
    nudges: int
    last_response_seq: int
    last_stop: str
    held: list[str] = field(default_factory=list)
    approval_reasons: dict[str, str] = field(default_factory=dict)
    approval_payloads: dict[str, dict[str, Any]] = field(default_factory=dict)
    verify_failures: int = 0
    last_model_usage: Usage | None = None
    last_compact_seq: int = 0
    last_screen_url: str = ""
    last_browser_snapshot: dict[str, Any] | None = None


def _parse_assistant_blocks(raw_blocks: list[Any]) -> list[Block]:
    blocks: list[Block] = []
    for raw in raw_blocks:
        if not isinstance(raw, dict):
            continue
        btype = raw.get("type")
        if btype == "text":
            blocks.append(TextBlock(text=str(raw.get("text", ""))))
        elif btype == "tool_use":
            raw_input = raw.get("input")
            blocks.append(
                ToolUseBlock(
                    id=str(raw.get("id", "")),
                    name=str(raw.get("name", "")),
                    input=raw_input if isinstance(raw_input, dict) else {},
                )
            )
    return blocks


def fold(task: Task, events: list[Event]) -> AgentState:
    """Fold strictly ordered task events into immutable-semantics AgentState.

    Matches spec/reference/fold_ref.py invariants exactly:
    1. Every tool_use in items is followed by matching tool_results or still pending.
    2. Every user/system text appears in items or held exactly once.
    3. Deterministic pure function over (task, events).
    """
    items: list[tuple[int, Message]] = []
    pending: dict[str, ToolUseBlock] = {}
    results: dict[str, ToolResultBlock] = {}
    order: list[str] = []
    held: list[tuple[int, str]] = []

    approvals: dict[str, bool] = {}
    approval_reasons: dict[str, str] = {}
    approval_payloads: dict[str, dict[str, Any]] = {}
    requested: set[str] = set()
    plan: list[dict[str, Any]] = []
    summary: str | None = None
    summary_upto = 0
    last_compact_seq = 0

    steps = 0
    total_tokens = 0
    seconds = 0.0
    nudges = 0
    verify_failures = 0
    last_response_seq = 0
    last_stop = ""
    last_model_usage: Usage | None = None
    last_screen_url = ""

    prev_seq = 0
    for ev in events:
        if ev.seq <= prev_seq:
            raise CorruptLog(f"Non-increasing event seq {ev.seq} after {prev_seq}")
        prev_seq = ev.seq
        kind = ev.type
        p = ev.payload

        if kind == "model_response":
            if pending:
                raise CorruptLog(f"response while pending at {ev.seq}")
            blocks = _parse_assistant_blocks(list(p.get("blocks") or []))
            items.append((ev.seq, Message(role="assistant", content=blocks)))

            order = [b.id for b in blocks if isinstance(b, ToolUseBlock)]
            if len(set(order)) != len(order):
                raise CorruptLog(f"duplicate tool_use id at {ev.seq}")
            pending = {b.id: b for b in blocks if isinstance(b, ToolUseBlock)}

            steps += 1
            raw_usage_obj = p.get("usage")
            raw_usage: dict[str, Any] = raw_usage_obj if isinstance(raw_usage_obj, dict) else {}
            in_tok = int(raw_usage.get("input_tokens", 0))
            out_tok = int(raw_usage.get("output_tokens", 0))
            total_tokens += in_tok + out_tok
            last_model_usage = Usage(input_tokens=in_tok, output_tokens=out_tok)
            seconds += float(p.get("seconds", 0.0))
            last_response_seq = ev.seq
            last_stop = str(p.get("stop", "end"))
            if order:
                nudges = 0

        elif kind == "tool_result":
            tool_use_id = str(p.get("tool_use_id", ""))
            if tool_use_id not in pending:
                raise CorruptLog(f"unexpected result {tool_use_id} at {ev.seq}")
            del pending[tool_use_id]
            results[tool_use_id] = ToolResultBlock(
                tool_use_id=tool_use_id,
                content=str(p.get("content", "")),
                is_error=bool(p.get("is_error", False)),
            )
            if not pending:
                user_blocks: list[Block] = [results[x] for x in order]
                user_blocks.extend(TextBlock(text=t) for _, t in held)
                items.append((ev.seq, Message(role="user", content=user_blocks)))
                results = {}
                order = []
                held = []

        elif kind in ("user_message", "system_note"):
            text = str(p.get("text", ""))
            if kind == "system_note" and text == NUDGE_NOTE:
                nudges += 1
            if pending:
                held.append((ev.seq, text))
            else:
                items.append((ev.seq, Message(role="user", content=[TextBlock(text=text)])))

        elif kind == "plan_updated":
            raw_steps = p.get("steps")
            if isinstance(raw_steps, list):
                plan = [dict(s) for s in raw_steps if isinstance(s, dict)]

        elif kind == "approval_requested":
            cid = str(p.get("call_id", ""))
            requested.add(cid)
            approval_payloads[cid] = dict(p)

        elif kind == "approval_decided":
            cid = str(p.get("call_id", ""))
            approvals[cid] = bool(p.get("approved", False))
            approval_reasons[cid] = str(p.get("reason", ""))

        elif kind == "verification":
            if not bool(p.get("passed", False)):
                verify_failures += 1

        elif kind == "context_compacted":
            summary = str(p.get("summary", ""))
            summary_upto = int(p.get("upto_seq", 0))
            last_compact_seq = ev.seq
            compact_usage_obj = p.get("usage")
            compact_usage: dict[str, Any] = (
                compact_usage_obj if isinstance(compact_usage_obj, dict) else {}
            )
            total_tokens += int(compact_usage.get("input_tokens", 0)) + int(
                compact_usage.get("output_tokens", 0)
            )

        elif kind == "screen_updated":
            last_screen_url = str(p.get("url", ""))

    return AgentState(
        goal=task.goal,
        items=items,
        pending=[pending[k] for k in order if k in pending],
        approvals=approvals,
        requested=requested,
        plan=plan,
        summary=summary,
        summary_upto=summary_upto,
        steps=steps,
        total_tokens=total_tokens,
        seconds=seconds,
        nudges=nudges,
        last_response_seq=last_response_seq,
        last_stop=last_stop,
        held=[t for _, t in held],
        approval_reasons=approval_reasons,
        approval_payloads=approval_payloads,
        verify_failures=verify_failures,
        last_model_usage=last_model_usage,
        last_compact_seq=last_compact_seq,
        last_screen_url=last_screen_url,
    )
