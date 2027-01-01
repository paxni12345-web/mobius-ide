import assert from "node:assert/strict";
import { test } from "node:test";
import { initialTaskViewState, taskReducer } from "./useTask.ts";
import type { MobiusEvent } from "./api.ts";

const baseEvents: MobiusEvent[] = [
  { task_id: "t1", seq: 1, type: "user_message", payload: { text: "สร้างรายงานยอดขาย" }, ts: "2026-01-01T00:00:00Z" },
  {
    task_id: "t1",
    seq: 2,
    type: "model_response",
    payload: {
      blocks: [
        { type: "text", text: "กำลังวางแผนงาน" },
        { type: "tool_use", id: "c1", name: "update_plan", input: { steps: [] } },
      ],
      stop: "tool_use",
      usage: { input_tokens: 120, output_tokens: 45 },
      seconds: 1.5,
    },
    ts: "2026-01-01T00:00:01Z",
  },
  {
    task_id: "t1",
    seq: 3,
    type: "plan_updated",
    payload: { steps: [{ title: "เก็บข้อมูล", status: "doing" }, { title: "สร้างไฟล์", status: "todo" }] },
    ts: "2026-01-01T00:00:02Z",
  },
  {
    task_id: "t1",
    seq: 4,
    type: "approval_requested",
    payload: { call_id: "pay1", tool: "browser_click", input: { ref: "e9" } },
    ts: "2026-01-01T00:00:03Z",
  },
  {
    task_id: "t1",
    seq: 5,
    type: "approval_decided",
    payload: { call_id: "pay1", approved: true, reason: "ok" },
    ts: "2026-01-01T00:00:04Z",
  },
  {
    task_id: "t1",
    seq: 6,
    type: "artifact_created",
    payload: { id: "a1", name: "report.pdf", mime: "application/pdf", size: 2048 },
    ts: "2026-01-01T00:00:05Z",
  },
  {
    task_id: "t1",
    seq: 7,
    type: "status_changed",
    payload: { status: "DONE", reason: "finished" },
    ts: "2026-01-01T00:00:06Z",
  },
];

test("taskReducer produces identical state on replay and skips duplicate seqs", () => {
  const once = baseEvents.reduce(taskReducer, initialTaskViewState());
  const replayed = [...baseEvents, ...baseEvents, baseEvents[0], baseEvents[3]].reduce(
    taskReducer,
    initialTaskViewState()
  );
  assert.deepEqual(replayed, once);
  assert.equal(once.status, "DONE");
  assert.equal(once.tokens, 165);
  assert.equal(once.pendingApprovals.length, 0);
  assert.equal(once.artifacts.length, 1);
  assert.equal(once.plan.length, 2);
});
