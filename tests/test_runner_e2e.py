"""Runner end-to-end tests covering spec 10 (#5, #9, #10, #16)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import UUID

from mobius.agent.runner import Runner
from mobius.llm.router import Router
from mobius.store import events as events_store
from mobius.store import tasks as tasks_store
from mobius.store import toolcalls as toolcalls_store
from mobius.tools import build_default_registry
from mobius.types import LLMResponse, TaskStatus, TextBlock, ToolUseBlock, Usage
from tests.conftest import (
    FakeBrowser,
    FakeSandbox,
    ScriptedProvider,
    create_user_with_session,
    make_settings,
)


async def test_crash_mid_shell_exec_does_not_rerun_command(pg_pools: Any, tmp_path: Path) -> None:
    admin_pool, api_pool, worker_pool = pg_pools
    settings = make_settings(tmp_path)
    user, _ = await create_user_with_session(api_pool, admin_pool, "u1", "u1@test.local")
    task = await tasks_store.create(admin_pool, user.id, "run once")
    claimed = await tasks_store.claim(worker_pool, "w1", 60)
    assert claimed is not None

    # Simulate old worker recorded model_response and STARTED shell_exec before dying.
    async with worker_pool.acquire() as conn, conn.transaction():
        await events_store.append(
            conn,
            task.id,
            "model_response",
            {
                "blocks": [
                    {
                        "type": "tool_use",
                        "id": "sh1",
                        "name": "shell_exec",
                        "input": {"command": "echo SIDE_EFFECT"},
                    }
                ],
                "stop": "tool_use",
                "usage": {"input_tokens": 10, "output_tokens": 10},
                "seconds": 0.1,
            },
            owner="w1",
        )
    tc_state, _ = await toolcalls_store.begin(worker_pool, task.id, "sh1", "shell_exec", "w1")
    assert tc_state == "new"

    # New worker reclaims and finishes after receiving unknown-outcome error.
    async with admin_pool.acquire() as conn:
        await conn.execute(
            "UPDATE tasks SET lease_until = now() - interval '10 seconds' WHERE id = $1",
            task.id,
        )
    reclaimed = await tasks_store.claim(worker_pool, "w2", 60)
    assert reclaimed is not None

    sandbox = FakeSandbox(task.id)
    provider = ScriptedProvider(
        [
            LLMResponse(
                blocks=[ToolUseBlock(id="f1", name="finish", input={"summary": "stopped safely"})],
                stop="tool_use",
                usage=Usage(input_tokens=10, output_tokens=5),
            ),
            LLMResponse(
                blocks=[TextBlock(text='{"passed": true, "problems": []}')],
                stop="end",
                usage=Usage(input_tokens=5, output_tokens=5),
            ),
        ]
    )
    runner = Runner(
        worker_pool,
        Router(provider),
        build_default_registry(),
        settings,
        "w2",
        sandbox_factory=lambda _id: sandbox,
        browser_factory=lambda tid: FakeBrowser(tid),
    )
    await runner.run(reclaimed)

    # shell_exec MUST NOT have been executed again.
    assert not any("SIDE_EFFECT" in " ".join(cmd) for cmd in sandbox.commands)
    evs = await events_store.list_all(admin_pool, task.id)
    res_ev = next(e for e in evs if e.type == "tool_result" and e.payload["tool_use_id"] == "sh1")
    assert res_ev.payload["is_error"] is True
    assert "ไม่ทราบผล" in res_ev.payload["content"]


async def test_finish_failing_check_does_not_mark_done_and_fails_on_third(
    pg_pools: Any,
    tmp_path: Path,
) -> None:
    admin_pool, api_pool, worker_pool = pg_pools
    settings = make_settings(tmp_path)
    user, _ = await create_user_with_session(api_pool, admin_pool, "u1", "u1@test.local")
    task = await tasks_store.create(admin_pool, user.id, "must pass check")
    claimed = await tasks_store.claim(worker_pool, "w1", 60)
    assert claimed is not None

    script: list[LLMResponse] = []
    for i in range(3):
        script.append(
            LLMResponse(
                blocks=[
                    ToolUseBlock(
                        id=f"fin_{i}",
                        name="finish",
                        input={"summary": "try", "checks": ["exit 1"]},
                    )
                ],
                stop="tool_use",
                usage=Usage(input_tokens=10, output_tokens=5),
            )
        )
        script.append(
            LLMResponse(
                blocks=[TextBlock(text='{"passed": false, "problems": ["check failed"]}')],
                stop="end",
                usage=Usage(input_tokens=5, output_tokens=5),
            )
        )

    sandbox = FakeSandbox(task.id)
    runner = Runner(
        worker_pool,
        Router(ScriptedProvider(script)),
        build_default_registry(),
        settings,
        "w1",
        sandbox_factory=lambda _id: sandbox,
        browser_factory=lambda tid: FakeBrowser(tid),
    )
    await runner.run(claimed)
    final = await tasks_store.get(admin_pool, task.id)
    assert final.status == TaskStatus.FAILED
    assert final.status != TaskStatus.DONE


async def test_approval_requested_once_approved_runs_once_rejected_does_not_run(
    pg_pools: Any,
    tmp_path: Path,
) -> None:
    admin_pool, api_pool, worker_pool = pg_pools
    settings = make_settings(tmp_path, require_approval=["shell_exec"])
    user, _ = await create_user_with_session(api_pool, admin_pool, "u1", "u1@test.local")

    # Approved flow.
    t_ok = await tasks_store.create(admin_pool, user.id, "approve me")
    c_ok = await tasks_store.claim(worker_pool, "w1", 60)
    assert c_ok is not None
    sb_ok = FakeSandbox(t_ok.id)
    prov1 = ScriptedProvider(
        [
            LLMResponse(
                blocks=[ToolUseBlock(id="sh_ok", name="shell_exec", input={"command": "echo HI"})],
                stop="tool_use",
                usage=Usage(input_tokens=10, output_tokens=5),
            ),
            LLMResponse(
                blocks=[ToolUseBlock(id="fin_ok", name="finish", input={"summary": "done"})],
                stop="tool_use",
                usage=Usage(input_tokens=10, output_tokens=5),
            ),
            LLMResponse(
                blocks=[TextBlock(text='{"passed": true, "problems": []}')],
                stop="end",
                usage=Usage(input_tokens=5, output_tokens=5),
            ),
        ]
    )
    runner1 = Runner(
        worker_pool,
        Router(prov1),
        build_default_registry(),
        settings,
        "w1",
        sandbox_factory=lambda _id: sb_ok,
        browser_factory=lambda tid: FakeBrowser(tid),
    )
    await runner1.run(c_ok)
    mid = await tasks_store.get(admin_pool, t_ok.id)
    assert mid.status == TaskStatus.WAITING_USER
    assert len(sb_ok.commands) == 0

    await tasks_store.decide_approval(admin_pool, t_ok.id, "sh_ok", True, "go", user_id=user.id)
    c_ok2 = await tasks_store.claim(worker_pool, "w2", 60)
    assert c_ok2 is not None
    runner2 = Runner(
        worker_pool,
        Router(prov1),
        build_default_registry(),
        settings,
        "w2",
        sandbox_factory=lambda _id: sb_ok,
        browser_factory=lambda tid: FakeBrowser(tid),
    )
    await runner2.run(c_ok2)
    assert len(sb_ok.commands) == 1
    assert (await tasks_store.get(admin_pool, t_ok.id)).status == TaskStatus.DONE

    # Rejected flow.
    t_rej = await tasks_store.create(admin_pool, user.id, "reject me")
    c_rej = await tasks_store.claim(worker_pool, "w3", 60)
    assert c_rej is not None
    sb_rej = FakeSandbox(t_rej.id)
    prov2 = ScriptedProvider(
        [
            LLMResponse(
                blocks=[
                    ToolUseBlock(id="sh_rej", name="shell_exec", input={"command": "echo BAD"})
                ],
                stop="tool_use",
                usage=Usage(input_tokens=10, output_tokens=5),
            ),
            LLMResponse(
                blocks=[ToolUseBlock(id="fin_rej", name="finish", input={"summary": "aborted"})],
                stop="tool_use",
                usage=Usage(input_tokens=10, output_tokens=5),
            ),
            LLMResponse(
                blocks=[TextBlock(text='{"passed": true, "problems": []}')],
                stop="end",
                usage=Usage(input_tokens=5, output_tokens=5),
            ),
        ]
    )
    r_rej1 = Runner(
        worker_pool,
        Router(prov2),
        build_default_registry(),
        settings,
        "w3",
        sandbox_factory=lambda _id: sb_rej,
        browser_factory=lambda tid: FakeBrowser(tid),
    )
    await r_rej1.run(c_rej)
    await tasks_store.decide_approval(admin_pool, t_rej.id, "sh_rej", False, "no", user_id=user.id)
    c_rej2 = await tasks_store.claim(worker_pool, "w4", 60)
    assert c_rej2 is not None
    r_rej2 = Runner(
        worker_pool,
        Router(prov2),
        build_default_registry(),
        settings,
        "w4",
        sandbox_factory=lambda _id: sb_rej,
        browser_factory=lambda tid: FakeBrowser(tid),
    )
    await r_rej2.run(c_rej2)
    assert len(sb_rej.commands) == 0


async def test_e2e_create_numbers_summary_file_done(pg_pools: Any, tmp_path: Path) -> None:
    """Spec 10 #16: 'สร้างไฟล์สรุปตัวเลข' with ScriptedProvider -> DONE."""
    admin_pool, api_pool, worker_pool = pg_pools
    settings = make_settings(tmp_path)
    user, _ = await create_user_with_session(api_pool, admin_pool, "u1", "u1@test.local")
    task = await tasks_store.create(admin_pool, user.id, "สร้างไฟล์สรุปตัวเลข")
    claimed = await tasks_store.claim(worker_pool, "w1", 60)
    assert claimed is not None

    sandboxes: dict[UUID, FakeSandbox] = {}

    def sb_factory(tid: UUID) -> FakeSandbox:
        sb = sandboxes.setdefault(tid, FakeSandbox(tid))
        return sb

    provider = ScriptedProvider(
        [
            LLMResponse(
                blocks=[
                    ToolUseBlock(
                        id="w1",
                        name="fs_write",
                        input={"path": "summary.txt", "content": "รวมทั้งหมด: 1,234 บาท\n"},
                    )
                ],
                stop="tool_use",
                usage=Usage(input_tokens=40, output_tokens=20),
            ),
            LLMResponse(
                blocks=[
                    ToolUseBlock(
                        id="f1",
                        name="finish",
                        input={
                            "summary": "สร้างไฟล์ summary.txt สรุปตัวเลขเรียบร้อย",
                            "checks": ["test -f summary.txt"],
                        },
                    )
                ],
                stop="tool_use",
                usage=Usage(input_tokens=50, output_tokens=20),
            ),
            LLMResponse(
                blocks=[TextBlock(text='{"passed": true, "problems": []}')],
                stop="end",
                usage=Usage(input_tokens=30, output_tokens=10),
            ),
        ]
    )
    runner = Runner(
        worker_pool,
        Router(provider),
        build_default_registry(),
        settings,
        "w1",
        sandbox_factory=sb_factory,
        browser_factory=lambda tid: FakeBrowser(tid),
    )
    await runner.run(claimed)
    final = await tasks_store.get(admin_pool, task.id)
    assert final.status == TaskStatus.DONE
    assert b"1,234" in sandboxes[task.id].files["/workspace/summary.txt"]
