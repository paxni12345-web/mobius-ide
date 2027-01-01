import assert from "node:assert/strict";
import { test } from "node:test";
import { initialTaskViewState, taskReducer } from "./useTask.ts";
import { streamTaskEvents, type MobiusEvent } from "./api.ts";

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

test("streamTaskEvents resumes from last_seq when reconnectNow is called", async () => {
  const requests: Array<{ url: string; lastEventId: string | null }> = [];
  const received: number[] = [];
  const encoder = new TextEncoder();
  let callIndex = 0;

  let secondCallResolve: (() => void) | null = null;
  const secondCallSeen = new Promise<void>((resolve) => {
    secondCallResolve = resolve;
  });

  const mockFetch: typeof fetch = async (input, init) => {
    const url = String(input);
    const headers = new Headers(init?.headers);
    requests.push({ url, lastEventId: headers.get("Last-Event-ID") });
    callIndex += 1;
    const current = callIndex;

    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        if (current === 1) {
          const ev1 = `id: 1\ndata: ${JSON.stringify(baseEvents[0])}\n\n`;
          const ev2 = `id: 2\ndata: ${JSON.stringify(baseEvents[1])}\n\n`;
          controller.enqueue(encoder.encode(ev1 + ev2));
          init?.signal?.addEventListener("abort", () => controller.error(new Error("aborted")));
        } else {
          const ev3 = `id: 3\ndata: ${JSON.stringify(baseEvents[2])}\n\n`;
          controller.enqueue(encoder.encode(ev3));
          secondCallResolve?.();
          init?.signal?.addEventListener("abort", () => controller.error(new Error("aborted")));
        }
      },
    });
    return new Response(stream, {
      status: 200,
      headers: { "Content-Type": "text/event-stream" },
    });
  };

  let handleRef: ReturnType<typeof streamTaskEvents> | null = null;
  const gotTwo = new Promise<void>((resolve) => {
    handleRef = streamTaskEvents(
      "t1",
      0,
      (ev) => {
        received.push(ev.seq);
        if (ev.seq === 2) resolve();
      },
      () => undefined,
      mockFetch
    );
  });

  await gotTwo;
  assert.equal(handleRef!.getLastSeq(), 2);

  handleRef!.reconnectNow();
  await secondCallSeen;
  await new Promise((r) => setTimeout(r, 20));
  handleRef!.stop();

  assert.equal(requests[0].url, "/v1/tasks/t1/events?after=0");
  assert.equal(requests[0].lastEventId, "0");
  assert.equal(requests[1].url, "/v1/tasks/t1/events?after=2");
  assert.equal(requests[1].lastEventId, "2");
  assert.deepEqual(received, [1, 2, 3]);
});
