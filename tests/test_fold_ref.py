"""Exact fold() tests ported from spec/reference/test_fold_ref.py + Hypothesis invariants."""

from __future__ import annotations

import random
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from mobius.agent.state import fold
from mobius.errors import CorruptLog
from mobius.types import Event, Task, TaskStatus, TextBlock, ToolResultBlock, ToolUseBlock


def _make_task(goal: str = "test goal") -> Task:
    return Task(
        id=uuid4(),
        goal=goal,
        status=TaskStatus.RUNNING,
        last_seq=0,
        created_at=datetime.now(UTC),
    )


def _gen_events(rng: random.Random) -> tuple[list[Event], list[str]]:
    tid = uuid4()
    now = datetime.now(UTC)
    ev: list[Event] = []
    pend: list[str] = []
    sent: list[str] = []
    n = 0
    for seq in range(1, rng.randint(2, 60)):
        c = rng.random()
        if c < 0.25:
            n += 1
            msg = f"m{n}"
            sent.append(msg)
            ev.append(
                Event(task_id=tid, seq=seq, type="user_message", payload={"text": msg}, ts=now)
            )
        elif pend:
            i = pend.pop(rng.randrange(len(pend)))
            ev.append(
                Event(
                    task_id=tid,
                    seq=seq,
                    type="tool_result",
                    payload={"tool_use_id": i, "content": "ok", "is_error": False},
                    ts=now,
                )
            )
        else:
            pend = [f"c{seq}_{k}" for k in range(rng.randint(0, 3))]
            ev.append(
                Event(
                    task_id=tid,
                    seq=seq,
                    type="model_response",
                    payload={
                        "blocks": [
                            {"type": "tool_use", "id": i, "name": "t", "input": {}} for i in pend
                        ],
                        "stop": "tool_use" if pend else "end",
                        "usage": {"input_tokens": 1, "output_tokens": 1},
                        "seconds": 0.1,
                    },
                    ts=now,
                )
            )
    return ev, sent


def test_reference_5000_seeds_invariants() -> None:
    task = _make_task()
    for seed in range(5000):
        ev, sent = _gen_events(random.Random(seed))
        st_res = fold(task, ev)
        # Invariant 3: determinism.
        assert st_res == fold(task, ev)
        # Invariant 2: every user/system text appears once across items + held.
        texts = [
            b.text
            for _, msg in st_res.items
            if msg.role == "user"
            for b in msg.content
            if isinstance(b, TextBlock)
        ] + st_res.held
        assert texts == sent, f"seed={seed}"
        # Invariant 1: every tool_use in items has matching tool_results or stays pending.
        for k, (_, msg) in enumerate(st_res.items):
            ids = [b.id for b in msg.content if isinstance(b, ToolUseBlock)]
            if not ids:
                continue
            nxt = st_res.items[k + 1][1].content if k + 1 < len(st_res.items) else []
            got = [b.tool_use_id for b in nxt if isinstance(b, ToolResultBlock)]
            assert got == ids or (not nxt and bool(st_res.pending)), f"seed={seed}"


@given(seed=st.integers(min_value=0, max_value=100_000))
@settings(max_examples=200)
def test_fold_hypothesis_invariants(seed: int) -> None:
    task = _make_task()
    ev, sent = _gen_events(random.Random(seed))
    state = fold(task, ev)
    assert state == fold(task, ev)
    texts = [
        b.text
        for _, msg in state.items
        if msg.role == "user"
        for b in msg.content
        if isinstance(b, TextBlock)
    ] + state.held
    assert texts == sent
    for k, (_, msg) in enumerate(state.items):
        ids = [b.id for b in msg.content if isinstance(b, ToolUseBlock)]
        if not ids:
            continue
        nxt = state.items[k + 1][1].content if k + 1 < len(state.items) else []
        got = [b.tool_use_id for b in nxt if isinstance(b, ToolResultBlock)]
        assert got == ids or (not nxt and bool(state.pending))


def test_unknown_result_rejected() -> None:
    task = _make_task()
    ev = [
        Event(
            task_id=task.id,
            seq=1,
            type="tool_result",
            payload={"tool_use_id": "x", "content": ""},
            ts=datetime.now(UTC),
        )
    ]
    with pytest.raises(CorruptLog):
        fold(task, ev)


def test_two_tool_uses_with_interleaved_user_message() -> None:
    """Spec 10 #1: 2 tool_use calls + interleaved user_message -> tool_results before text."""
    task = _make_task()
    now = datetime.now(UTC)
    events = [
        Event(
            task_id=task.id,
            seq=1,
            type="model_response",
            payload={
                "blocks": [
                    {"type": "tool_use", "id": "t1", "name": "fs_read", "input": {"path": "a"}},
                    {"type": "tool_use", "id": "t2", "name": "fs_read", "input": {"path": "b"}},
                ],
                "stop": "tool_use",
                "usage": {"input_tokens": 50, "output_tokens": 20},
                "seconds": 0.2,
            },
            ts=now,
        ),
        Event(
            task_id=task.id,
            seq=2,
            type="tool_result",
            payload={"tool_use_id": "t2", "content": "res2", "is_error": False},
            ts=now,
        ),
        Event(
            task_id=task.id,
            seq=3,
            type="user_message",
            payload={"text": "กลางทาง"},
            ts=now,
        ),
        Event(
            task_id=task.id,
            seq=4,
            type="tool_result",
            payload={"tool_use_id": "t1", "content": "res1", "is_error": False},
            ts=now,
        ),
    ]
    state = fold(task, events)
    assert state.pending == []
    assert state.held == []
    assert len(state.items) == 2
    user_blocks = state.items[1][1].content
    assert isinstance(user_blocks[0], ToolResultBlock) and user_blocks[0].tool_use_id == "t1"
    assert isinstance(user_blocks[1], ToolResultBlock) and user_blocks[1].tool_use_id == "t2"
    assert isinstance(user_blocks[2], TextBlock) and user_blocks[2].text == "กลางทาง"
