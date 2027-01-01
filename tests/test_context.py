"""Context estimation (Thai text) and safe compaction boundary tests (spec 16)."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from mobius.agent import context
from mobius.agent.state import fold
from mobius.types import (
    Event,
    LLMResponse,
    Task,
    TaskStatus,
    TextBlock,
    ToolUseBlock,
    Usage,
)


async def test_estimate_tokens_thai_anchored_on_provider_usage() -> None:
    task = Task(
        id=uuid4(),
        goal="สรุปเอกสารภาษาไทยขนาดยาว",
        status=TaskStatus.RUNNING,
        last_seq=0,
        created_at=datetime.now(UTC),
    )
    now = datetime.now(UTC)
    long_thai = "ทดสอบการประมาณค่าโทเคนภาษาไทยอย่างละเอียด " * 2000
    events = [
        Event(task_id=task.id, seq=1, type="user_message", payload={"text": long_thai}, ts=now),
        Event(
            task_id=task.id,
            seq=2,
            type="model_response",
            payload={
                "blocks": [{"type": "text", "text": "รับทราบครับ"}],
                "stop": "end",
                "usage": {"input_tokens": 3500, "output_tokens": 50},
                "seconds": 0.2,
            },
            ts=now,
        ),
    ]
    state = fold(task, events)
    msgs = context.build(state)
    est = context.estimate_tokens(state, "sys", msgs, [])
    # Must anchor on real provider usage (3550), NOT over-estimate the full Thai UTF-8 bytes again.
    assert est == 3550
    rough = context.rough_tokens(long_thai)
    assert rough > 50000


async def test_compact_cuts_strictly_before_assistant_preserving_pairs() -> None:
    task = Task(
        id=uuid4(),
        goal="compact test",
        status=TaskStatus.RUNNING,
        last_seq=0,
        created_at=datetime.now(UTC),
    )
    now = datetime.now(UTC)
    events: list[Event] = []
    seq = 1
    for i in range(12):
        cid = f"c{i}"
        events.append(
            Event(
                task_id=task.id,
                seq=seq,
                type="model_response",
                payload={
                    "blocks": [
                        {"type": "tool_use", "id": cid, "name": "fs_read", "input": {"path": "x"}}
                    ],
                    "stop": "tool_use",
                    "usage": {"input_tokens": 100, "output_tokens": 20},
                    "seconds": 0.1,
                },
                ts=now,
            )
        )
        seq += 1
        events.append(
            Event(
                task_id=task.id,
                seq=seq,
                type="tool_result",
                payload={"tool_use_id": cid, "content": f"res-{i}", "is_error": False},
                ts=now,
            )
        )
        seq += 1

    state = fold(task, events)

    async def fake_complete(
        _sys: str, _msgs: list[object], tools: list[object], _max: int
    ) -> LLMResponse:
        assert tools == []
        return LLMResponse(
            blocks=[TextBlock(text="สรุปย่อแล้ว")],
            stop="end",
            usage=Usage(input_tokens=50, output_tokens=15),
        )

    res = await context.compact(fake_complete, state, keep_responses=8)  # type: ignore[arg-type]
    assert res is not None
    upto_seq, summary, _usage = res
    assert summary == "สรุปย่อแล้ว"
    # Remaining tail after summary_upto MUST start with an assistant message (pair intact).
    tail = [(s, m) for s, m in state.items if s > upto_seq]
    assert tail[0][1].role == "assistant"
    assert isinstance(tail[0][1].content[0], ToolUseBlock)
    assert tail[0][1].content[0].id == "c4"
