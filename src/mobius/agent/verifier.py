"""Task verification: artifact checks, shell checks, and independent LLM reviewer (spec 07)."""

from __future__ import annotations

import json
import re
from typing import Any
from uuid import UUID

from mobius.agent.context import CompleteFn
from mobius.agent.state import AgentState
from mobius.errors import NotFound
from mobius.store import artifacts as artifacts_store
from mobius.tools.base import ToolContext
from mobius.types import Message, TextBlock

REVIEW_SYSTEM_PROMPT = (
    "คุณเป็นผู้ตรวจสอบงานอิสระ (independent verifier) "
    "ให้ตรวจว่าผลลัพธ์ตรงตามเป้าหมายของผู้ใช้หรือไม่ "
    'ตอบเป็น JSON เท่านั้นในรูปแบบ {"passed": true/false, "problems": ["..."]}'
)

_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)


def _extract_review_json(text: str) -> tuple[bool, list[str]]:
    match = _JSON_BLOCK_RE.search(text)
    if not match:
        return (False, [f"Reviewer did not return JSON: {text[:300]}"])
    try:
        data = json.loads(match.group(0))
    except ValueError as exc:
        return (False, [f"Reviewer JSON parse error: {exc}"])
    if not isinstance(data, dict):
        return (False, ["Reviewer JSON must be an object"])
    passed = bool(data.get("passed", False))
    raw_problems = data.get("problems", [])
    problems = [str(p) for p in raw_problems] if isinstance(raw_problems, list) else []
    return (passed, problems)


async def verify(
    ctx: ToolContext,
    complete_fn: CompleteFn,
    state: AgentState,
    summary: str,
    artifact_ids: list[UUID],
    checks: list[str],
) -> tuple[bool, list[dict[str, Any]]]:
    """Run (1) artifact ownership/size check, (2) shell checks, (3) reviewer model."""
    results: list[dict[str, Any]] = []
    all_passed = True
    artifact_snippets: list[str] = []

    # 1. Artifact check.
    if artifact_ids:
        art_problems: list[str] = []
        for aid in artifact_ids:
            try:
                art = await artifacts_store.get(ctx.pool, aid)
            except NotFound:
                art_problems.append(f"Artifact {aid} not found")
                continue
            if art.task_id != ctx.task_id:
                art_problems.append(f"Artifact {aid} does not belong to this task")
                continue
            if art.size <= 0:
                art_problems.append(f"Artifact {aid} ({art.name}) is empty")
                continue
            blob_store = artifacts_store.build_blob_store(ctx.settings, client=ctx.http)
            snippet = f"{art.name} ({art.mime}, {art.size} bytes)"
            if art.mime.startswith(("text/", "application/json")):
                try:
                    raw_bytes = await blob_store.get(artifacts_store.artifact_key(art.id))
                    raw = raw_bytes[:4000].decode("utf-8", errors="replace")
                    snippet += f":\n{raw}"
                except NotFound:
                    art_problems.append(f"Artifact {aid} blob missing")
            artifact_snippets.append(snippet)

        art_ok = len(art_problems) == 0
        if not art_ok:
            all_passed = False
        results.append(
            {
                "command": "artifact",
                "exit_code": 0 if art_ok else 1,
                "output": "ok" if art_ok else "\n".join(art_problems),
            }
        )

    # 2. Shell verification commands (<= 5, timeout 300s).
    for cmd in checks[:5]:
        res = await ctx.sandbox.exec(["bash", "-lc", cmd], timeout_s=300)
        ok = res.exit_code == 0 and not res.timed_out
        if not ok:
            all_passed = False
        combined = (res.stdout + ("\n" + res.stderr if res.stderr else "")).strip()[:4000]
        if res.timed_out:
            combined = f"timed_out\n{combined}".strip()
        results.append(
            {
                "command": cmd,
                "exit_code": 0 if ok else (res.exit_code or 1),
                "output": combined,
            }
        )

    # 3. Independent reviewer model call.
    review_prompt = (
        f"เป้าหมาย:\n{state.goal}\n\n"
        f"สรุปงานจากเอเจนต์:\n{summary}\n\n"
        f"Artifact:\n{chr(10).join(artifact_snippets) if artifact_snippets else '(ไม่มีไฟล์)'}\n\n"
        f"ผลตรวจคำสั่ง:\n{json.dumps(results, ensure_ascii=False)}"
    )
    resp = await complete_fn(
        REVIEW_SYSTEM_PROMPT,
        [Message(role="user", content=[TextBlock(text=review_prompt)])],
        [],
        1024,
    )
    review_text = "\n".join(b.text for b in resp.blocks if isinstance(b, TextBlock))
    review_ok, problems = _extract_review_json(review_text)
    if not review_ok:
        all_passed = False
    results.append(
        {
            "command": "review",
            "exit_code": 0 if review_ok else 1,
            "output": "ok" if review_ok else "\n".join(problems),
        }
    )
    return (all_passed, results)
